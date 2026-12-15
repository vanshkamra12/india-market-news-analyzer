"""Backups of the corpus, and a pidfile so the daemon can be stopped reliably.

The 4,000+ raw payloads with trust-labelled timestamps cannot be reconstructed: RSS feeds
expose only a rolling window, so anything not captured at the time is gone permanently.
The daemon is replaceable; the dataset is not.

Backups use SQLite's own backup API rather than a file copy. A copy of a live WAL database
can be torn -- the .db file may be missing pages still sitting in the -wal. The backup API
produces a consistent snapshot while the daemon keeps writing, and every backup is then
opened and integrity-checked before it is allowed to count as one.
"""

from __future__ import annotations

import os
import re
import subprocess
import shutil
import sqlite3
import threading
import time
from dataclasses import dataclass
from pathlib import Path

from .db import utcnow


@dataclass
class BackupResult:
    path: Path
    bytes: int
    articles: int
    raw_payloads: int
    integrity: str
    verified: bool
    elapsed_ms: float
    reason: str = "ok"


def backup_verdict(integrity: str, copied_articles: int, source_articles: int) -> tuple[bool, str]:
    """Is a finished copy a backup? Integrity must be clean and the copy must hold at least every
    article the source held before the copy began (articles are append-only, so it can only hold
    more). This replaced `articles > 0`, which rejected the first backup of a brand-new corpus as
    CORRUPT while printing "FAILED VERIFICATION: ok", and which a partial copy would have passed."""
    if integrity != "ok":
        return False, f"integrity_check: {integrity}"
    if copied_articles < source_articles:
        return False, f"copy holds {copied_articles} articles, the source held {source_articles}"
    return True, "ok"


class BackupCancelled(Exception):
    """A backup abandoned because the daemon is stopping. The partial file has been removed."""


def _interrupt_when(cancel: threading.Event, conn: sqlite3.Connection, done: threading.Event) -> None:
    """Interrupt `conn` once `cancel` is set, repeatedly until `done`.

    Repeated because sqlite3_interrupt() is a no-op when it lands before a statement starts.
    """
    while not done.is_set():
        if cancel.wait(0.2):
            conn.interrupt()


@dataclass
class Snapshot:
    """A finished copy, not yet verified. Produced under the write lock; verified outside it."""
    target: Path
    target_dir: Path
    source_articles: int
    started: float


def _discard(target: Path) -> None:
    for suffix in ("", "-journal", "-wal", "-shm"):
        Path(str(target) + suffix).unlink(missing_ok=True)


def make_backup(cfg, label: str | None = None,
                cancel: threading.Event | None = None) -> BackupResult:
    """Consistent snapshot, then verify it opens and passes integrity_check.

    `cancel` makes it abandonable. Both phases are interruptible: the copy through its progress
    callback, the check through sqlite3_interrupt from a watcher thread. A cancelled backup leaves
    no file behind: a half-written copy must never be mistaken for a backup.

    The two phases are also exposed separately, because only the first needs the daemon's write
    lock (L114). copy_snapshot() must exclude writers: SQLite restarts backup() whenever another
    connection writes the source. finish_backup() reads only the copy and the backup directory --
    integrity_check, counts, verdict, prune (which gzips the previous 2 GB hourly) and the offsite
    mirror -- so it runs with the lock released. Held across both, it stalled ingestion writes for
    5-19 minutes every hour.
    """
    snap = copy_snapshot(cfg, label, cancel)
    return finish_backup(cfg, snap, cancel)


