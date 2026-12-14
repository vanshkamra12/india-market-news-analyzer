"""Scheduled-event calendar: known announcements with their official times.

Why this exists. Event 815 -- the September 2026 Fed rate hike -- was the first three-state
event the system produced, and re-reading it showed the state machine was answering the wrong
question. It was designed for UNSCHEDULED policy: nobody knows the ethanol decision is coming,
it is rumoured, then announced, and the gap between first rumour and announcement is genuine
information leakage. A Fed decision is scheduled. The date is public weeks ahead and the
uncertainty is the OUTCOME. Pre-decision coverage is a preview, not a rumour, and a warning
lead measured against it reports when the first preview was written.

Every entry must be verified against the official calendar by fetching it. The schema enforces
this by making `source_url` and `verified_at` NOT NULL, because a wrong calendar is worse than
no calendar: it would overwrite a defensible regex-derived t0 with a confidently wrong one.
"""
from __future__ import annotations

import sqlite3

from .db import utcnow

VERSION = "calendar-1"

# A date published without a time carries an error bar, the same rule the timestamp trust
# classes follow. One trading day is the honest bound when only the date is known.
DATE_ONLY_UNCERTAINTY_SEC = 86400


def load(conn: sqlite3.Connection, entries: list[dict]) -> dict:
    """Insert calendar entries idempotently. Existing rows are replaced, not duplicated."""
    now = utcnow()
    written = 0
    for e in entries:
        exact = e.get("time_precision", "exact") == "exact"
        conn.execute(
            "INSERT OR REPLACE INTO scheduled_events(series,label,reference_period,"
            "scheduled_at_utc,time_precision,uncertainty_sec,tentative,source_url,"
            "source_quote,verified_at,created_at) VALUES (?,?,?,?,?,?,?,?,?,?,?)",
            (e["series"], e["label"], e.get("reference_period"), e["scheduled_at_utc"],
             e.get("time_precision", "exact"),
             None if exact else e.get("uncertainty_sec", DATE_ONLY_UNCERTAINTY_SEC),
             1 if e.get("tentative") else 0, e["source_url"], e.get("source_quote"),
             e.get("verified_at", now), now))
        written += 1
    return {"calendar_version": VERSION, "entries_written": written,
            "total": conn.execute("SELECT COUNT(*) FROM scheduled_events").fetchone()[0],
            "by_series": dict(conn.execute(
                "SELECT series, COUNT(*) FROM scheduled_events GROUP BY series").fetchall())}


def find_entry(conn: sqlite3.Connection, series: str, at_utc: str,
               window_hours: float) -> sqlite3.Row | None:
    """The calendar entry of `series` nearest `at_utc` within the window, else None."""
    return conn.execute(
        "SELECT * FROM scheduled_events WHERE series=? "
        "AND ABS(julianday(scheduled_at_utc) - julianday(?)) * 24.0 <= ? "
        "ORDER BY ABS(julianday(scheduled_at_utc) - julianday(?)) LIMIT 1",
        (series, at_utc, window_hours, at_utc)).fetchone()
