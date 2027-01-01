"""F&O export: scheduled_events statuses and one row per event (eventstudy/fo_export.py).

    ./.venv/bin/python -m tests.fo_export_schedule_test

Synthetic calendar, no corpus, so it runs wherever pyarrow is installed. pyarrow is a Mac-only extra
(requirements-mac.txt), so CI skips it. fo_export_test covers the full build over a restored corpus.

  - status comes from the export's own watermark, never the wall clock: a macro_events row at or
    before it is released; after it, scheduled, or tentative where forward_events says so;
  - a date in both macro_events and forward_events is exported once, as the macro_events row, with
    the forward row's tentative flag (before the fix: 11 duplicates and 25 future "released" rows
    on the real calendar, NOTES L121);
  - a real duplicate event_id is refused, and so is a missing watermark.

The watermark is 2026-12-31 12:00Z on purpose: it is in the past by the wall clock, so code that
read the clock would call the rows just after it released.
"""
from __future__ import annotations

import datetime as dt
import pathlib
import sqlite3
import sys
from zoneinfo import ZoneInfo

ROOT = pathlib.Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))

from tests import _skip, _summary                              # noqa: E402

try:
    import pyarrow  # noqa: F401,E402
except ImportError:
    if __name__ == "__main__":
        _skip.skip("scheduled_events statuses", "pyarrow not installed (Mac-only extra, requirements-mac.txt)")
        sys.exit(_skip.exit_code([]))
    raise

from eventstudy import calendar as cal, db as esdb, fo_export as X   # noqa: E402

PASS: list[str] = []
FAIL: list[str] = []
UTC = dt.timezone.utc
WM = dt.datetime(2026, 12, 31, 12, 0, tzinfo=UTC)
URL = {"fomc": "https://www.federalreserve.gov/x", "rbi_mpc": "https://rbi.org.in/x",
       "us_cpi": "https://www.bls.gov/x", "india_cpi": "https://mospi.gov.in/x",
       "india_gdp": "https://mospi.gov.in/y"}
ET, IST = "America/New_York", "Asia/Kolkata"


def check(label: str, ok: bool) -> None:
    (PASS if ok else FAIL).append(label)
    print(f"  [{'PASS' if ok else 'FAIL'}] {label}")


def macro(c, series, date, time, tz, quote, decision=None, bps=None, label=None) -> dt.datetime:
    at = dt.datetime.fromisoformat(f"{date}T{time or '12:00'}").replace(tzinfo=ZoneInfo(tz)).astimezone(UTC)
    c.execute("""INSERT INTO macro_events (series, label, announced_at_utc, announce_date_local,
                     announce_time_local, tz_label, time_precision, uncertainty_sec, decision, bps,
                     source_url, source_quote, verified_at, created_at)
                 VALUES (?,?,?,?,?,?,?,?,?,?,?,?,'t','t')""",
              (series, label or cal.SERIES_SPEC[series]["label"], at.strftime("%Y-%m-%dT%H:%M:%SZ"),
               date, time, tz, "exact" if time else "date_only", None if time else 86400,
               decision, bps, URL[series], quote))
    return at


def fwd(c, series, date, time, tz, tentative: bool, quote: str) -> None:
    c.execute("""INSERT INTO forward_events (series, announce_date_local, announce_time_local, tz_label,
                     tentative, source_url, source_quote, added_at) VALUES (?,?,?,?,?,?,?,'t')""",
              (series, date, time, tz, 1 if tentative else 0, URL[series], quote))


def fixture() -> sqlite3.Connection:
    c = sqlite3.connect(":memory:")
    c.row_factory = sqlite3.Row
    esdb.migrate(c)
    # A  released meeting, also on the forward list (not tentative)
    macro(c, "fomc", "2026-12-09", "14:00", ET, "macro row", "hike", 25)
    fwd(c, "fomc", "2026-12-09", "14:00", ET, False, "forward row")
    # B  future meeting, on the forward list as tentative
    macro(c, "fomc", "2027-01-27", "14:00", ET, "macro row")
    fwd(c, "fomc", "2027-01-27", "14:00", ET, True, "forward row")
    # C  future date-only meeting, on the forward list (not tentative)
    macro(c, "rbi_mpc", "2027-02-05", None, IST, "macro row")
    fwd(c, "rbi_mpc", "2027-02-05", None, IST, False, "forward row")
    # D  08:30 ET on 12-31 = 13:30Z: after the watermark, but past by the wall clock
    macro(c, "us_cpi", "2026-12-31", "08:30", ET, "macro row")
    # E  17:30 IST on 12-31 = 12:00Z: exactly at the watermark
    macro(c, "india_cpi", "2026-12-31", "17:30", IST, "macro row")
    # F  17:31 IST = 12:01Z: one minute after it
    macro(c, "india_gdp", "2026-12-31", "17:31", IST, "macro row")
    # G  on the forward list only
    fwd(c, "fomc", "2027-03-17", "14:00", ET, True, "forward row")
    return c