def copy_snapshot(cfg, label: str | None = None,
                  cancel: threading.Event | None = None) -> Snapshot:
    """Phase 1, under the write lock: count, checkpoint, copy. Removes its partial file if cancelled."""
    started = time.perf_counter()
    source_path = cfg.db_path
    target_dir = (source_path.parent.parent / cfg.get("backup.directory")).resolve()
    target_dir.mkdir(parents=True, exist_ok=True)
    stamp = (label or utcnow().replace(":", "").replace("-", "")[:15])
    target = target_dir / f"newsfeed-{stamp}.db"
    try:
        source = sqlite3.connect(f"file:{source_path}?mode=ro", uri=True)
        try:
            source_articles = source.execute("SELECT COUNT(*) FROM articles").fetchone()[0]
            # Flush the WAL into the main database first so the snapshot is not merely
            # consistent but also self-contained.
            try:
                sqlite3.connect(source_path).execute("PRAGMA wal_checkpoint(FULL)")
            except sqlite3.OperationalError:
                pass                                # a busy writer is fine; backup() copes
            destination = sqlite3.connect(target)

            def _progress(status, remaining, total):
                if cancel is not None and cancel.is_set():
                    raise BackupCancelled("stop requested during the copy")
            try:
                source.backup(destination, pages=4096, progress=_progress)
                # The copy inherits WAL mode from the source, so opening it spawns -wal and
                # -shm sidecars that linger beside every backup and are not covered by the
                # prune glob. Switching the copy to rollback journalling makes each backup a
                # single self-contained file, which is also what you want if one is ever
                # moved or restored by hand.
                destination.execute("PRAGMA journal_mode=DELETE")
            finally:
                destination.close()
        finally:
            source.close()
    except BackupCancelled:
        _discard(target)
        raise
    return Snapshot(target=target, target_dir=target_dir, source_articles=source_articles,
                    started=started)


def finish_backup(cfg, snap: Snapshot, cancel: threading.Event | None = None) -> BackupResult:
    """Phase 2, no lock needed: verify the copy, then rename it CORRUPT or prune and mirror."""
    target = snap.target
    try:
        # An untested backup is not a backup. Open it and count what matters.
        check = sqlite3.connect(f"file:{target}?mode=ro", uri=True, check_same_thread=False)
        done = threading.Event()
        if cancel is not None:
            threading.Thread(target=_interrupt_when, args=(cancel, check, done),
                             daemon=True).start()
        try:
            if cancel is not None and cancel.is_set():
                raise BackupCancelled("stop requested before verification")
            integrity = check.execute("PRAGMA integrity_check").fetchone()[0]
            articles = check.execute("SELECT COUNT(*) FROM articles").fetchone()[0]
            payloads = check.execute("SELECT COUNT(*) FROM raw_payloads").fetchone()[0]
        except sqlite3.OperationalError as exc:
            if cancel is not None and cancel.is_set():
                raise BackupCancelled(f"stop requested during verification ({exc})") from None
            raise
        finally:
            done.set()
            check.close()
    except BackupCancelled:
        _discard(target)
        raise

    verified, reason = backup_verdict(integrity, articles, snap.source_articles)
    result = BackupResult(
        path=target, bytes=target.stat().st_size, articles=articles,
        raw_payloads=payloads, integrity=integrity, verified=verified,
        elapsed_ms=(time.perf_counter() - snap.started) * 1000.0, reason=reason)
    if not result.verified:
        target.rename(target.with_suffix(".db.CORRUPT"))
    else:
        prune(snap.target_dir, int(cfg.get("backup.keep")),
              int(cfg.get("backup.keep_daily")),
              gzip_daily=bool(cfg.get("backup.gzip_daily", False)),
              gzip_hourly=bool(cfg.get("backup.gzip_hourly", False)))
        _mirror_offsite(cfg, target)
    return result


def _mirror_offsite(cfg, source: Path) -> Path | None:
    """Copy at most one backup per day to a physically separate location.

    Hourly local backups protect against corruption and mistakes. They do not protect
    against the disk failing, because they live on the same filesystem as the live
    database. This mirrors one snapshot a day to a synced directory so a disk failure is
    survivable; daily rather than hourly to keep the sync volume bounded, since each
    snapshot is ~120 MB and growing with the corpus.
    """
    target_dir = cfg.get("backup.offsite_directory", None)
    if not target_dir:
        return None
    destination = Path(target_dir).expanduser()
    try:
        destination.mkdir(parents=True, exist_ok=True)
        stamp = utcnow()[:10]
        final = destination / f"newsfeed-{stamp}.db"
        if final.exists():
            return None                          # already mirrored today
        shutil.copy2(source, final)
        for old in sorted(destination.glob("newsfeed-*.db"),
                          key=lambda p: p.stat().st_mtime,
                          reverse=True)[int(cfg.get("backup.offsite_keep", 7)):]:
            old.unlink()
        return final
    except Exception:
        return None                              # offsite failure must never stop ingestion


