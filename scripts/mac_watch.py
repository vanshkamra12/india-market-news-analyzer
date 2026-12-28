#!/usr/bin/env python3
"""Watch the VM from the Mac, and push to the same ntfy topic.

This is the dead-man half of the alerting. scripts/alerts.py runs ON the VM, so it can report a
dead daemon, a barren feed or a full disk -- but it cannot report the VM itself being down, or
Oracle reclaiming the instance for idleness, because in those cases nothing runs to send the
message. A second observer elsewhere is the only thing that covers that case.

The Mac is an imperfect observer: it sleeps, so coverage has holes. That is stated rather than
hidden. It is still a genuinely independent one -- different machine, different network, different
power -- which is what the project's second-method rule asks for. A fully independent dead-man
would need a third-party cron; this is deliberately the cheap version.

Two checks:
  vm_reachable -- ssh answers at all.
  vm_polling   -- the VM's database received a clean poll within 15 min, which is the same
                  criterion scripts/alerts.py uses, so the two observers agree by construction.
Plus two local ones, since the Mac now holds the long archive:
  mac_disk       -- the disk the archive lives on.
  archive_stale  -- the last successful archive pull (`_last_pull_ok` in archive/marks.json, written
                    only after every chunk transferred and verified) is older than 48 h. Nothing else
                    notices a pull that keeps not happening: skipped slots and failures are silent.
"""
from __future__ import annotations

import datetime as dt
import importlib.util
import json
import os
import shutil
import subprocess
import sys

HERE = os.path.dirname(os.path.abspath(__file__))
ROOT = os.path.dirname(HERE)

spec = importlib.util.spec_from_file_location("alerts", os.path.join(HERE, "alerts.py"))
alerts = importlib.util.module_from_spec(spec)
spec.loader.exec_module(alerts)

_spec = importlib.util.spec_from_file_location("vm_target", os.path.join(HERE, "vm_target.py"))
vm_target = importlib.util.module_from_spec(_spec)
_spec.loader.exec_module(vm_target)

# Host and key come from .vm_host / .vm_key (or the environment), never from code; see
# vm_target.py. Recovery writes .vm_root beside .vm_host: without it, recovering onto a host whose
# home is not /home/ubuntu leaves the watcher running `cd /home/ubuntu/news-analyzer`, which fails
# and is reported as "the VM did not answer" -- a false alarm that looks exactly like a dead host.
HOST = vm_target.host()
KEY = vm_target.key()
REMOTE = vm_target.remote_root()
STATE = os.path.join(ROOT, "run", "mac_watch_state.json")
LIVENESS_SEC = alerts.LIVENESS_SEC
MAC_DISK_PCT = 92          # the Mac already sits near 85%; alarm only on a real squeeze
ARCHIVE_MARKS = os.path.join(ROOT, "archive", "marks.json")
# Measured 2026-12-19 over 78 gaps between successful pulls, Oct 7 - Dec 18 (from delta names):
# median 23.9 h, p90 36.0 h, p95 54.1 h. Four exceeded 48 h (54, 67, 108, 111 h) and each was a real
# outage -- e.g. Nov 26-30, the Mac off its network (L113). Normal operation, including three
# dark-wake skips in a row (40 h, Dec 16-17, L114), stays under it.
ARCHIVE_STALE_SEC = 48 * 3600


def archive_check(marks_path: str, now: dt.datetime) -> tuple[bool, str]:
    """(firing, text) for the age of the last successful archive pull.

    A missing or unreadable marker fires: "no pull on record" is not a reason for silence.
    """
    try:
        with open(marks_path) as fh:
            stamp = json.load(fh).get("_last_pull_ok")
        last = dt.datetime.fromisoformat(stamp)
        if last.tzinfo is None:
            last = last.replace(tzinfo=dt.timezone.utc)
    except (OSError, ValueError, TypeError, AttributeError) as exc:
        return True, f"no successful archive pull on record ({type(exc).__name__}: {marks_path})"
    age_h = (now - last).total_seconds() / 3600
    if age_h * 3600 > ARCHIVE_STALE_SEC:
        return True, (f"archive is stale: last successful pull {age_h:.0f} h ago ({stamp}), "
                      f"limit {ARCHIVE_STALE_SEC // 3600} h")
    return False, f"archive fresh: last successful pull {age_h:.1f} h ago ({stamp})"


