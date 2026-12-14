#!/usr/bin/env bash
# Two independent checks that the ingestion daemon is alive, for use across a reboot.
#
#   A) systemd says the unit is active -- a process exists.
#   B) the database received a clean fetch_log row recently -- it is actually WORKING.
#
# B is the one that matters. This project has already been bitten by a feed returning HTTP 200
# while storing nothing, so "the process is up" is not evidence of ingestion. A reboot proof that
# checked only A would pass with a daemon that came back and did nothing.
set -u
ROOT="$(cd "$(dirname "$0")/.." && pwd)"
PY="$ROOT/.venv/bin/python"
BOOT_EPOCH=$(date -d "$(uptime -s)" +%s)

echo "boot_id        : $(cat /proc/sys/kernel/random/boot_id)"
echo "booted at      : $(uptime -s) UTC   ($(uptime -p))"
echo "unit active    : $(systemctl is-active newsfeed.service || true)"
echo "main PID       : $(systemctl show -p MainPID --value newsfeed.service)"
echo "NRestarts      : $(systemctl show -p NRestarts --value newsfeed.service)"

"$PY" - "$BOOT_EPOCH" "$ROOT/data/newsfeed.db" <<'PY'
import datetime as dt
import sqlite3
import sys

boot = int(sys.argv[1])
bootiso = dt.datetime.fromtimestamp(boot, dt.timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")
conn = sqlite3.connect(f"file:{sys.argv[2]}?mode=ro", uri=True, timeout=30)
q = lambda s, *a: conn.execute(s, a).fetchone()[0]
now = dt.datetime.now(dt.timezone.utc).replace(tzinfo=None)

last = q("select max(started_at) from fetch_log where error_class is null")
age = None
if last:
    age = (now - dt.datetime.strptime(last[:19], "%Y-%m-%dT%H:%M:%S")).total_seconds()
print(f"last fetch_log : {last}  ({age:.0f}s ago)" if age is not None else "last fetch_log : none")
polls = q("select count(*) from fetch_log where started_at > ?", bootiso)
arts = q("select count(*) from articles where fetched_at > ?", bootiso)
srcs = q("select count(distinct source_id) from fetch_log where started_at > ?", bootiso)
enabled = q("select count(*) from sources where enabled=1")
print(f"since boot     : {polls} polls across {srcs}/{enabled} sources, {arts} new articles")
fresh = age is not None and age < 300
print(f"VERDICT        : {'POLLING' if (fresh and polls > 0) else 'NOT POLLING'}"
      f"   [fresh<300s={fresh} polls_since_boot={polls > 0}]")
PY