def _gz_uncompressed_size(path: Path) -> int:
    """Decompress fully and return the byte count. Streams, so a huge file costs no memory."""
    import gzip as _gzip
    total = 0
    with _gzip.open(path, "rb") as fh:
        while True:
            chunk = fh.read(4 * 1024 * 1024)
            if not chunk:
                break
            total += len(chunk)
    return total


def _gz_ok(path: Path, expected: int | None = None) -> bool:
    """True if the archive decompresses cleanly, and to `expected` bytes when given."""
    try:
        size = _gz_uncompressed_size(path)
    except Exception:
        return False
    return size == expected if expected is not None else size > 0


_RE_STAMP = __import__("re").compile(r"newsfeed-(\d{8}T\d{6})")


def _stamp_of(path: Path) -> "object":
    """Timestamp from the FILENAME, not mtime.

    Compressing a daily rewrites its mtime, which would reorder the retention window and make
    a just-archived daily look like the newest hourly. The name carries the real instant.
    """
    import datetime as _dt
    import re as _re
    m = _re.search(r"newsfeed-(\d{8}T\d{6})", path.name)
    if m:
        try:
            return _dt.datetime.strptime(m.group(1), "%Y%m%dT%H%M%S")
        except ValueError:
            pass
    return _dt.datetime.fromtimestamp(path.stat().st_mtime)


