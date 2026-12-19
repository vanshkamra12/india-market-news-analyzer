"""Shutdown: the daemon exits cleanly on SIGTERM, inside systemd's stop timeout, and saves state.

    ./.venv/bin/python -m tests.shutdown_test

Every stop observed on the VM (2026-10-10, 10-11, 10-27) ended in SIGKILL after systemd's 90s
TimeoutStopSec, because the shutdown path took a full verified backup (~860 MB copy plus
integrity_check at 1/8 OCPU) before its state save. The save never ran.

These run the REAL daemon in a subprocess on a throwaway config with every source disabled, so
nothing is fetched and no corpus is touched, and send it a real SIGTERM.
"""
from __future__ import annotations

import asyncio
import os
import signal
import subprocess
import sys
import tempfile
import time
from pathlib import Path

import yaml

from tests import _skip
from tests import _summary

PASS, FAIL = [], []
SIGTERM_AT = ""


def db_utcnow() -> str:
    from newsfeed.db import utcnow
    return utcnow()
ROOT = Path(__file__).resolve().parent.parent


def check(name: str, condition: bool, detail: str = "") -> None:
    (PASS if condition else FAIL).append(name)
    print(f"  [{'PASS' if condition else 'FAIL'}] {name}"
          f"{(' -- ' + detail) if detail and not condition else ''}")


def make_config(tmp: Path, **backup) -> Path:
    raw = yaml.safe_load((ROOT / "config.yaml").read_text())
    raw["database"]["path"] = "t.db"
    raw["backup"]["on_start"] = False
    raw["backup"].update(backup)
    raw["backup"]["directory"] = str(tmp / "backups")
    for src in raw["sources"]:
        src["enabled"] = False          # nothing is fetched
    (tmp / "config.yaml").write_text(yaml.safe_dump(raw))
    return tmp / "config.yaml"


def run_and_stop(cfg_path: Path) -> tuple[int | None, float, str]:
    """Start the daemon, wait until it is running, SIGTERM it, return (rc, seconds, output)."""
    from newsfeed import backup
    from newsfeed.config import load
    cfg = load(cfg_path)
    proc = subprocess.Popen([sys.executable, "-m", "newsfeed", "--config", str(cfg_path), "run"],
                            cwd=ROOT, stdout=subprocess.PIPE, stderr=subprocess.STDOUT, text=True)
    deadline = time.monotonic() + 60
    while time.monotonic() < deadline and not backup.pidfile_path(cfg).exists():
        time.sleep(0.2)
    time.sleep(1.5)                      # past startup, into the main wait
    global SIGTERM_AT
    SIGTERM_AT = db_utcnow()
    t = time.monotonic()
    proc.send_signal(signal.SIGTERM)
    try:
        out, _ = proc.communicate(timeout=85)
    except subprocess.TimeoutExpired:
        proc.kill()
        out, _ = proc.communicate()
        return None, time.monotonic() - t, out
    return proc.returncode, time.monotonic() - t, out


