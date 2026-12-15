#!/usr/bin/env python3
"""How long did each hourly backup stop ingestion writes? Light; runs on the VM.

    ./.venv/bin/python scripts/backup_stall_report.py --last 24
    ./.venv/bin/python scripts/backup_stall_report.py --since 2026-12-16T00:00:00 --last 24

For every verified backup in logs/daemon.log (its name carries the copy's start time), it reads
fetch_log in a window from 10 min before to 30 min after that start and reports:

  stall  -- the longest gap between consecutive COMMITS (fetch_log.finished_at is written after the
            write lock is acquired, so it is a commit time). This is what ingestion and the
            liveness alarm feel.
  freeze -- the longest gap between consecutive poll STARTS. Polls keep starting while commits wait,
            so this stays small unless the event loop itself is blocked.

A healthy window still has gaps of tens of seconds (tier-2 cadence), so the floor is not zero.
Backups taken within 20 min of a daemon start (the on-start backup) are listed but left out of the
summary: their window contains the restart gap, which is not a backup stall.

Written for L113/L114, where before the fix every hourly backup stalled commits for 5-19 min.
"""
from __future__ import annotations

import argparse
import datetime as dt
import re
import sqlite3
import statistics
import subprocess
from pathlib import Path

# Path.cwd() when piped in on stdin (`python - < script`), so it can measure a host before deploy.
_HERE = Path(globals().get("__file__", "<stdin>"))
ROOT = _HERE.resolve().parents[1] if _HERE.is_file() else Path.cwd()
STAMP = re.compile(r"^backup newsfeed-(\d{8}T\d{6})\.db: .*verified")


def parse(ts: str) -> dt.datetime:
    return dt.datetime.strptime(ts[:19], "%Y-%m-%dT%H:%M:%S")


def backup_starts(log: Path) -> list[dt.datetime]:
    out = []
    with log.open(errors="replace") as fh:
        for line in fh:
            m = STAMP.match(line)
            if m:
                out.append(dt.datetime.strptime(m.group(1), "%Y%m%dT%H%M%S"))
    return sorted(set(out))


def daemon_starts() -> list[dt.datetime]:
    try:
        r = subprocess.run(["journalctl", "-u", "newsfeed.service", "-o", "short-iso", "--no-pager",
                            "-q", "--grep", "Started newsfeed.service"],
                           capture_output=True, text=True, timeout=60)
    except (OSError, subprocess.SubprocessError):
        return []
    out = []
    for line in r.stdout.splitlines():
        try:
            out.append(dt.datetime.fromisoformat(line.split()[0]).astimezone(dt.timezone.utc)
                       .replace(tzinfo=None))
        except (ValueError, IndexError):
            pass
    return out


def max_gap(times: list[dt.datetime]) -> tuple[float, dt.datetime | None]:
    best, at = 0.0, None
    for a, b in zip(times, times[1:]):
        g = (b - a).total_seconds()
        if g > best:
            best, at = g, a
    return best, at


def measure(conn: sqlite3.Connection, start: dt.datetime) -> dict:
    lo, hi = start - dt.timedelta(minutes=10), start + dt.timedelta(minutes=30)
    rows = conn.execute(
        "SELECT started_at, finished_at FROM fetch_log WHERE started_at BETWEEN ? AND ?",
        ((lo - dt.timedelta(minutes=25)).isoformat(), hi.isoformat())).fetchall()
    commits = sorted(t for t in (parse(f) for _, f in rows if f) if lo <= t <= hi)
    starts = sorted(t for t in (parse(s) for s, _ in rows) if lo <= t <= hi)
    stall, stall_at = max_gap([lo] + commits + [hi])
    freeze, _ = max_gap([lo] + starts + [hi])
    return {"stall": stall, "stall_at": stall_at, "freeze": freeze, "commits": len(commits)}


def main() -> int:
    ap = argparse.ArgumentParser()
    ap.add_argument("--db", default=str(ROOT / "data" / "newsfeed.db"))
    ap.add_argument("--log", default=str(ROOT / "logs" / "daemon.log"))
    ap.add_argument("--last", type=int, default=24, help="hourly backups to report")
    ap.add_argument("--since", help="only backups starting at/after this UTC time")
    ap.add_argument("--until", help="only backups starting before this UTC time")
    a = ap.parse_args()

    now = dt.datetime.now(dt.timezone.utc).replace(tzinfo=None)
    starts = [s for s in backup_starts(Path(a.log))
              if s + dt.timedelta(minutes=30) < now                       # window complete
              and (not a.since or s >= parse(a.since)) and (not a.until or s < parse(a.until))]
    boots = daemon_starts()
    conn = sqlite3.connect(f"file:{a.db}?mode=ro", uri=True, timeout=30)
    rows, hourly = [], []
    for s in starts:
        on_start = any(timedelta_ok(b, s) for b in boots)
        if not on_start:
            hourly.append(s)
    picked = hourly[-a.last:] if a.since is None else hourly[:a.last]
    extra = [s for s in starts if s not in hourly and picked and picked[0] <= s <= picked[-1]]
    for s in sorted(picked + extra):
        m = measure(conn, s)
        rows.append((s, s in extra, m))
        print(f"  {s:%Y-%m-%d %H:%M:%S}  stall {m['stall']:6.0f}s  freeze {m['freeze']:5.0f}s  "
              f"commits {m['commits']:4d}" + ("   (on-start backup, not counted)" if s in extra else ""))
    vals = [m["stall"] for _, extra_, m in rows if not extra_]
    if not vals:
        print("  no complete hourly backups in range")
        return 1
    fz = [m["freeze"] for _, extra_, m in rows if not extra_]
    print(f"\n  {len(vals)} hourly backups {picked[0]:%Y-%m-%d %H:%M} .. {picked[-1]:%Y-%m-%d %H:%M}")
    print(f"  stall  median {statistics.median(vals):5.0f}s  max {max(vals):5.0f}s  "
          f">300s {sum(v > 300 for v in vals)}  >900s {sum(v > 900 for v in vals)}")
    print(f"  freeze median {statistics.median(fz):5.0f}s  max {max(fz):5.0f}s")
    return 0


def timedelta_ok(boot: dt.datetime, backup_start: dt.datetime) -> bool:
    return dt.timedelta(0) <= backup_start - boot <= dt.timedelta(minutes=20)


if __name__ == "__main__":
    raise SystemExit(main())