def prune(directory: Path, keep: int, keep_daily: int = 14,
          gzip_daily: bool = False, gzip_hourly: bool = False) -> list[Path]:
    """Tiered retention: the newest N hourly, plus one per day beyond that.

    Flat "keep the newest 24" does not survive a run measured in weeks. At 18k articles
    each snapshot is ~120 MB, so 24 of them is 2.9 GB and grows with the corpus; a month
    in, a flat window is both larger and shallower than you want. Keeping one per day
    beyond the hourly window costs little and preserves the ability to go back further
    than a day when something turns out to have gone wrong earlier.

    Never touches .CORRUPT files.
    """
    import datetime as _dt
    import gzip as _gzip
    import re as _re
    import shutil as _shutil

    # Both forms are listed. Compressed dailies MUST be matched by the glob -- a retention
    # sweep that cannot see the files it created leaves them to accumulate forever, which is
    # how 222 orphaned sidecars built up before anyone noticed.
    candidates = list(directory.glob("newsfeed-*.db")) + list(directory.glob("newsfeed-*.db.gz"))

    # Only timestamped snapshots take part in the hourly/daily window. `newsfeed-onstop.db` has no
    # timestamp in its name, so _stamp_of falls back to mtime -- and compressing it rewrites that
    # mtime to "now", which made it sort as the newest backup and steal the keep-raw slot. It is a
    # special-purpose copy taken when the daemon stops; it is preserved, but it is not an hourly.
    special_all = [p for p in candidates if not _RE_STAMP.search(p.name)]
    # Special copies need the same duplicate collapse. `newsfeed-onstop.db` is OVERWRITTEN on each
    # daemon stop, so an earlier compressed copy is simply stale -- and leaving the pair cost a
    # full 388 MB. Keep whichever is newer by mtime; for onstop that is normally the fresh raw
    # file, which is also the one a restore wants.
    special: list[Path] = []
    special_dupes: list[Path] = []
    _groups: dict = {}
    for path in special_all:
        key = path.name[:-3] if path.name.endswith(".gz") else path.name
        _groups.setdefault(key, []).append(path)
    for _key, group in _groups.items():
        group.sort(key=lambda p: p.stat().st_mtime, reverse=True)
        special.append(group[0])
        special_dupes.extend(group[1:])
    stamped = [p for p in candidates if _RE_STAMP.search(p.name)]

    # A snapshot may exist as BOTH .db and .db.gz if a previous compression left the raw file
    # behind. The compressed form wins and the raw duplicate is dropped, otherwise the pair costs
    # a full extra copy -- 405 MB was being wasted exactly this way.
    by_stamp: dict = {}
    duplicates: list[Path] = []
    for path in sorted(stamped, key=lambda p: (p.name, p.suffix != ".gz")):
        key = _RE_STAMP.search(path.name).group(1)
        prior = by_stamp.get(key)
        if prior is None:
            by_stamp[key] = path
        elif prior.suffix == ".gz" and path.suffix != ".gz":
            # Keep the compressed one only if it is actually complete; a truncated archive must
            # never be allowed to displace a good raw copy.
            if _gz_ok(prior, path.stat().st_size):
                duplicates.append(path)
            else:
                duplicates.append(prior)
                by_stamp[key] = path
        elif prior.suffix != ".gz" and path.suffix == ".gz":
            if _gz_ok(path, prior.stat().st_size):
                duplicates.append(prior)
                by_stamp[key] = path
            else:
                duplicates.append(path)
        else:
            duplicates.append(path)

    backups = sorted(by_stamp.values(), key=lambda p: _stamp_of(p), reverse=True)
    protected = set(backups[:keep])
    hourly = set(backups[:keep])
    seen_days: set[str] = set()
    dailies: list[Path] = []
    for path in backups[keep:]:
        day = _stamp_of(path).strftime("%Y-%m-%d")
        if day not in seen_days and len(seen_days) < keep_daily:
            seen_days.add(day)
            protected.add(path)                 # the newest snapshot of that day
            dailies.append(path)

    # Resolve duplicates FIRST. Computing the duplicate list before compressing and applying it
    # after is a data-loss bug: compression rewrites a truncated .gz into a good one, and the
    # stale deletion then removes that good archive after the raw copy has already been unlinked,
    # leaving nothing. Deleting duplicates up front means compression only ever sees survivors.
    removed: list[Path] = []
    for path in duplicates + special_dupes:
        if path.exists():
            path.unlink()
            removed.append(path)
    protected -= set(duplicates) | set(special_dupes)
    backups = [b for b in backups if b.exists()]
    dailies = [d for d in dailies if d.exists()]

    # Compress every retained copy. The hourly window was originally left raw for an instant
    # restore, but 12 uncompressed hourlies are 73% of the disk bill and moving them to gzip
    # (measured 2.02x on a real 405 MB snapshot) roughly doubles the runway. A restore now pays
    # ~30s of decompression, which is a cheap price for months of headroom.
    #
    # The single newest copy is deliberately left raw: it is the one a panic restore reaches for,
    # it is replaced within the hour anyway, and keeping it uncompressed costs one DB of space.
    # Done before deletion so a failure here cannot lose a protected file.
    to_compress = list(dailies)
    if gzip_hourly:
        to_compress = [p for p in sorted(protected, key=_stamp_of, reverse=True)[1:]]
    if gzip_daily or gzip_hourly:
        for path in to_compress:
            if path.suffix == ".gz":
                continue
            target = path.with_name(path.name + ".gz")
            expected = path.stat().st_size
            try:
                with path.open("rb") as src, _gzip.open(target, "wb", compresslevel=6) as dst:
                    _shutil.copyfileobj(src, dst, length=1024 * 1024)
                # VERIFY before deleting the source. A truncated archive is worse than no
                # archive: it looks like a backup and restores to nothing. One 90 MB stub of a
                # 388 MB snapshot got this far before the check existed.
                if _gz_uncompressed_size(target) != expected:
                    raise OSError(f"archive incomplete: {target.name}")
            except Exception:
                if target.exists():
                    target.unlink()              # never leave a half-written archive
                continue
            protected.add(target)
            path.unlink()
            for suffix in ("-wal", "-shm"):
                sidecar = path.with_name(path.name + suffix)
                if sidecar.exists():
                    sidecar.unlink()
            protected.discard(path)

    removed = []
    # Special copies are never pruned and never compressed-into-the-window; keep them as found.
    protected |= set(special)
    for path in backups:
        if path in protected or not path.exists():
            continue
        path.unlink()
        removed.append(path)
        # Sidecars are not matched by the glob above; without this they accumulate
        # forever. 222 orphans had built up before this was noticed.
        for suffix in ("-wal", "-shm"):
            sidecar = path.with_name(path.name + suffix)
            if sidecar.exists():
                sidecar.unlink()
                removed.append(sidecar)
    return removed


