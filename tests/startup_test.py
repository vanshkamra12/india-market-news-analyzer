"""The daemon's startup history queries walk an index and agree with the naive form.

    ./.venv/bin/python -m tests.startup_test

_seed_history runs two queries per source before the first poll. Both read every row the source
ever had and sorted it ("USE TEMP B-TREE FOR ORDER BY"); with ~126k fetch_log rows per source the VM
took 18-30 s per source, so polling started ~4 min after every restart. This suite pins the plans
(no temp B-tree, the intended index) on a migrated schema, and checks on synthetic history that the
rewritten queries return what the old ones returned after the caller's window filter.
"""
from __future__ import annotations

import datetime as dt
import sqlite3
import sys
import tempfile
from pathlib import Path

import yaml

from newsfeed import db
from newsfeed.config import load
from newsfeed.daemon import SEED_BYTES_SQL, SEED_CADENCE_SQL
from tests import _summary

PASS: list[str] = []
FAIL: list[str] = []
OLD_CADENCE = ("SELECT fetched_at FROM articles WHERE source_id=? AND revision_of IS NULL "
               "ORDER BY fetched_at DESC LIMIT ?")
OLD_BYTES = ("SELECT bytes FROM fetch_log WHERE source_id=? AND http_status=200 AND bytes>0 "
             "ORDER BY id DESC LIMIT 1")


def check(name: str, cond: bool, detail: str = "") -> None:
    (PASS if cond else FAIL).append(name)
    print(f"  [{'PASS' if cond else 'FAIL'}] {name}" + (f"  -- {detail}" if detail else ""))


def main() -> int:
    tmp = Path(tempfile.mkdtemp(prefix="nf-startup-"))
    raw = yaml.safe_load(Path("config.yaml").read_text())
    raw["database"]["path"] = str(tmp / "t.db")
    (tmp / "config.yaml").write_text(yaml.safe_dump(raw))
    cfg = load(tmp / "config.yaml")
    conn = db.connect(cfg)
    db.migrate(conn)
    conn.row_factory = sqlite3.Row

    print("\n== plans on the migrated schema ==")
    plan = lambda q, a: " | ".join(r[-1] for r in conn.execute("EXPLAIN QUERY PLAN " + q, a))
    p1 = plan(SEED_CADENCE_SQL, (1, "2026-12-27T00:00:00.000Z", 20))
    p2 = plan(SEED_BYTES_SQL, (1,))
    check(f"cadence query uses idx_articles_fetched, no sort ({p1})",
          "idx_articles_fetched" in p1 and "TEMP B-TREE" not in p1)
    check(f"last-body-size query uses idx_fetch_log_source_time, no sort ({p2})",
          "idx_fetch_log_source_time" in p2 and "TEMP B-TREE" not in p2)

    print("\n== same answers as the old queries on synthetic history ==")
    now = dt.datetime(2026, 12, 28, 15, 0, tzinfo=dt.timezone.utc)
    window = float(cfg.get("polling.cadence_window_hours")) * 3600
    limit = int(cfg.get("polling.cadence_window_items"))
    cutoff = (now - dt.timedelta(seconds=window)).strftime("%Y-%m-%dT%H:%M:%S.000Z")
    iso = lambda h: (now - dt.timedelta(hours=h)).strftime("%Y-%m-%dT%H:%M:%S.%f")[:-3] + "Z"
    conn.execute("PRAGMA foreign_keys=OFF")
    sources = {"busy": 1, "sparse": 2, "never200": 3}
    n = 0
    for key, sid in sources.items():
        conn.execute("INSERT INTO sources(id,key,name,tier,feed_url,enabled,poll_interval_sec,"
                     "created_at,updated_at) VALUES (?,?,?,0,?,1,60,?,?)",
                     (sid, key, key, f"https://x.test/{key}", iso(999), iso(999)))
    # busy: 60 originals across 48 h (more than the item limit inside the window), some revisions
    hours = {"busy": [i * 0.8 for i in range(60)], "sparse": [3.0, 30.0, 70.0], "never200": []}
    rawp = conn.execute(
        "INSERT INTO raw_payloads(source_id,payload_format,payload_zlib,payload_sha256,"
        "payload_bytes,fetched_at,created_at) VALUES (1,'f',?,?,1,?,?)",
        (b"x", "a" * 64, iso(999), iso(999))).lastrowid
    for key, hs in hours.items():
        for h in sorted(hs, reverse=True):              # oldest first, as ingestion would
            n += 1
            rev = n - 1 if (key == "busy" and n % 7 == 0) else None
            url = f"https://x.test/{rev if rev else n}"  # a revision repeats its original's URL
            conn.execute("INSERT INTO articles(id,source_id,raw_payload_id,url,fetch_identity,"
                         "title_raw,published_at,published_at_trust,published_at_flags,fetched_at,"
                         "ingested_at,revision_of,revision_seq) "
                         "VALUES (?,?,?,?,?,?,?,'trusted','[]',?,?,?,?)",
                         (n, sources[key], rawp, url, f"{n:064d}", f"t{n}",
                          iso(h + 0.01), iso(h), iso(h), rev, 1 if rev else 0))
    for i, (key, status, size, h) in enumerate([
            ("busy", 200, 100, 5), ("busy", 304, 0, 4), ("busy", 200, 250, 3), ("busy", 200, 0, 2),
            ("sparse", 200, 80, 40), ("never200", 403, 394, 1)]):
        conn.execute("INSERT INTO fetch_log(source_id,started_at,http_status,bytes) VALUES (?,?,?,?)",
                     (sources[key], iso(h), status, size))
    conn.commit()

    def in_window(rows):
        out = []
        for r in rows:
            seen = dt.datetime.strptime(r[0].rstrip("Z"), "%Y-%m-%dT%H:%M:%S.%f").replace(tzinfo=dt.timezone.utc)
            if 0 <= (now - seen).total_seconds() <= window:
                out.append(r[0])
        return out

    for key, sid in sources.items():
        old = in_window(conn.execute(OLD_CADENCE, (sid, limit)).fetchall())
        new = in_window(conn.execute(SEED_CADENCE_SQL, (sid, cutoff, limit)).fetchall())
        check(f"{key}: cadence rows identical ({len(new)} in window)", old == new)
        ob = conn.execute(OLD_BYTES, (sid,)).fetchone()
        nb = conn.execute(SEED_BYTES_SQL, (sid,)).fetchone()
        check(f"{key}: last 200 body size identical ({nb[0] if nb else None})",
              (ob[0] if ob else None) == (nb[0] if nb else None))
    conn.close()
    print(f"\n{len(PASS)} passed, {len(FAIL)} failed")
    return 1 if FAIL else 0


if __name__ == "__main__":
    sys.exit(_summary.run(main, PASS, FAIL))
