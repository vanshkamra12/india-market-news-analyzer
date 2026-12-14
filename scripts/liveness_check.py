#!/usr/bin/env python3
"""Alarm if no successful fetch has happened recently.

The six-day outage was invisible because the only evidence was an absent log line. Nothing
polls a silence. This runs on its own launchd interval -- deliberately a SEPARATE agent from
the daemon, because a watchdog that dies with the thing it watches is not a watchdog.

Raises a real macOS notification, not a log entry, for the same reason: the previous failure
mode was precisely that nobody read the log.
"""
from __future__ import annotations

import datetime as dt
import json
import os
import sqlite3
import subprocess
import sys

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
DB = os.path.join(ROOT, "data", "newsfeed.db")
STATE = os.path.join(ROOT, "run", "liveness_state.json")
THRESHOLD_SEC = 15 * 60
# Re-notify at most this often while an outage persists, so a long outage reminds without
# producing one banner every interval.
RENOTIFY_SEC = 60 * 60
# AUTO-FLAGGING IS OFF, and the threshold below is not in use.
#
# The first production firing of this detector was a false positive on three CNBC feeds, every one
# of which was storing articles normally (258, 98 and 328 in the preceding 24 hours). Measuring
# what a barren run actually looks like on healthy feeds settled why:
#
#   cnbc18_economy   longest healthy barren run: 7 polls over 61 min; p95 gap between stored
#                    articles 834 min
#   cnbc18_market    6 polls over 27 min; p95 81 min
#   sebi_all         4 polls over 840 min -- SEBI simply publishes rarely
#
# A 200-item feed whose body changes on every poll (ordering, timestamps, ad slots) stores nothing
# on roughly half of those polls. Runs of five are routine, not pathological. And no single poll
# count can serve a feed that stores every 10 minutes alongside one that stores every 14 hours --
# which is precisely the mixed-cadence problem L11 is about, reinvented here and got wrong the
# same way.
#
# The MEASUREMENT is kept: v_ingestion_health still records changed_polls,
# changed_but_stored_nothing and consecutive_barren, so the signal is available and nothing is
# lost. Only the automatic degraded-flagging is disabled, until the threshold can be expressed as
# a multiple of each source's own cadence (L11). Set BARREN_AUTOFLAG = True to re-enable.
BARREN_AUTOFLAG = False
BARREN_THRESHOLD = 5


def notify(title: str, message: str) -> None:
    # osascript reaches the GUI session because this runs as a LaunchAgent in gui/<uid>.
    script = (f'display notification {json.dumps(message)} '
              f'with title {json.dumps(title)} sound name "Basso"')
    subprocess.run(["/usr/bin/osascript", "-e", script], check=False,
                   stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)


def load_state() -> dict:
    try:
        with open(STATE) as fh:
            return json.load(fh)
    except Exception:
        return {}


def save_state(d: dict) -> None:
    os.makedirs(os.path.dirname(STATE), exist_ok=True)
    tmp = STATE + ".tmp"
    with open(tmp, "w") as fh:
        json.dump(d, fh)
    os.replace(tmp, STATE)




def _clear_recovered(threshold: int) -> None:
    """Return a source to 'active' once it is storing again.

    Only clears degradations this check raised (identified by their reason text), so an unrelated
    degraded_reason set elsewhere is left alone.
    """
    try:
        conn = sqlite3.connect(DB, timeout=5)
        conn.execute("PRAGMA busy_timeout=5000")
        stale = [r[0] for r in conn.execute(
            "SELECT s.key FROM sources s JOIN v_ingestion_health h ON h.source_id = s.id "
            "WHERE s.status = 'degraded' "
            "AND s.degraded_reason = 'fetches succeed but new content stores no articles' "
            "AND h.consecutive_barren < ?", (threshold,))]
        for k in stale:
            conn.execute("UPDATE sources SET status='active', degraded_reason=NULL WHERE key=?",
                         (k,))
        conn.commit()
        conn.close()
        if stale:
            notify("newsfeed: feeds recovered",
                   f"No longer degraded: {', '.join(stale)}")
    except Exception:
        pass


