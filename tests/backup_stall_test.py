"""The hourly backup must not stall ingestion (L113/L114).

    ./.venv/bin/python -m tests.backup_stall_test

Measured on the VM before the fix: every hourly backup stopped ingestion writes for 5-19 minutes.
Two causes, each tested here by MEASURING the daemon, not by reading its source:

  1. The pre-backup outage scan ran on the event loop holding the write lock (1-3.7 min at 1.28M
     fetch_log rows). Now: SQL scan, in a worker thread, on its own read-only connection; the lock is
     held only for the inserts. Checked with a ticker on the loop and a writer contending for the
     lock while a deliberately slow scan runs.
  2. The write lock was held across copy + integrity_check + prune/gzip + offsite mirror. Now only the
     copy holds it. Checked with a writer contending for the lock while a deliberately slow finish
     phase runs -- and the copy itself must still exclude writers.

Plus: the SQL scan returns exactly what the old Python pass returned, edge cases included.
No data needed: a throwaway corpus is built in a temp directory.
"""
from __future__ import annotations

import asyncio
import datetime as dt
import pathlib
import shutil
import sqlite3
import sys
import tempfile
import time

import yaml

from newsfeed import backup, config, db, outages
from newsfeed.daemon import Daemon
from tests import _summary

PASS: list[str] = []
FAIL: list[str] = []
SLOW = 1.5          # seconds the patched phase takes; a stall shows up as a wait of about this


def check(name: str, cond: bool, detail: str = "") -> None:
    (PASS if cond else FAIL).append(name)
    print(f"  [{'PASS' if cond else 'FAIL'}] {name}" + (f"  -- {detail}" if detail else ""))


def make_daemon(root: pathlib.Path) -> Daemon:
    raw = yaml.safe_load((pathlib.Path(__file__).resolve().parents[1] / "config.yaml").read_text())
    raw["database"]["path"] = "data/s.db"
    raw["backup"]["offsite_directory"] = None
    raw["monitoring"]["outage_backfill"] = True
    (root / "c.yaml").write_text(yaml.safe_dump(raw, allow_unicode=True))
    (root / "data").mkdir()
    cfg = config.load(root / "c.yaml")
    conn = db.connect(cfg)
    db.migrate(conn)
    t = dt.datetime(2026, 12, 1, 0, 0, 0)
    src = conn.execute("SELECT id FROM sources LIMIT 1").fetchone()
    sid = src[0] if src else conn.execute(
        "INSERT INTO sources(key,name,tier,feed_url,enabled,created_at,updated_at) "
        "VALUES ('s','s',0,'http://x',1,?,?)", (db.utcnow(), db.utcnow())).lastrowid
    for i in range(200):                       # one 20-minute silence in the middle
        ts = t + dt.timedelta(seconds=60 * i + (1200 if i >= 100 else 0))
        iso = ts.strftime("%Y-%m-%dT%H:%M:%S.000Z")
        conn.execute("INSERT INTO fetch_log(source_id,started_at,finished_at,http_status) "
                     "VALUES (?,?,?,200)", (sid, iso, iso))
    conn.commit()
    conn.close()
    return Daemon(cfg)


async def contend(d: Daemon, work) -> dict:
    """Run `work` while a ticker watches the loop and a writer keeps taking the write lock."""
    out = {"tick_max": 0.0, "lock_wait_max": 0.0, "writes": 0}
    done = asyncio.Event()

    async def ticker():
        last = time.monotonic()
        while not done.is_set():
            await asyncio.sleep(0.02)
            now = time.monotonic()
            out["tick_max"] = max(out["tick_max"], now - last)
            last = now

    async def writer():
        while not done.is_set():
            t0 = time.monotonic()
            async with d.write_lock:
                out["lock_wait_max"] = max(out["lock_wait_max"], time.monotonic() - t0)
                out["writes"] += 1
            await asyncio.sleep(0.02)

    tasks = [asyncio.create_task(ticker()), asyncio.create_task(writer())]
    await asyncio.sleep(0.1)
    try:
        out["result"] = await work()
    finally:
        done.set()
        await asyncio.gather(*tasks)
    return out


