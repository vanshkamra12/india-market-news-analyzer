"""The NSE trading calendar, derived from the price data, and the event -> day-0 mapping.

The calendar is not a holiday list. A date is a trading day because a dated index file for it
parsed; nothing here trusts a published holiday table. That also means Saturday budget sessions
(2015-02-28, 2020-02-01) are present without being special-cased.

## The mapping rule

One statement covers every case:

    day 0 is the first trading day whose 15:30 IST close falls strictly after the announcement.

Which gives, without extra branches:

  - RBI at 11:45 or 14:30 IST on a trading day -> that day (the close is still ahead).
  - India CPI/GDP at 16:00 or 17:30 IST -> the next trading day (that close has passed).
  - FOMC at 14:00 EDT = 23:30 IST -> the next trading day.
  - FOMC at 14:00 EST = 00:30 IST the following morning -> that morning's trading day, because its
    close is still ahead. This third case is not in the original spec but it is unavoidable: US
    afternoon announcements land before the Indian open for roughly half of every year, and
    treating them as "after the close" of a day that had not yet opened would push them a day late.
  - Anything on a weekend or holiday -> the next trading day.

## Missing times: a series-level default, flagged as inferred, and always run both ways

43 of 62 RBI resolutions and 173 of 189 India CPI/GDP releases have no published announcement time.
The defaults below come from where the PUBLISHED times of the same series actually fall:

  - rbi_mpc    -- every published time (11:45, 14:30) is INSIDE the 09:15-15:30 session
                  -> default: same trading day.
  - india_cpi  -- every published time (16:00, 17:30) is AFTER the close
  - india_gdp     -> default: next trading day.

Each default is expressed as an ASSUMED CLOCK TIME fed through the one mapping rule, rather than as
a separate branch, so there is exactly one piece of mapping logic to get right. The assumed time is
recorded as `inferred_default` and is never stored as a published time.

Nothing rests on the defaults being right. `build_day0()` writes both a 'default' and an 'opposite'
mapping, and step 4 runs every result against both. A conclusion that survives both is
timing-insensitive; one that does not is labelled timing-sensitive.

Separately, `extremes_agree` records whether an undated event's day 0 is the same when the
announcement is placed just after midnight or just before the next -- for those events the missing
time cannot matter at all, whatever default is chosen.
"""
from __future__ import annotations

import datetime as dt
import sqlite3
from bisect import bisect_left, bisect_right
from zoneinfo import ZoneInfo

# A day 0 this many days after the announcement cannot be a weekend or holiday: it means the
# mapping crossed a hole in the price archive. Four days covers a Friday announcement before a
# Monday holiday (Fri -> Tue is 4). Anything beyond is a gap.
MAX_PLAUSIBLE_LAG_DAYS = 4

IST = ZoneInfo("Asia/Kolkata")
SESSION_OPEN = dt.time(9, 15)
SESSION_CLOSE = dt.time(15, 30)

# Inferred announcement times for events whose source published none. Chosen to reproduce the
# series' own published behaviour, and deliberately well away from the 15:30 boundary so the
# inference is not resting on a few minutes either side.
SERIES_DEFAULT_TIME: dict[str, dt.time] = {
    "rbi_mpc":   dt.time(12, 0),    # inside the session  -> same trading day
    "india_cpi": dt.time(17, 0),    # after the close     -> next trading day
    "india_gdp": dt.time(17, 0),
}
SERIES_OPPOSITE_TIME: dict[str, dt.time] = {
    "rbi_mpc":   dt.time(17, 0),    # the opposite assumption, for the sensitivity run
    "india_cpi": dt.time(12, 0),
    "india_gdp": dt.time(12, 0),
}


def trading_days(conn: sqlite3.Connection) -> list[dt.date]:
    """Every date with parsed index prices, ascending. The calendar, from evidence."""
    return [dt.date.fromisoformat(r[0]) for r in conn.execute(
        "SELECT DISTINCT trade_date FROM prices ORDER BY trade_date")]


def close_instant(day: dt.date) -> dt.datetime:
    return dt.datetime.combine(day, SESSION_CLOSE, tzinfo=IST)