def _mark_degraded(keys: list[str]) -> None:
    """Record the degradation on the source itself, so `sources check` shows it too.

    Written here rather than in the daemon on purpose: the daemon is the thing that might be
    failing, and a fault flag set only by the failing component is not a fault flag.
    """
    if not keys:
        return
    try:
        conn = sqlite3.connect(DB, timeout=5)
        conn.execute("PRAGMA busy_timeout=5000")
        for k in keys:
            conn.execute(
                "UPDATE sources SET status='degraded', degraded_reason=? "
                "WHERE key=? AND status != 'degraded'",
                ("fetches succeed but new content stores no articles", k))
        conn.commit()
        conn.close()
    except Exception:
        pass


def main() -> int:
    now = dt.datetime.now(dt.timezone.utc)
    state = load_state()

    # A read-only connection with a short timeout: the watchdog must never block the daemon,
    # and must report rather than hang if the database is busy.
    try:
        conn = sqlite3.connect(f"file:{DB}?mode=ro", uri=True, timeout=5)
        conn.execute("PRAGMA busy_timeout=5000")
        row = conn.execute(
            "SELECT MAX(started_at) FROM fetch_log "
            "WHERE http_status IS NOT NULL AND error_class IS NULL").fetchone()
        conn.close()
    except Exception as exc:
        notify("newsfeed: watchdog cannot read the database",
               f"{type(exc).__name__}: {exc}")
        return 1

    last = row[0] if row and row[0] else None
    if last is None:
        age = None
    else:
        age = (now - dt.datetime.strptime(last[:19], "%Y-%m-%dT%H:%M:%S")
               .replace(tzinfo=dt.timezone.utc)).total_seconds()

    running = subprocess.run(["/usr/bin/pgrep", "-f", "newsfeed run"],
                             capture_output=True).returncode == 0

    # SILENT DEATH: a source whose body CHANGED but which stored nothing, repeatedly. Fetch
    # success says nothing about ingestion -- PIB reported active with zero failures throughout
    # the episode that prompted this check. Keyed on body_changed rather than on items_new alone,
    # because re-seeing the same items and storing none of them is the normal state of any feed
    # that does not short-circuit on an unchanged body.
    barren = []
    try:
        conn = sqlite3.connect(f"file:{DB}?mode=ro", uri=True, timeout=5)
        conn.execute("PRAGMA busy_timeout=5000")
        for key, n in conn.execute(
                "SELECT source_key, consecutive_barren FROM v_ingestion_health "
                "WHERE consecutive_barren >= ? ORDER BY consecutive_barren DESC",
                (BARREN_THRESHOLD,)):
            barren.append((key, n))
        conn.close()
    except Exception:
        pass

    if barren and BARREN_AUTOFLAG:
        detail = ", ".join(f"{k} ({n} polls)" for k, n in barren[:4])
        prev = set(state.get("barren") or [])
        if set(k for k, _ in barren) - prev:
            notify("newsfeed: FEED FETCHING BUT STORING NOTHING",
                   f"New content arrived and produced no articles: {detail}. "
                   "Marked degraded.")
        state["barren"] = [k for k, _ in barren]
        _mark_degraded([k for k, _ in barren])
    else:
        state["barren"] = []

    # Clear a degradation once the condition no longer holds. The first version only ever SET the
    # flag, so a transient run latched a source as degraded permanently -- which is what made the
    # 24-hour window report read NOT CLEAN while all three named feeds were ingesting normally.
    # A fault flag that cannot clear itself reports history, not state.
    _clear_recovered(BARREN_THRESHOLD)

    healthy = age is not None and age <= THRESHOLD_SEC
    if healthy:
        if state.get("alarm"):
            notify("newsfeed: ingestion recovered",
                   f"Fetching again. Last successful poll {int(age // 60)} min ago.")
        save_state({"alarm": False, "checked": now.isoformat()})
        return 0

    last_notified = state.get("notified_at")
    due = True
    if last_notified:
        try:
            due = (now - dt.datetime.fromisoformat(last_notified)).total_seconds() >= RENOTIFY_SEC
        except Exception:
            due = True

    if due:
        mins = "never" if age is None else f"{int(age // 60)} min ago"
        notify("newsfeed: INGESTION STALLED",
               f"No successful fetch since {mins}. "
               f"Daemon process {'is running' if running else 'is NOT running'}.")
        state["notified_at"] = now.isoformat()
    state["alarm"] = True
    state["checked"] = now.isoformat()
    save_state(state)
    print(f"STALLED: last success {last}, age {age}, daemon_running={running}", file=sys.stderr)
    return 1


if __name__ == "__main__":
    sys.exit(main())