def main() -> int:
    root = pathlib.Path(tempfile.mkdtemp(prefix="nf-stall-"))
    try:
        d = make_daemon(root)

        print("\n== 1. the SQL silence scan equals the old Python pass ==")
        c = sqlite3.connect(":memory:")
        c.execute("CREATE TABLE fetch_log (id INTEGER PRIMARY KEY, started_at TEXT)")
        base = dt.datetime(2026, 11, 30, 23, 50, 0)
        offsets = [0, 60, 960, 961.9, 1861.9, 1862.4, 2762.4, 2762.4, 3661.0, 90000]
        for o in offsets:                     # exactly 900 s, 899.x, fractional, duplicate, midnight
            ts = base + dt.timedelta(seconds=o)
            c.execute("INSERT INTO fetch_log(started_at) VALUES (?)",
                      (ts.strftime("%Y-%m-%dT%H:%M:%S.") + f"{ts.microsecond // 1000:03d}Z",))
        for thr in (900.0, 899.0, 901.0, 60.0):
            new, old = outages.find_global_silences(c, thr), outages.find_global_silences_py(c, thr)
            check(f"threshold {thr:.0f}: SQL {len(new)} gaps == Python {len(old)} gaps, same values",
                  new == old, "" if new == old else f"{new} vs {old}")
        live = sqlite3.connect(f"file:{d.cfg.db_path}?mode=ro", uri=True)
        found = outages.find_global_silences(live, 900)
        live.close()
        check("the fixture's 20-minute silence is found", len(found) == 1 and found[0][2] == 1260.0,
              str(found))

        print("\n== 2. the pre-backup scan does not freeze the loop or hold the write lock ==")
        real_scan = outages.find_global_silences

        def slow_scan(conn, thr):
            time.sleep(SLOW)                   # a long scan, like 1.28M rows on 1/8 OCPU
            return real_scan(conn, thr)
        outages.find_global_silences = slow_scan
        try:
            m = asyncio.run(contend(d, d._record_outages))
        finally:
            outages.find_global_silences = real_scan
        check(f"event loop kept ticking during a {SLOW}s scan (max tick gap {m['tick_max']:.2f}s)",
              m["tick_max"] < 0.5)
        check(f"writers kept the lock during the scan (max wait {m['lock_wait_max']:.2f}s, "
              f"{m['writes']} writes)", m["lock_wait_max"] < 0.5 and m["writes"] > 10)
        n = d.conn.execute("SELECT COUNT(*) FROM ingestion_outages").fetchone()[0]
        check("and the silence was still recorded", n == 1, f"{n} rows")

        print("\n== 3. only the copy holds the write lock; verify, prune and gzip do not ==")
        held = {}
        real_copy, real_finish = backup.copy_snapshot, backup.finish_backup

        def watched_copy(cfg, label=None, cancel=None):
            held["copy"] = d.write_lock.locked()
            return real_copy(cfg, label, cancel)

        def slow_finish(cfg, snap, cancel=None):
            held["finish"] = d.write_lock.locked()
            time.sleep(SLOW)                   # integrity_check + gzip of a 2 GB hourly
            return real_finish(cfg, snap, cancel)
        backup.copy_snapshot, backup.finish_backup = watched_copy, slow_finish
        try:
            m = asyncio.run(contend(d, d._take_backup))
        finally:
            backup.copy_snapshot, backup.finish_backup = real_copy, real_finish
        check("the copy runs WITH the write lock held (SQLite restarts backup() on foreign writes)",
              held.get("copy") is True, str(held))
        check("the finish phase runs WITHOUT the write lock", held.get("finish") is False, str(held))
        check(f"writers waited at most {m['lock_wait_max']:.2f}s during a {SLOW}s finish phase",
              m["lock_wait_max"] < 0.5)
        check(f"the loop kept ticking (max gap {m['tick_max']:.2f}s)", m["tick_max"] < 0.5)
        made = sorted((root / "backups").glob("newsfeed-*.db"))
        bad = list((root / "backups").glob("*.CORRUPT"))
        ok = bool(made) and not bad and backup.backup_verdict(
            sqlite3.connect(made[-1]).execute("PRAGMA integrity_check").fetchone()[0],
            sqlite3.connect(made[-1]).execute("SELECT COUNT(*) FROM articles").fetchone()[0], 0)[0]
        check("and the backup taken while writers ran verifies", ok, f"{[p.name for p in made]}")
        d.conn.close()
    finally:
        shutil.rmtree(root, ignore_errors=True)

    print(f"\n{len(PASS)} passed, {len(FAIL)} failed")
    return 1 if FAIL else 0


if __name__ == "__main__":
    sys.exit(_summary.run(main, PASS, FAIL))