def main() -> int:
    c = fixture()
    t = X.scheduled_events(c, WM)
    rows = t.to_pylist()
    ids = [r["event_id"] for r in rows]

    def one(eid):
        got = [r for r in rows if r["event_id"] == eid]
        return got[0] if len(got) == 1 else None

    print("\n== one row per event_id ==")
    check(f"7 events, 7 rows, no event_id twice (got {len(rows)} rows, {len(set(ids))} ids)",
          len(rows) == 7 and len(set(ids)) == 7)
    for eid in ("fomc:2026-12-09", "fomc:2027-01-27", "rbi_mpc:2027-02-05"):
        r = one(eid)
        check(f"{eid}: the macro_events row stays, the forward_events row is dropped",
              r is not None and r["source_quote"] == "macro row")

    print("\n== status from the watermark ==")
    after = ("fomc:2027-01-27", "rbi_mpc:2027-02-05", "us_cpi:2026-12-31", "india_gdp:2026-12-31",
             "fomc:2027-03-17")
    bad = [r["event_id"] for r in rows if r["event_id"] in after and r["status"] == "released"]
    check(f"no event after the watermark says released (got: {', '.join(bad) or 'none'})", not bad)
    a = one("fomc:2026-12-09")
    check("fomc 2026-12-09 (before it): released, not tentative, t0 basis official_stated_time, hike +25",
          a is not None and a["status"] == "released" and a["tentative"] is False
          and a["t0_basis"] == "official_stated_time" and a["decision"] == "hike" and a["bps"] == 25)
    b = one("fomc:2027-01-27")
    check("fomc 2027-01-27: tentative (flag taken from the dropped forward row), t0 basis official_schedule",
          b is not None and b["status"] == "tentative" and b["tentative"] is True
          and b["t0_basis"] == "official_schedule" and b["label"] == "FOMC statement")
    r = one("rbi_mpc:2027-02-05")
    check("rbi_mpc 2027-02-05: scheduled, not tentative, date only",
          r is not None and r["status"] == "scheduled" and r["tentative"] is False
          and r["t0_precision"] == "date_only")
    d = one("us_cpi:2026-12-31")
    check("us_cpi 2026-12-31 13:30Z: scheduled, although the wall clock says it is past",
          d is not None and d["status"] == "scheduled" and dt.datetime.now(UTC) > d["public_t0_utc"])
    e, f = one("india_cpi:2026-12-31"), one("india_gdp:2026-12-31")
    check("exactly at the watermark: released", e is not None and e["status"] == "released")
    check("one minute after it: scheduled", f is not None and f["status"] == "scheduled")
    g = one("fomc:2027-03-17")
    check("a date only on the forward list is kept: tentative, 'scheduled meeting'",
          g is not None and g["status"] == "tentative" and g["label"] == "scheduled meeting")

    print("\n== a function of the inputs ==")
    check("the same inputs give the same table", X.scheduled_events(c, WM).equals(t))
    later = {r["event_id"]: r for r in X.scheduled_events(c, dt.datetime(2027, 2, 1, tzinfo=UTC)).to_pylist()}
    check("a later watermark (02-01): fomc 01-27 becomes released, not tentative, official_stated_time",
          later["fomc:2027-01-27"]["status"] == "released" and later["fomc:2027-01-27"]["tentative"] is False
          and later["fomc:2027-01-27"]["t0_basis"] == "official_stated_time")
    check("and rbi 02-05 is still scheduled", later["rbi_mpc:2027-02-05"]["status"] == "scheduled")

    print("\n== refusals ==")
    try:
        X.scheduled_events(c, None)
        check("no watermark is refused", False)
    except ValueError:
        check("no watermark is refused", True)
    macro(c, "fomc", "2027-01-27", "15:00", ET, "second row", label="FOMC statement (second)")
    try:
        X.scheduled_events(c, WM)
        check("two macro_events rows for one event_id are refused", False)
    except ValueError as exc:
        check("two macro_events rows for one event_id are refused", "not unique" in str(exc))

    print(f"\n{len(PASS)} passed, {len(FAIL)} failed")
    if FAIL:
        print("failed: " + ", ".join(FAIL))
    return _skip.exit_code(FAIL)


if __name__ == "__main__":
    sys.exit(_summary.run(main, PASS, FAIL))
