"""Detect ingestion outages from fetch_log.

The threshold is 15 minutes of GLOBAL silence -- no source polled at all. Tier 0 polls every 60
seconds, so fifteen minutes with nothing from any feed cannot be ordinary cadence; it means the
daemon or the host stopped. The first version used two hours, which was far too loose and hid
85 hours of blind time across 219 separate gaps, every one of them dismissed at the time as
"normal tier-2 poll spacing".

This is deliberately GLOBAL silence only. Per-source staleness is a different question with a
different answer: one feed falling quiet means something about that feed, and the threshold has to
be a multiple of that feed's own cadence, not an absolute. CNBC's market feed publishes every ~10
minutes while BusinessLine's portfolio feed publishes every ~10,000, so no single number works.
That baseline is L11 and is not built yet -- it is NOT approximated here, because a wrong
per-source threshold would either cry wolf on RBI or stay silent on a dead Economic Times.
"""
from __future__ import annotations

import datetime as dt
import sqlite3

from .db import utcnow

TS = "%Y-%m-%dT%H:%M:%S"


def _parse(value: str) -> dt.datetime:
    return dt.datetime.strptime(value[:19], TS)


def find_global_silences(conn: sqlite3.Connection,
                         threshold_sec: float) -> list[tuple[str, str, float]]:
    """Gaps of at least `threshold_sec` between consecutive polls of ANY source.

    Derived from poll rows rather than from articles: the absence of a poll is direct evidence
    that nothing was looking, whereas an absence of articles could equally be a quiet market.

    Computed in SQL with LAG() rather than in Python. The Python pass parsed two timestamps per row
    and took 1-3.7 min on the VM at 1.28M rows, holding the event loop and the write lock: the first
    part of every hourly backup stall (L113/L114). In SQL it runs in C, releases the GIL, and returns
    only the gaps. Identical output to the Python pass, checked on the full corpus at 60/300/900 s.
    Deltas are whole seconds over the first 19 characters, exactly as before.
    """
    return [(a, b, float(round(d))) for a, b, d in conn.execute(_SILENCES_SQL, (threshold_sec,))]


_SILENCES_SQL = """
SELECT a, b, (julianday(substr(b, 1, 19)) - julianday(substr(a, 1, 19))) * 86400.0
FROM (SELECT LAG(started_at) OVER (ORDER BY started_at) AS a, started_at AS b FROM fetch_log)
WHERE a IS NOT NULL
  AND ROUND((julianday(substr(b, 1, 19)) - julianday(substr(a, 1, 19))) * 86400.0) >= ?
"""


def find_global_silences_py(conn: sqlite3.Connection,
                            threshold_sec: float) -> list[tuple[str, str, float]]:
    """The original Python pass, kept only as the reference the SQL version is tested against."""
    rows = [r[0] for r in conn.execute(
        "SELECT started_at FROM fetch_log ORDER BY started_at")]
    out = []
    for a, b in zip(rows, rows[1:]):
        delta = (_parse(b) - _parse(a)).total_seconds()
        if delta >= threshold_sec:
            out.append((a, b, delta))
    return out


def backfill(conn: sqlite3.Connection, threshold_sec: float,
             causes: dict | None = None, found: list | None = None) -> dict:
    """Record every global silence at `threshold_sec`. Idempotent on (started_at, scope).

    `found` lets the caller run the scan elsewhere (the daemon scans in a thread on its own
    read-only connection) and hold the write lock only for these few inserts."""
    now = utcnow()
    if found is None:
        found = find_global_silences(conn, threshold_sec)
    before = conn.execute("SELECT COUNT(*) FROM ingestion_outages").fetchone()[0]
    for start, end, dur in found:
        cause = "unclassified global silence (no source polled)"
        if causes:
            for (lo, hi), text in causes.items():
                if lo <= start[:10] <= hi:
                    cause = text
                    break
        conn.execute(
            "INSERT OR IGNORE INTO ingestion_outages"
            "(started_at,ended_at,duration_sec,cause,scope,detected_from,created_at) "
            "VALUES (?,?,?,?,'global','fetch_log',?)",
            (start, end, dur, cause, now))
    after = conn.execute("SELECT COUNT(*) FROM ingestion_outages").fetchone()[0]
    return {"threshold_sec": threshold_sec, "silences_found": len(found),
            "rows_before": before, "rows_after": after, "rows_added": after - before,
            "blind_sec": sum(d for _, _, d in found)}