def map_to_day0(announced_utc: dt.datetime, days: list[dt.date]) -> dt.date | None:
    """First trading day whose close is at or after the announcement.

    Inclusive at 15:30 to match the stated rule that 09:15-15:30 counts as that trading day. No
    event in the sample is announced at exactly 15:30:00, so the boundary is a definition rather
    than a result: RBI publishes at 11:45 or 14:30, India CPI/GDP at 16:00 or 17:30, US CPI at
    18:00/19:00 IST and FOMC at 23:30/00:30 IST.
    """
    local = announced_utc.astimezone(IST)
    # Candidates start at the announcement's own local date; its close may still be ahead.
    i = bisect_left(days, local.date())
    while i < len(days):
        if close_instant(days[i]) >= local:
            return days[i]
        i += 1
    return None                      # after the end of the price history


def _parse_utc(s: str) -> dt.datetime:
    return dt.datetime.strptime(s[:19], "%Y-%m-%dT%H:%M:%S").replace(tzinfo=dt.timezone.utc)


def session_position(announced_utc: dt.datetime, days: list[dt.date]) -> str:
    """Where the announcement sits relative to the Indian session, for reporting."""
    local = announced_utc.astimezone(IST)
    on_trading_day = local.date() in set(days)
    if not on_trading_day:
        return "non_trading_day"
    if local.time() < SESSION_OPEN:
        return "before_open"
    if local.time() <= SESSION_CLOSE:
        return "in_session"
    return "after_close"


def _lag_and_studiable(announce_date: dt.date,
                       day0: dt.date | None) -> tuple[int | None, bool, str | None]:
    """(lag_days, studiable, exclusion_reason)."""
    if day0 is None:
        return None, False, "no trading day after the announcement in the price history"
    lag = (day0 - announce_date).days
    if lag > MAX_PLAUSIBLE_LAG_DAYS:
        return lag, False, (f"day 0 is {lag} days after the announcement: the mapping crossed a gap "
                            f"in the price archive, not a weekend")
    return lag, True, None


