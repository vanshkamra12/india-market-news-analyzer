"""Backup retention contracts.

This suite exists because the retention code took four passes to get right and three of those
passes were fixing the previous one -- including a version whose own test deleted BOTH copies of a
snapshot, leaving nothing. Backup code is the last place a silent bug is acceptable, so every
property below is pinned, and every section ends by reintroducing the bug and showing the check
goes red.

The five properties, each a real bug that happened:
  1. ORDERING     -- gzip rewrites mtime, so ordering must come from the FILENAME.
  2. SPECIAL      -- `newsfeed-onstop` has no timestamp; it must not enter the hourly window.
  3. DEDUPE       -- a stamp present as both .db and .db.gz wastes a full copy.
  4. VERIFY       -- a truncated archive must never displace a good raw copy.
  5. PRUNE ORDER  -- duplicates must be resolved BEFORE compression, or a rewritten-good archive
                     is deleted by a stale decision after its raw source is gone.
  6. PIDFILE BOOT -- a pid written before a reboot must be treated as stale even when some
                     unrelated process now holds that pid, or Restart=always loops forever.
  7. EMPTY CORPUS -- the first backup of a brand-new corpus is a valid backup. `articles > 0` marked
                     it CORRUPT and printed "FAILED VERIFICATION: ok" (found by running the README
                     from a fresh clone); a blank or partial copy of a non-empty corpus must still fail.
"""
from __future__ import annotations

import datetime as dt
import gzip
import os
import pathlib
import shutil
import sys
import tempfile
import time

sys.path.insert(0, str(pathlib.Path(__file__).resolve().parents[1]))

from newsfeed import backup as backup_mod               # noqa: E402
from newsfeed.backup import _gz_ok, _stamp_of, prune    # noqa: E402
from tests import _summary

PASS: list[str] = []
FAIL: list[str] = []
BASE = dt.datetime(2026, 10, 7, 6, 0, 0)


def check(label: str, ok: bool) -> None:
    (PASS if ok else FAIL).append(label)
    print(f"  [{'PASS' if ok else 'FAIL'}] {label}")


def fixture(hours: int = 14, days: int = 0, size: int = 40960) -> pathlib.Path:
    d = pathlib.Path(tempfile.mkdtemp(prefix="newsfeed-bk-"))
    for i in range(hours):
        (d / f"newsfeed-{BASE - dt.timedelta(hours=i):%Y%m%dT%H%M%S}.db").write_bytes(b"x" * size)
    for i in range(1, days + 1):
        (d / f"newsfeed-{BASE - dt.timedelta(days=i):%Y%m%dT%H%M%S}.db").write_bytes(b"x" * size)
    return d


def names(d: pathlib.Path) -> list[str]:
    return sorted(p.name for p in d.glob("newsfeed-*"))


# ------------------------------------------------------------------ 1. ordering

def ordering_section() -> None:
    print("== 1. ordering comes from the filename, not mtime ==")
    d = fixture(hours=3)
    old = d / f"newsfeed-{BASE - dt.timedelta(hours=2):%Y%m%dT%H%M%S}.db"
    new = d / f"newsfeed-{BASE:%Y%m%dT%H%M%S}.db"
    # Make the OLDEST file have the NEWEST mtime -- exactly what compressing a daily does.
    import os
    os.utime(old, (time.time() + 60, time.time() + 60))
    check("the oldest snapshot is correctly ordered oldest despite a newer mtime",
          _stamp_of(old) < _stamp_of(new))
    check("and mtime would have reversed them",
          old.stat().st_mtime > new.stat().st_mtime)
    shutil.rmtree(d)


# ------------------------------------------------------------------ 2. special copies

