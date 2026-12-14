"""Load official macro-event calendars into macro_events.

Every row must name the page it came from. Nothing here infers a date or a time: a release whose
announcement time was never published is stored as `date_only` with an error bar, and step 3
reports it as an ambiguous day-0 mapping rather than quietly assuming a convention.

The local -> UTC conversion uses real zoneinfo, never a fixed offset. A fixed offset is wrong for
about half of every US year, and a one-hour error around 08:30 ET or 14:00 ET is enough to move an
event across the Indian date boundary -- which would silently mis-assign day 0 for every FOMC and
US CPI event in the sample.
"""
from __future__ import annotations

import datetime as dt
import json
import sqlite3
from pathlib import Path
from zoneinfo import ZoneInfo

# How each collector's NDJSON maps onto macro_events. Keeping this explicit, per series, means a
# collector that renames a field fails loudly here instead of loading NULLs.
SERIES_SPEC: dict[str, dict] = {
    "fomc": {
        "date_key": "decision_date",
        "label": "FOMC statement",
        "has_decision": True,
    },
    "rbi_mpc": {
        "date_key": "resolution_date",
        "label": "RBI Monetary Policy Committee resolution",
        "has_decision": True,
    },
    "us_cpi": {
        "date_key": "release_date",
        "label": "US CPI release",
        "has_decision": False,
    },
    "india_cpi": {
        "date_key": "release_date",
        "label": "India CPI release",
        "has_decision": False,
    },
    "india_gdp": {
        "date_key": "release_date",
        "label": "India GDP release",
        "has_decision": False,
    },
}

# A release whose time was never published could have landed anywhere in its local business day.
# One full day of uncertainty is the honest width; step 3 refuses to map these without flagging.
DATE_ONLY_UNCERTAINTY_SEC = 86400


def _to_utc(date_local: str, time_local: str | None, tz_label: str) -> tuple[str, str, int | None]:
    """(announced_at_utc, time_precision, uncertainty_sec)."""
    tz = ZoneInfo(tz_label)
    if time_local:
        hh, mm = (int(x) for x in time_local.split(":")[:2])
        local = dt.datetime.strptime(date_local, "%Y-%m-%d").replace(
            hour=hh, minute=mm, tzinfo=tz)
        return (local.astimezone(dt.timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ"),
                "exact", None)
    # Anchored at local noon purely so the row has a usable instant. The error bar and the
    # date_only flag are what carry the truth; nothing may treat this instant as known.
    local = dt.datetime.strptime(date_local, "%Y-%m-%d").replace(hour=12, tzinfo=tz)
    return (local.astimezone(dt.timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ"),
            "date_only", DATE_ONLY_UNCERTAINTY_SEC)


def _midpoint(range_text: str | None) -> float | None:
    if not range_text:
        return None
    txt = str(range_text).replace("–", "-").replace("—", "-").strip()
    try:
        if "-" in txt:
            lo, hi = (float(x) for x in txt.split("-", 1))
            return round((lo + hi) / 2, 4)
        return float(txt)
    except ValueError:
        return None


def load_ndjson(conn: sqlite3.Connection, path: str | Path, series: str | None = None) -> dict:
    """Load one collector file. Returns counts and the reasons for any rejection.

    A row that violates a CHECK is REJECTED and reported, never coerced into something storable.
    The schema's paired-value and decision/bps-sign constraints exist precisely so a bad row
    cannot be made to look fine by the loader.
    """
    path = Path(path)
    spec_series = series
    offered = inserted = rejected = 0
    rejects: list[str] = []
    now = dt.datetime.now(dt.timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")

    with path.open() as fh:
        for lineno, line in enumerate(fh, 1):
            line = line.strip()
            if not line:
                continue
            offered += 1
            try:
                rec = json.loads(line)
            except ValueError as exc:
                rejected += 1
                rejects.append(f"line {lineno}: unparseable JSON ({exc})")
                continue

            s = spec_series or rec.get("series")
            if s not in SERIES_SPEC:
                rejected += 1
                rejects.append(f"line {lineno}: unknown series {s!r}")
                continue
            spec = SERIES_SPEC[s]
            date_local = rec.get(spec["date_key"]) or rec.get("release_date")
            if not date_local:
                rejected += 1
                rejects.append(f"line {lineno}: no {spec['date_key']}")
                continue
            if not rec.get("source_url"):
                rejected += 1
                rejects.append(f"line {lineno}: no source_url -- unsourced rows are not storable")
                continue

            tz_label = rec.get("tz_label") or "UTC"
            try:
                utc, precision, unc = _to_utc(date_local, rec.get("announce_time_local"), tz_label)
            except Exception as exc:
                rejected += 1
                rejects.append(f"line {lineno}: time conversion failed ({exc})")
                continue

            decision = rec.get("decision") if spec["has_decision"] else None
            bps = rec.get("bps") if spec["has_decision"] else None
            rate_text = rec.get("target_range_after") or (
                str(rec["repo_rate_after"]) if rec.get("repo_rate_after") is not None else None)
            rate_after = _midpoint(rate_text)

            try:
                conn.execute(
                    """INSERT INTO macro_events
                       (series, label, reference_period, announced_at_utc, announce_date_local,
                        announce_time_local, tz_label, time_precision, uncertainty_sec,
                        off_cycle, rescheduled, decision, bps, rate_after, rate_after_text,
                        stance, release_kind, source_url, source_quote, quote_verbatim,
                        verified_at, created_at)
                       VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)""",
                    (s, rec.get("label") or spec["label"], rec.get("reference_period"),
                     utc, date_local, rec.get("announce_time_local"), tz_label,
                     precision, unc,
                     1 if rec.get("off_cycle") else 0, 1 if rec.get("rescheduled") else 0,
                     decision, bps, rate_after, rate_text,
                     rec.get("stance"), rec.get("release_kind"),
                     rec["source_url"], rec.get("source_quote"),
                     1 if rec.get("quote_verbatim") else 0,
                     now, now))
                inserted += 1
            except sqlite3.IntegrityError as exc:
                rejected += 1
                rejects.append(f"line {lineno} ({s} {date_local}): {exc}")

    detail = "; ".join(rejects[:40]) or None
    conn.execute("""INSERT INTO macro_event_loads
                    (loaded_at, source_file, series, rows_offered, rows_inserted, rows_rejected,
                     reject_detail) VALUES (?,?,?,?,?,?,?)""",
                 (now, str(path), spec_series or "mixed", offered, inserted, rejected, detail))
    conn.commit()
    return {"file": path.name, "offered": offered, "inserted": inserted,
            "rejected": rejected, "rejects": rejects}