def build_day0(conn: sqlite3.Connection, days: list[dt.date]) -> dict:
    """Write both mappings for every event into event_day0. Derived: deletes first, recomputes.

    Deleting first rather than upserting is deliberate. Three reprocess paths in the news pipeline
    used INSERT OR REPLACE and therefore could never REMOVE a row that should no longer exist; it
    took three separate fixes to find all of them. A derived table is rebuilt.
    """
    now = dt.datetime.now(dt.timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")
    day_set = set(days)
    conn.execute("DELETE FROM event_day0")

    counts: dict[str, dict] = {}
    rows_written = 0
    for e in conn.execute("""SELECT id, series, announce_date_local, announce_time_local, tz_label,
                                    announced_at_utc, time_precision
                             FROM macro_events ORDER BY announced_at_utc"""):
        series = e["series"]
        c = counts.setdefault(series, {"n": 0, "published": 0, "inferred": 0,
                                       "mapped": 0, "unmappable": 0,
                                       "extremes_agree": 0, "extremes_differ": 0,
                                       "mode_differs": 0})
        c["n"] += 1
        tz = ZoneInfo(e["tz_label"])
        local_date = dt.date.fromisoformat(e["announce_date_local"])

        if e["time_precision"] == "exact":
            utc = _parse_utc(e["announced_at_utc"])
            d0 = map_to_day0(utc, days)
            pos = session_position(utc, days)
            c["published"] += 1
            lag, ok, why = _lag_and_studiable(local_date, d0)
            for mode in ("default", "opposite"):
                conn.execute(
                    """INSERT INTO event_day0 (event_id, mapping_mode, day0, timing_basis,
                           assumed_time_local, session_position, extremes_agree, computed_at,
                           lag_days, studiable, exclusion_reason)
                       VALUES (?,?,?,'published',NULL,?,NULL,?,?,?,?)""",
                    (e["id"], mode, d0.isoformat() if d0 else None, pos, now, lag,
                     1 if ok else 0, why))
                rows_written += 1
            if not ok:
                c["excluded"] = c.get("excluded", 0) + 1
            if d0:
                c["mapped"] += 1
            else:
                c["unmappable"] += 1
            continue

        # --- no published time
        c["inferred"] += 1
        earliest = dt.datetime.combine(local_date, dt.time(0, 0, 1), tzinfo=tz)
        latest = dt.datetime.combine(local_date, dt.time(23, 59, 59), tzinfo=tz)
        lo = map_to_day0(earliest.astimezone(dt.timezone.utc), days)
        hi = map_to_day0(latest.astimezone(dt.timezone.utc), days)
        agree = (lo == hi)
        c["extremes_agree" if agree else "extremes_differ"] += 1

        per_mode = {}
        for mode, table in (("default", SERIES_DEFAULT_TIME), ("opposite", SERIES_OPPOSITE_TIME)):
            assumed = table.get(series)
            if assumed is None:
                # No default defined for this series: refuse to invent one.
                per_mode[mode] = (None, None, "no_default_defined")
                continue
            when = dt.datetime.combine(local_date, assumed, tzinfo=tz).astimezone(dt.timezone.utc)
            per_mode[mode] = (map_to_day0(when, days), assumed.strftime("%H:%M"),
                              session_position(when, days))
        for mode, (d0, assumed, pos) in per_mode.items():
            lag, ok, why = _lag_and_studiable(local_date, d0)
            conn.execute(
                """INSERT INTO event_day0 (event_id, mapping_mode, day0, timing_basis,
                       assumed_time_local, session_position, extremes_agree, computed_at,
                       lag_days, studiable, exclusion_reason)
                   VALUES (?,?,?,'inferred_default',?,?,?,?,?,?,?)""",
                (e["id"], mode, d0.isoformat() if d0 else None, assumed, pos,
                 1 if agree else 0, now, lag, 1 if ok else 0, why))
            rows_written += 1
            if mode == "default" and not ok:
                c["excluded"] = c.get("excluded", 0) + 1
        if per_mode["default"][0] != per_mode["opposite"][0]:
            c["mode_differs"] += 1
        if per_mode["default"][0]:
            c["mapped"] += 1
        else:
            c["unmappable"] += 1

    conn.commit()
    return {"rows": rows_written, "by_series": counts}


def census(conn: sqlite3.Connection) -> str:
    """A readable account of how every event was mapped, and where it is timing-sensitive."""
    out = []
    out.append(f"{'series':12s} {'n':>4s} {'pub':>5s} {'inf':>5s} {'mapped':>7s} "
               f"{'unmap':>6s} {'mode-shift':>11s} {'extremes-ok':>12s}")
    tot = dict(n=0, p=0, i=0, m=0, u=0, ms=0, ea=0)
    for r in conn.execute("""
            SELECT m.series,
                   COUNT(*) n,
                   SUM(d.timing_basis='published') pub,
                   SUM(d.timing_basis='inferred_default') inf,
                   SUM(d.day0 IS NOT NULL) mapped,
                   SUM(d.day0 IS NULL) unmapped,
                   SUM(COALESCE(d.extremes_agree,1)) ext_ok
            FROM event_day0 d JOIN macro_events m ON m.id = d.event_id
            WHERE d.mapping_mode='default' GROUP BY m.series ORDER BY m.series"""):
        shift = conn.execute("""
            SELECT COUNT(*) FROM event_day0 a JOIN event_day0 b
              ON a.event_id=b.event_id AND a.mapping_mode='default' AND b.mapping_mode='opposite'
            JOIN macro_events m ON m.id=a.event_id
            WHERE m.series=? AND IFNULL(a.day0,'') <> IFNULL(b.day0,'')""", (r["series"],)).fetchone()[0]
        out.append(f"{r['series']:12s} {r['n']:4d} {r['pub']:5d} {r['inf']:5d} {r['mapped']:7d} "
                   f"{r['unmapped']:6d} {shift:11d} {r['ext_ok']:12d}")
        tot['n'] += r['n']; tot['p'] += r['pub']; tot['i'] += r['inf']
        tot['m'] += r['mapped']; tot['u'] += r['unmapped']; tot['ms'] += shift; tot['ea'] += r['ext_ok']
    out.append(f"{'TOTAL':12s} {tot['n']:4d} {tot['p']:5d} {tot['i']:5d} {tot['m']:7d} "
               f"{tot['u']:6d} {tot['ms']:11d} {tot['ea']:12d}")
    out.append("")
    out.append("pub/inf    = announcement time published by the source / inferred series default")
    out.append("mode-shift = events whose day 0 MOVES under the opposite assumption -- these are the")
    out.append("             only events any timing-sensitivity can come from")
    out.append("extremes-ok= events whose day 0 is identical whether announced just after midnight")
    out.append("             or just before the next, so the missing time cannot matter at all")
    return "\n".join(out)