def main() -> int:
    from newsfeed import backup, db
    from newsfeed.config import load

    print("\n== SIGTERM with the shipped settings ==")
    tmp = Path(tempfile.mkdtemp(prefix="newsfeed-shutdown-"))
    cfg_path = make_config(tmp)
    cfg = load(cfg_path)
    conn = db.connect(cfg); db.migrate(conn); conn.close()
    rc, secs, out = run_and_stop(cfg_path)
    check("the process exits on its own (not killed)", rc is not None, out[-400:])
    check("with exit status 0", rc == 0, f"rc={rc}\n{out[-400:]}")
    check(f"well inside systemd's 90s ({secs:.1f}s)", secs < 30)
    check("it says the final state save was done", "final state save done" in out, out[-400:])
    check("and records how long the stop took", "clean exit" in out and "after stop was requested" in out)
    check("the whole-corpus run report is skipped under a service manager",
          "run report skipped: stopped by SIGTERM" in out, out[-300:])
    check("no shutdown backup is taken by default",
          not list((tmp / "backups").glob("*onstop*")) if (tmp / "backups").exists() else True)
    check("the pidfile is removed", not backup.pidfile_path(cfg).exists())
    conn = db.connect(cfg)
    last = conn.execute("SELECT MAX(updated_at) FROM sources").fetchone()[0]
    conn.close()
    check("source state was written AFTER the SIGTERM (the final save ran)",
          last is not None and last >= SIGTERM_AT, f"max(updated_at)={last} sigterm={SIGTERM_AT}")

    print("\n== backup.on_stop: true still works, so the switch is real ==")
    tmp2 = Path(tempfile.mkdtemp(prefix="newsfeed-shutdown-"))
    cfg2 = make_config(tmp2, on_stop=True)
    c2 = load(cfg2); conn = db.connect(c2); db.migrate(conn); conn.close()
    rc, secs, out = run_and_stop(cfg2)
    check("on_stop=true takes the onstop backup", bool(list((tmp2 / "backups").glob("*onstop*"))),
          out[-300:])
    check("and still exits 0", rc == 0, f"rc={rc}")

    print("\n== the wait for the write lock is bounded ==")
    from newsfeed.daemon import Daemon

    class Stub:
        write_lock = None
        emitted: list[str] = []
        def _emit(self, m): self.emitted.append(m)
        def _persist_all_state(self): raise AssertionError("must not persist without the lock")

    async def held_lock_case():
        stub = Stub()
        stub.cfg = cfg
        stub.write_lock = asyncio.Lock()
        await stub.write_lock.acquire()          # a poll that outlived the grace period
        t = time.monotonic()
        saved = await Daemon._final_save(stub, 1.0)
        return saved, time.monotonic() - t, stub.emitted
    saved, waited, emitted = asyncio.run(held_lock_case())
    check("a held lock does not hang the stop", waited < 3, f"{waited:.1f}s")
    check("the skipped save is reported, not silent", saved is False and any("skipped" in m for m in emitted),
          str(emitted))

    print("\n== a backup in progress is abandoned on stop, leaving no file ==")
    import threading
    from newsfeed.backup import BackupCancelled, make_backup
    pre = threading.Event(); pre.set()
    t = time.monotonic()
    try:
        make_backup(cfg, cancel=pre); cancelled = False
    except BackupCancelled:
        cancelled = True
    check("a pre-set cancel abandons the backup", cancelled)
    check("and leaves no backup file behind", not any(
        p.name.startswith("newsfeed-2") for p in (tmp / "backups").glob("newsfeed-*")),
        str(sorted(p.name for p in (tmp / "backups").glob("*"))))

    if sys.platform != "darwin":
        _skip.skip("stop during a long backup",
                   "macOS only: generates a ~360 MB database, heavy work that never runs on the VM "
                   "(the VM proof is a real systemctl stop mid-backup)")
    else:
        big = Path(tempfile.mkdtemp(prefix="newsfeed-shutdown-big-"))
        cfg_big = make_config(big, on_start=True)
        cb = load(cfg_big); conn = db.connect(cb); db.migrate(conn)
        conn.execute("CREATE TABLE bulk(a INTEGER, b TEXT)")
        conn.execute("CREATE INDEX bulk_b ON bulk(b)")
        conn.execute("WITH RECURSIVE n(i) AS (SELECT 1 UNION ALL SELECT i+1 FROM n WHERE i<4000000) "
                     "INSERT INTO bulk SELECT i, hex(randomblob(16)) FROM n")
        conn.commit(); conn.close()
        t = time.monotonic()
        full = make_backup(cb)                       # uncancelled: how long a backup takes here
        full_sec = time.monotonic() - t
        for p in (big / "backups").glob("newsfeed-*"):
            p.unlink()
        check(f"the uncancelled backup takes long enough to interrupt ({full_sec:.1f}s)", full_sec > 2.5)
        rc, secs, out = run_and_stop(cfg_big)        # on_start=True: SIGTERM lands mid-backup
        check("SIGTERM during the on-start backup: exits 0", rc == 0, f"rc={rc}\n{out[-300:]}")
        check(f"in well under the backup's own duration ({secs:.1f}s vs {full_sec:.1f}s)",
              secs < full_sec, out[-300:])
        check("the backup was abandoned, and said so", "backup abandoned" in out, out[-400:])
        check("the final state save still ran", "final state save done" in out, out[-300:])
        check("no partial backup file was left", not any(
            p.name.startswith("newsfeed-2") for p in (big / "backups").glob("newsfeed-*")),
            str(sorted(p.name for p in (big / "backups").glob("*"))))
        import shutil as _sh; _sh.rmtree(big, ignore_errors=True)

    print(f"\n{len(PASS)} passed, {len(FAIL)} failed, {len(_skip.SKIPPED)} skipped")
    return _skip.exit_code(FAIL)


if __name__ == "__main__":
    sys.exit(_summary.run(main, PASS, FAIL))
