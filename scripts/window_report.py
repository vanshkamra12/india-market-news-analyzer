#!/usr/bin/env python3
"""Report on the last 24 hours of ingestion, and say whether the window was CLEAN.

Written to a file and announced by notification so the measurement survives this Claude session
ending. A session-scoped scheduled job cannot be relied on for a 24-hour horizon: those jobs live
in memory and die with the session. The decision to act on a clean window still needs a human or
an agent; this only guarantees the evidence exists when one arrives.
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
OUT_DIR = os.path.join(ROOT, "reports", "windows")


def notify(title: str, message: str) -> None:
    script = (f'display notification {json.dumps(message)} '
              f'with title {json.dumps(title)}')
    subprocess.run(["/usr/bin/osascript", "-e", script], check=False,
                   stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)


def main() -> int:
    now = dt.datetime.now(dt.timezone.utc)
    since = (now - dt.timedelta(hours=24)).strftime("%Y-%m-%dT%H:%M:%S.000Z")
    conn = sqlite3.connect(f"file:{DB}?mode=ro", uri=True, timeout=15)
    conn.execute("PRAGMA busy_timeout=15000")
    q = lambda s, *a: conn.execute(s, a).fetchone()

    polls = q("SELECT COUNT(*) FROM fetch_log WHERE started_at >= ?", since)[0]
    errors = q("SELECT COUNT(*) FROM fetch_log WHERE started_at >= ? "
               "AND error_class IS NOT NULL", since)[0]
    arts = q("SELECT COUNT(*) FROM articles WHERE fetched_at >= ?", since)[0]
    total = q("SELECT COUNT(*) FROM articles")[0]
    outages = conn.execute(
        "SELECT started_at, ended_at, duration_sec, cause FROM ingestion_outages "
        "WHERE started_at >= ? OR ended_at IS NULL ORDER BY started_at", (since,)).fetchall()
    degraded = conn.execute(
        "SELECT key, degraded_reason FROM sources WHERE status='degraded'").fetchall()
    barren = q("SELECT COALESCE(MAX(consecutive_barren),0) FROM v_ingestion_health")[0]
    integrity = q("PRAGMA quick_check")[0]
    gap_sources = conn.execute(
        "SELECT s.key FROM sources s WHERE s.enabled=1 AND NOT EXISTS "
        "(SELECT 1 FROM fetch_log f WHERE f.source_id=s.id AND f.started_at >= ?)",
        (since,)).fetchall()
    conn.close()

    running = subprocess.run(["/usr/bin/pgrep", "-f", "python -m newsfeed run"],
                             capture_output=True).returncode == 0

    # "Clean" deliberately tolerates transient fetch errors. A DNS blip or a single timeout is
    # normal and the circuit breaker is designed to absorb them -- requiring zero would stall the
    # queue indefinitely on noise. What must be zero is anything indicating lost COVERAGE: an
    # outage, a degraded source, a barren run, a source that never polled, or a dead daemon.
    ERROR_RATE_LIMIT = 0.02
    error_rate = (errors / polls) if polls else 1.0
    reasons = []
    if not running:              reasons.append("daemon not running")
    if polls == 0:               reasons.append("no polls at all")
    if outages:                  reasons.append(f"{len(outages)} outage(s) in window or open")
    if degraded:                 reasons.append(f"{len(degraded)} degraded source(s)")
    if barren >= 5:              reasons.append(f"barren run of {barren}")
    if gap_sources:              reasons.append(f"{len(gap_sources)} source(s) never polled")
    if integrity != "ok":        reasons.append(f"integrity={integrity}")
    if error_rate > ERROR_RATE_LIMIT:
        reasons.append(f"error rate {error_rate:.1%} above {ERROR_RATE_LIMIT:.0%}")
    clean = not reasons

    lines = [f"# ingestion window report — {now.strftime('%Y-%m-%dT%H:%M:%SZ')}", "",
             f"**Window:** {since} → now (24h)", "",
             f"**VERDICT: {'CLEAN' if clean else 'NOT CLEAN'}**", "",
             ("Clean means: daemon up, every enabled source polled, no outage, no degraded "
              f"source, no barren run, integrity ok, and fetch-error rate at or below "
              f"{ERROR_RATE_LIMIT:.0%} (transient errors are expected and absorbed by the "
              "circuit breaker)."), ""] + \
            ([] if clean else ["**Not clean because:** " + "; ".join(reasons), ""]) + \
            [
             "| metric | value |", "|---|---|",
             f"| daemon running | {running} |",
             f"| polls | {polls} |",
             f"| fetch errors | {errors} ({error_rate:.2%} of polls) |",
             f"| articles ingested | {arts} |",
             f"| corpus total | {total} |",
             f"| outages in window / open | {len(outages)} |",
             f"| degraded sources | {len(degraded)} |",
             f"| max consecutive_barren | {barren} |",
             f"| enabled sources with no poll | {len(gap_sources)} |",
             f"| integrity | {integrity} |", ""]
    if outages:
        lines += ["## outages", ""]
        for o in outages:
            d = f"{o[2]/3600:.2f}h" if o[2] else "OPEN"
            lines.append(f"- {o[0]} → {o[1] or 'open'} ({d}) — {o[3]}")
        lines.append("")
    if degraded:
        lines += ["## degraded sources", ""] + [f"- {d[0]}: {d[1]}" for d in degraded] + [""]
    if gap_sources:
        lines += ["## sources that did not poll at all", ""] + \
                 [f"- {g[0]}" for g in gap_sources] + [""]

    os.makedirs(OUT_DIR, exist_ok=True)
    path = os.path.join(OUT_DIR, f"window-{now.strftime('%Y-%m-%d')}.md")
    with open(path, "w") as fh:
        fh.write("\n".join(lines))

    notify("newsfeed: 24h window " + ("CLEAN" if clean else "NOT CLEAN"),
           f"{polls} polls, {errors} errors, {arts} articles. Report: {os.path.basename(path)}")
    print("\n".join(lines))
    return 0 if clean else 1


if __name__ == "__main__":
    sys.exit(main())