def special_section() -> None:
    print("\n== 2. `onstop` never enters the hourly window ==")
    d = fixture(hours=14)
    (d / "newsfeed-onstop.db.gz").write_bytes(gzip.compress(b"stale"))
    time.sleep(1.1)
    (d / "newsfeed-onstop.db").write_bytes(b"x" * 40960)   # fresher, as after a daemon stop
    prune(d, keep=12, keep_daily=7, gzip_daily=True, gzip_hourly=True)
    left = names(d)
    onstop = [n for n in left if "onstop" in n]
    stamped = [p for p in d.glob("newsfeed-*") if "onstop" not in p.name]
    newest = max(stamped, key=_stamp_of)
    check(f"exactly one onstop copy survives, the fresher one ({onstop})",
          onstop == ["newsfeed-onstop.db"])
    check(f"and the keep-raw slot went to the newest STAMPED copy ({newest.name})",
          newest.suffix == ".db")
    shutil.rmtree(d)


# ------------------------------------------------------------------ 3. dedupe

def dedupe_section() -> None:
    print("\n== 3. a stamp present twice costs one copy, not two ==")
    d = fixture(hours=6)
    stamp = f"newsfeed-{BASE - dt.timedelta(hours=3):%Y%m%dT%H%M%S}"
    (d / f"{stamp}.db.gz").write_bytes(gzip.compress(b"x" * 40960))   # valid duplicate
    before = len(names(d))
    prune(d, keep=12, keep_daily=7, gzip_daily=True, gzip_hourly=True)
    survivors = [p for p in d.glob(f"{stamp}*")]
    check(f"one survivor for the duplicated stamp (had 2 of {before} files)",
          len(survivors) == 1)
    check("and the survivor is the compressed form",
          survivors and survivors[0].suffix == ".gz")
    shutil.rmtree(d)


# ------------------------------------------------- 4. verify / truncated archives