def restore(cfg, backup_path: Path, target: Path) -> dict:
    """Restore a backup to a target path and report what came back."""
    shutil.copy2(backup_path, target)
    conn = sqlite3.connect(f"file:{target}?mode=ro", uri=True)
    try:
        return {
            "integrity": conn.execute("PRAGMA integrity_check").fetchone()[0],
            "articles": conn.execute("SELECT COUNT(*) FROM articles").fetchone()[0],
            "raw_payloads": conn.execute("SELECT COUNT(*) FROM raw_payloads").fetchone()[0],
            "stories": conn.execute("SELECT COUNT(*) FROM stories").fetchone()[0],
            "events": conn.execute("SELECT COUNT(*) FROM events").fetchone()[0],
            "foreign_key_violations": len(conn.execute("PRAGMA foreign_key_check").fetchall()),
        }
    finally:
        conn.close()


# ------------------------------------------------------------------ pidfile

def pidfile_path(cfg) -> Path:
    return (cfg.path.parent / cfg.get("daemon.pidfile")).resolve()


def boot_token() -> str | None:
    """An identifier for the current boot, or None on a platform that cannot give one.

    A bare pid is not enough to decide whether a pidfile is stale. Pids restart from low
    numbers at boot, so a pid written before a reboot can be in use by an unrelated
    process afterwards -- the VM reboot test wrote 4592 and came back with the daemon on
    716, leaving 4592 free to be handed to anything. os.kill(4592, 0) would then succeed
    and the daemon would refuse to start, forever, because Restart=always retries into
    the same refusal. Pairing the pid with the boot it belongs to makes that decidable.
    """
    try:  # Linux
        return Path("/proc/sys/kernel/random/boot_id").read_text().strip()
    except OSError:
        pass
    try:  # macOS
        out = subprocess.run(
            ["sysctl", "-n", "kern.boottime"], capture_output=True, text=True, timeout=5
        )
        if out.returncode == 0:
            m = re.search(r"sec\s*=\s*(\d+)", out.stdout)
            if m:
                return f"boottime:{m.group(1)}"
    except (OSError, subprocess.SubprocessError):
        pass
    return None


def write_pidfile(cfg) -> Path:
    path = pidfile_path(cfg)
    path.parent.mkdir(parents=True, exist_ok=True)
    # pid on the first line so anything that reads only the first line still works.
    token = boot_token()
    path.write_text(f"{os.getpid()}\n" + (f"{token}\n" if token else ""))
    return path


def clear_pidfile(cfg) -> None:
    try:
        pidfile_path(cfg).unlink()
    except FileNotFoundError:
        pass


def running_pid(cfg) -> int | None:
    """The daemon's pid if it is actually alive, else None (and the stale file is cleared).

    Stopping the daemon by matching its command line failed once during the reprocess
    proof -- the real argv was the full framework interpreter path, not "python -m
    newsfeed" -- and it kept writing to the database mid-measurement. A pidfile removes
    the guesswork.
    """
    path = pidfile_path(cfg)
    if not path.exists():
        return None
    try:
        lines = path.read_text().split()
        pid = int(lines[0])
    except (ValueError, IndexError, OSError):
        return None
    recorded_boot = lines[1] if len(lines) > 1 else None

    # A pidfile from an earlier boot is stale whatever its pid now points at. Checked
    # before os.kill, because the whole hazard is that os.kill succeeds on a reused pid.
    if recorded_boot is not None:
        current = boot_token()
        if current is not None and current != recorded_boot:
            path.unlink(missing_ok=True)
            return None

    try:
        os.kill(pid, 0)
    except ProcessLookupError:
        path.unlink(missing_ok=True)
        return None
    except PermissionError:
        return pid
    return pid