def probe() -> tuple[bool, float | None, str]:
    """(reachable, seconds since the VM's last clean poll, detail)."""
    script = (
        f"cd {REMOTE} && ./.venv/bin/python -c \""
        "import sqlite3,datetime as dt;"
        "c=sqlite3.connect('file:data/newsfeed.db?mode=ro',uri=True,timeout=20);"
        "p=c.execute('select max(started_at) from fetch_log where error_class is null')"
        ".fetchone()[0];"
        "print(p)\""
    )
    try:
        r = subprocess.run(
            ["ssh", "-i", KEY, "-o", "BatchMode=yes", "-o", "ConnectTimeout=25",
             "-o", "StrictHostKeyChecking=no", HOST, script],
            capture_output=True, text=True, timeout=90)
    except subprocess.TimeoutExpired:
        return False, None, "ssh timed out after 90s"
    if r.returncode != 0:
        return False, None, f"ssh rc={r.returncode}: {r.stderr.strip()[:160]}"
    stamp = r.stdout.strip().splitlines()[-1] if r.stdout.strip() else ""
    if not stamp or stamp == "None":
        return True, None, "reachable but fetch_log is empty"
    now = dt.datetime.now(dt.timezone.utc).replace(tzinfo=None)
    age = (now - dt.datetime.strptime(stamp[:19], "%Y-%m-%dT%H:%M:%S")).total_seconds()
    return True, age, f"last clean poll {age/60:.1f} min ago"


def main() -> int:
    # A missing .vm_host/.vm_key is a configuration error, not "the VM did not answer".
    vm_target.require(HOST, KEY)
    try:
        with open(STATE) as fh:
            state = json.load(fh)
    except (OSError, ValueError):
        state = {}

    reachable, age, detail = probe()
    # The text is written for whichever state actually holds: a notice that says "did not answer"
    # while the check is green is how an operator learns to distrust the channel.
    checks = [
        ("vm_reachable", not reachable,
         (f"the VM did not answer: {detail}" if not reachable else f"VM reachable, {detail}")),
        ("vm_polling",
         reachable and (age is None or age > LIVENESS_SEC),
         (detail if not reachable
          else f"the VM answered but is not ingesting: {detail}"
          if (age is None or age > LIVENESS_SEC)
          else f"VM ingesting normally, {detail}")),
    ]
    du = shutil.disk_usage(ROOT)
    pct = du.used / du.total * 100
    checks.append(("mac_disk", pct > MAC_DISK_PCT,
                   f"Mac disk {pct:.0f}% used, {du.free/2**30:.0f} GiB free (archive lives here)"))
    checks.append(("archive_stale", *archive_check(ARCHIVE_MARKS, dt.datetime.now(dt.timezone.utc))))

    # As in alerts.main(): the stored state is what the user was last TOLD. An edge whose push
    # failed (no DNS in a dark wake, ntfy HTTP 429 -- both in vmwatch.err.log, 2026-12) leaves the
    # state unchanged, so the next run retries it instead of the alert being lost for good.
    sent = 0
    for name, firing, text in checks:
        was = state.get(name, {}).get("firing", False)
        print(f"  {name:13s} {'FIRING ' if firing else 'ok     '} {text}")
        if firing != was:
            if firing:
                ok = alerts.push(f"newsfeed {name.upper()} (seen from the Mac)", text,
                                 "urgent", "rotating_light")
            else:
                ok = alerts.push(f"newsfeed {name} RECOVERED (seen from the Mac)", text,
                                 "default", "white_check_mark")
            if not ok:
                print(f"  {name:13s} notice NOT delivered; the next run retries it")
                state.setdefault(name, {"firing": was})["undelivered"] = text
                continue
            sent += 1
        state[name] = {"firing": firing, "detail": text,
                       "at": dt.datetime.now(dt.timezone.utc).isoformat(timespec="seconds")}

    os.makedirs(os.path.dirname(STATE), exist_ok=True)
    with open(STATE, "w") as fh:
        json.dump(state, fh, indent=1)
    print(f"  {sent} notification(s) sent")
    return 0


if __name__ == "__main__":
    sys.exit(main())