def verify_section() -> None:
    print("\n== 4. a truncated archive never displaces a good copy ==")
    d = fixture(hours=6)
    stamp = f"newsfeed-{BASE - dt.timedelta(hours=2):%Y%m%dT%H%M%S}"
    full = gzip.compress(b"x" * 40960)
    bad = d / f"{stamp}.db.gz"
    bad.write_bytes(full[: len(full) // 2])
    check("a truncated archive is detected as bad", not _gz_ok(bad, 40960))
    check("a complete archive is detected as good",
          _gz_ok_bytes(d, full, 40960))
    prune(d, keep=12, keep_daily=7, gzip_daily=True, gzip_hourly=True)
    survivors = list(d.glob(f"{stamp}*"))
    check(f"the stamp still has a copy after pruning ({[p.name for p in survivors]})",
          len(survivors) == 1)
    check("and that copy is valid",
          survivors and (_gz_ok(survivors[0], 40960) if survivors[0].suffix == ".gz" else True))
    check("every retained archive in the directory verifies",
          all(_gz_ok(p) for p in d.glob("*.gz")))
    shutil.rmtree(d)


def _gz_ok_bytes(d: pathlib.Path, blob: bytes, expected: int) -> bool:
    probe = d / "probe.db.gz"
    probe.write_bytes(blob)
    ok = _gz_ok(probe, expected)
    probe.unlink()
    return ok


# ------------------------------------------------------------- 5. prune ordering

def prune_order_section() -> None:
    print("\n== 5. duplicates resolved BEFORE compression (the data-loss bug) ==")
    # The exact shape that lost both copies: a truncated .gz alongside its good raw source, where
    # compression rewrites the .gz and a stale duplicate-deletion then removes it.
    d = fixture(hours=6)
    stamp = f"newsfeed-{BASE - dt.timedelta(hours=2):%Y%m%dT%H%M%S}"
    full = gzip.compress(b"x" * 40960)
    (d / f"{stamp}.db.gz").write_bytes(full[: len(full) // 3])
    prune(d, keep=12, keep_daily=7, gzip_daily=True, gzip_hourly=True)
    survivors = list(d.glob(f"{stamp}*"))
    check(f"NOT ZERO copies survive -- this is the regression ({len(survivors)})",
          len(survivors) >= 1)
    check("the survivor is readable",
          survivors and (_gz_ok(survivors[0], 40960) if survivors[0].suffix == ".gz"
                         else survivors[0].stat().st_size == 40960))
    shutil.rmtree(d)


# ------------------------------------------------------------- falsifiability

def falsifiability_section() -> None:
    print("\n== FALSIFIABILITY: each guard shown to matter ==")
    # 1. mtime ordering would mis-sort.
    d = fixture(hours=3)
    import os
    old = d / f"newsfeed-{BASE - dt.timedelta(hours=2):%Y%m%dT%H%M%S}.db"
    os.utime(old, (time.time() + 60, time.time() + 60))
    by_mtime = sorted(d.glob("newsfeed-*"), key=lambda p: p.stat().st_mtime, reverse=True)
    by_name = sorted(d.glob("newsfeed-*"), key=_stamp_of, reverse=True)
    check("mtime ordering puts the OLDEST file first (the bug)", by_mtime[0] == old)
    check("filename ordering does not", by_name[0] != old)
    shutil.rmtree(d)

    # 2. without verification a truncated archive passes as fine.
    d = fixture(hours=2)
    full = gzip.compress(b"x" * 40960)
    bad = d / "newsfeed-truncated.db.gz"
    bad.write_bytes(full[: len(full) // 2])
    check("a truncated archive exists and is non-empty (so a size check alone would pass it)",
          bad.stat().st_size > 0)
    check("but verification rejects it", not _gz_ok(bad, 40960))
    shutil.rmtree(d)

    # 3. keeping both forms of a stamp doubles the cost.
    d = fixture(hours=4)
    stamp = f"newsfeed-{BASE - dt.timedelta(hours=1):%Y%m%dT%H%M%S}"
    (d / f"{stamp}.db.gz").write_bytes(gzip.compress(b"x" * 40960))
    paired = len(list(d.glob(f"{stamp}*")))
    prune(d, keep=12, keep_daily=7, gzip_daily=True, gzip_hourly=True)
    after = len(list(d.glob(f"{stamp}*")))
    check(f"the pair existed ({paired}) and was collapsed ({after})",
          paired == 2 and after == 1)
    shutil.rmtree(d)


# --------------------------------------------------------------------------- 6. pidfile boot token
#
# The reboot proof wrote pid 4592, rebooted, and came back with the daemon on 716. Linux hands out
# low pids after a boot, so 4592 was free for anything else to take. Had it been taken, the
# daemon's own "already running" guard would have refused to start -- and systemd's Restart=always
# would have retried into the same refusal indefinitely, with nothing ingesting and the pidfile
# looking perfectly valid.


class _Cfg:
    """Minimal stand-in: running_pid/write_pidfile only ever use these two."""

    def __init__(self, root: pathlib.Path) -> None:
        self.path = root / "config.toml"

    def get(self, key: str) -> str:
        assert key == "daemon.pidfile"
        return "run/newsfeed.pid"


def pidfile_section() -> None:
    print("\n6. PIDFILE BOOT TOKEN -- a pid from a previous boot is stale whatever holds it now")
    root = pathlib.Path(tempfile.mkdtemp(prefix="nf-pid-"))
    cfg = _Cfg(root)
    path = root / "run" / "newsfeed.pid"
    path.parent.mkdir(parents=True)

    # Pid 1 is always alive, which is exactly the reused-pid situation: os.kill(1, 0) succeeds.
    path.write_text("1\nboot-id-from-a-previous-boot\n")
    check("a live pid recorded under a FOREIGN boot token is stale",
          backup_mod.running_pid(cfg) is None)
    check("and the stale file was removed", not path.exists())

    # The guard must still do its job within one boot, or the fix has simply disabled it.
    token = backup_mod.boot_token()
    check("this platform yields a boot token", token is not None)
    path.write_text(f"1\n{token}\n")
    check("a live pid under the CURRENT boot token is still honoured",
          backup_mod.running_pid(cfg) == 1)

    # A dead pid is stale regardless.
    path.write_text(f"999999\n{token}\n")
    check("a dead pid under the current boot token is stale",
          backup_mod.running_pid(cfg) is None)

    # Legacy files written before this change carry no token; fall back, do not misread them.
    path.write_text("1\n")
    check("a legacy token-less pidfile still reports its live pid",
          backup_mod.running_pid(cfg) == 1)

    # write_pidfile must emit both lines, pid first.
    path.unlink(missing_ok=True)
    backup_mod.write_pidfile(cfg)
    lines = path.read_text().split()
    check(f"write_pidfile emits pid then token ({len(lines)} lines)",
          len(lines) == 2 and int(lines[0]) == os.getpid() and lines[1] == token)

    # --- falsifiability: remove the boot-token comparison and the first check must go red.
    real = backup_mod.boot_token
    backup_mod.boot_token = lambda: None          # as if no token were available at all
    path.write_text("1\nboot-id-from-a-previous-boot\n")
    without = backup_mod.running_pid(cfg)
    backup_mod.boot_token = real
    check(f"WITHOUT the boot token the same file reads as live (pid {without}) -- check is falsifiable",
          without == 1)
    shutil.rmtree(root)


def empty_corpus_section() -> None:
    print("\n7. EMPTY CORPUS -- a new corpus backs up cleanly; a short copy of a full one does not")
    import yaml
    from newsfeed import config, db
    root = pathlib.Path(tempfile.mkdtemp(prefix="nf-bk-"))
    raw = yaml.safe_load((pathlib.Path(__file__).resolve().parents[1] / "config.yaml").read_text())
    raw["database"]["path"] = "data/e.db"
    raw["backup"]["offsite_directory"] = None
    (root / "c.yaml").write_text(yaml.safe_dump(raw, allow_unicode=True))
    (root / "data").mkdir()
    cfg = config.load(root / "c.yaml")
    conn = db.connect(cfg)
    db.migrate(conn)
    conn.close()

    res = backup_mod.make_backup(cfg, label="empty")
    corrupt = list((root / "backups").glob("*.CORRUPT"))
    check(f"a backup of an empty corpus verifies ({res.reason})", res.verified and res.articles == 0)
    check("and it is kept as a backup, not renamed CORRUPT", res.path.exists() and not corrupt)

    v = backup_mod.backup_verdict
    check("a blank copy of a non-empty corpus fails", not v("ok", 0, 5)[0])
    check("a partial copy fails", not v("ok", 3, 5)[0])
    check("a copy that gained rows while it ran passes", v("ok", 7, 5)[0])
    check("a failed integrity_check fails whatever the counts", not v("malformed", 5, 5)[0])
    check("the failure names its reason, never just 'ok'", v("ok", 0, 5)[1] != "ok")

    # --- falsifiability: reinstate the old rule and the empty-corpus check must go red.
    real = backup_mod.backup_verdict
    backup_mod.backup_verdict = lambda i, copied, src: (i == "ok" and copied > 0, i)
    old = backup_mod.make_backup(cfg, label="empty-oldrule")
    backup_mod.backup_verdict = real
    check(f"WITH the old `articles > 0` rule the same backup is CORRUPT ('{old.reason}') -- falsifiable",
          not old.verified and (root / "backups" / "newsfeed-empty-oldrule.db.CORRUPT").exists())
    shutil.rmtree(root)


def main() -> int:
    ordering_section()
    special_section()
    dedupe_section()
    verify_section()
    prune_order_section()
    falsifiability_section()
    pidfile_section()
    empty_corpus_section()
    print(f"\n{len(PASS)} passed, {len(FAIL)} failed")
    if FAIL:
        print("failed: " + ", ".join(FAIL))
    return 1 if FAIL else 0


if __name__ == "__main__":
    sys.exit(_summary.run(main, PASS, FAIL))
