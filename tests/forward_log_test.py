"""The registered forward test (HYPOTHESES.md, 2026-10-08): scripts/forward_log.py.

    d = (India VIX % change, trading day -1 -> day 0) - (median non-event India VIX % change over
        the prior 250 trading days)

Frozen: 250-day lookback, >= 60 qualifying observations, "non-event" excludes the day-0s of all five
series and of every previously logged forward event, baseline uses only data before day 0, day 0 =
first trading day whose 15:30 IST close is at or after the announcement. This suite pins that on
synthetic series whose answers are worked by hand below, then (when the local eventstudy.db is
present) recomputes every stored forward_log row by an independent implementation, read-only, as
it was logged: from the calendar rows and forward entries that existed at that moment.

It does not choose or change the method; a disagreement is reported, not repaired.

FORWARD_LOG_TEST_DB points part_real at another copy of the database (used to show that a
tampered stored value turns it red).
"""
from __future__ import annotations

import contextlib
import datetime as dt
import importlib.util
import io
import os
import pathlib
import sqlite3
import sys
import tempfile
from zoneinfo import ZoneInfo

ROOT = pathlib.Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))

from eventstudy import db as esdb, tradingcal, vix as V       # noqa: E402
from tests import _skip, _summary                              # noqa: E402

_spec = importlib.util.spec_from_file_location("forward_log", ROOT / "scripts" / "forward_log.py")
FL = importlib.util.module_from_spec(_spec)
_spec.loader.exec_module(FL)

PASS: list[str] = []
FAIL: list[str] = []
REAL_DB = pathlib.Path(os.environ.get("FORWARD_LOG_TEST_DB")
                       or ROOT / "eventstudy" / "data" / "eventstudy.db")


def check(label: str, ok: bool) -> None:
    (PASS if ok else FAIL).append(label)
    print(f"  [{'PASS' if ok else 'FAIL'}] {label}")


def close(a, b, tol=1e-9) -> bool:
    return a is not None and b is not None and abs(a - b) <= tol


# ---------------------------------------------------------------- synthetic fixtures

def weekdays(n: int, start=dt.date(2025, 1, 6), skip=()) -> list[dt.date]:
    out, d = [], start
    while len(out) < n:
        if d.weekday() < 5 and d not in skip:
            out.append(d)
        d += dt.timedelta(days=1)
    return out


def make_db(days: list[dt.date], chg: dict[int, float], path: str = ":memory:",
            upto: int | None = None) -> sqlite3.Connection:
    """Eventstudy schema with an India VIX series whose day-k change is chg[k] percent.

    level[0] = 100 and level[k] = level[k-1] * (1 + chg[k]/100), so the registered statistic's
    change (level[k]-level[k-1])/level[k-1]*100 equals chg[k] (to float precision) by construction.
    Prices stop before days[upto] when upto is given (add_vix adds the rest later).
    """
    c = sqlite3.connect(path)
    c.row_factory = sqlite3.Row
    esdb.migrate(c)
    # One placeholder snapshot, so the prices satisfy their foreign key when a test reopens the
    # file through db.connect(), which turns foreign keys on.
    c.execute("INSERT INTO raw_snapshots (id, requested_date, url, http_status, bytes, sha256, "
              "is_trading_day, fetched_at) VALUES (0, '1900-01-01', 'x', 200, 0, 'x', 0, 't')")
    vid = c.execute("SELECT id FROM instruments WHERE canonical='India VIX'").fetchone()
    if not vid:
        c.execute("INSERT INTO instruments (canonical, kind) VALUES ('India VIX', 'volatility')")
    add_vix(c, days, chg, 0, len(days) if upto is None else upto)
    return c


def add_vix(c, days: list[dt.date], chg: dict[int, float], lo: int, hi: int) -> None:
    """Insert the India VIX closes of days[lo:hi], on the same level path as make_db."""
    vid = c.execute("SELECT id FROM instruments WHERE canonical='India VIX'").fetchone()[0]
    lvl = 100.0
    for k in range(hi):
        if k > 0:
            lvl *= 1 + chg[k] / 100.0
        if k >= lo:
            c.execute("INSERT INTO prices (instrument_id, trade_date, close, source_name, raw_snapshot_id) "
                      "VALUES (?, ?, ?, 'x', 0)", (vid, days[k].isoformat(), lvl))


def macro_day0(c, series: str, day0: dt.date) -> None:
    """A studiable default-mode day 0 of one of the five macro series (what vix.event_days reads)."""
    cur = c.execute(
        """INSERT INTO macro_events (series, label, announced_at_utc, announce_date_local, tz_label,
               time_precision, uncertainty_sec, source_url, verified_at, created_at)
           VALUES (?, ?, ?, ?, 'UTC', 'date_only', 0, 'u', 't', 't')""",
        (series, f"{series} {day0}", f"{day0}T00:00:00", day0.isoformat()))
    c.execute("INSERT INTO event_day0 (event_id, mapping_mode, day0, timing_basis, assumed_time_local, "
              "session_position, computed_at, studiable) VALUES (?, 'default', ?, 'inferred_default', "
              "'12:00', 'x', 't', 1)", (cur.lastrowid, day0.isoformat()))


def fwd_event(c, series: str, date: dt.date, time: str | None, tz: str | None = None) -> int:
    tz = tz or ("Asia/Kolkata" if series == "rbi_mpc" else "America/New_York")
    return c.execute("INSERT INTO forward_events (series, announce_date_local, announce_time_local, "
                     "tz_label, source_url, added_at) VALUES (?,?,?,?,'u','t')",
                     (series, date.isoformat(), time, tz)).lastrowid


def prelogged(c, eid: int, series: str, date: dt.date) -> None:
    """An earlier forward_log entry (only its day0 matters to the baseline)."""
    c.execute("INSERT INTO forward_log (forward_event_id, series, announce_date_local, day0, timing_basis, "
              "vix_prev, vix_day0, vix_change_pct, baseline_median_pct, baseline_n, d_pp, logged_at) "
              "VALUES (?,?,?,?, 'published', 1,1,0,0,60,0,'t')",
              (eid, series, date.isoformat(), date.isoformat()))


def baseline_of(c, day0: dt.date):
    days, index, level = V.vix_series(c)
    chg = {d: V.change(days, index, level, d, 0) for d in days}
    return FL.baseline(c, days, index, chg, day0.isoformat())


# ---------------------------------------------------------------- scenario A: the statistic

def scenario_a() -> sqlite3.Connection:
    """300 weekdays, idx 0..299. Event (rbi_mpc, no time -> 12:00 IST, in session) day 0 = idx 290.

    Daily % changes, by index (idx 0 has no change):
      1..39    +10   outside the 250-day window                         (decoys)
      40..164  +1    125 days
      165..289 +3    125 days
      290      -2.5  the event day itself                             (day0 change, by construction)
      291..299 +50   after day 0 (must never be read)
    Window = the 250 trading days before day 0 = idx 40..289.
    Event days inside it get +9 and must be excluded, one for every source of exclusion:
      us_cpi 60, fomc 100, india_cpi 130   (inside the +1 stretch  -> 3 ones removed)
      india_gdp 180, rbi_mpc 200           (inside the +3 stretch  -> 2 threes removed)
      a previously logged forward event 250 (inside +3 stretch      -> 1 three removed)
    Non-event values: ones 125-3 = 122, threes 125-3 = 122, n = 244.
    Median of 244 values = mean of 122nd and 123rd = (1 + 3)/2 = 2.0.
    d = -2.5 - 2.0 = -4.5 pp.
    """
    days = weekdays(300)
    chg = {k: 10.0 for k in range(1, 40)}
    chg.update({k: 1.0 for k in range(40, 165)})
    chg.update({k: 3.0 for k in range(165, 290)})
    chg[290] = -2.5
    chg.update({k: 50.0 for k in range(291, 300)})
    for k in (60, 100, 130, 180, 200, 250):
        chg[k] = 9.0
    c = make_db(days, chg)
    macro_day0(c, "us_cpi", days[60])
    macro_day0(c, "fomc", days[100])
    macro_day0(c, "india_cpi", days[130])
    macro_day0(c, "india_gdp", days[180])
    macro_day0(c, "rbi_mpc", days[200])
    prelogged(c, fwd_event(c, "fomc", days[249], "14:00"), "fomc", days[250])
    return c


def part_statistic() -> None:
    print("\n== the statistic on a hand-computed series ==")
    c = scenario_a()
    days = weekdays(300)
    check("fixture: day 290 is a Monday weekday and the series has 300 trading days",
          days[290].weekday() < 5 and len(days) == 300)
    b = baseline_of(c, days[290])
    check("baseline = (2.0, n=244): the median of 122 ones and 122 threes, six event days excluded",
          b is not None and close(b[0], 2.0, 1e-6) and b[1] == 244)

    fwd_event(c, "rbi_mpc", days[290], None)
    out = FL.log_due(c)
    check("log_due logs exactly the one measurable event", len(out) == 1)
    row = c.execute("SELECT * FROM forward_log WHERE day0=?", (days[290].isoformat(),)).fetchone()
    check("day 0 = the announcement day itself (12:00 IST default, inside the session)",
          row is not None and row["day0"] == days[290].isoformat())
    check("timing basis recorded as inferred_default (no published time)",
          row is not None and row["timing_basis"] == "inferred_default")
    check("VIX change day-1 -> day0 = -2.5%", row is not None and close(row["vix_change_pct"], -2.5, 1e-6))
    check("baseline_median_pct = 2.0, baseline_n = 244 as stored",
          row is not None and close(row["baseline_median_pct"], 2.0, 1e-6) and row["baseline_n"] == 244)
    check("d = -2.5 - 2.0 = -4.5pp", row is not None and close(row["d_pp"], -4.5, 1e-6))
    pl = c.execute("SELECT close FROM prices WHERE trade_date=?", (days[289].isoformat(),)).fetchone()[0]
    check("vix_prev is the close of the previous trading day (idx 289)",
          row is not None and close(row["vix_prev"], pl, 1e-9))

    # Distinguishing power: perturb each registered rule in the code under test and confirm the
    # baseline moves off 2.0 by the hand-derived amount (so the pins above are able to fail).
    print("-- each registered rule, perturbed, changes the answer --")
    day0 = days[290]
    for lookback, why in ((251, "adds one +10 decoy: 245 values, median = 123rd = 3"),
                          (249, "drops a +1: 121 ones, 122 threes, median = 122nd = 3"),
                          (10_000, "all 39 decoys: 283 values, median = 142nd = 3")):
        old, FL.BASELINE_LOOKBACK = FL.BASELINE_LOOKBACK, lookback
        try:
            b2 = baseline_of(c, day0)
        finally:
            FL.BASELINE_LOOKBACK = old
        check(f"lookback {lookback} ({why})", b2 is not None and close(b2[0], 3.0, 1e-6))
    real_event_days = V.event_days
    for series in ("fomc", "rbi_mpc", "us_cpi", "india_cpi", "india_gdp"):
        V.event_days = lambda conn, s, mode="default", _x=series: (
            [] if s == _x else real_event_days(conn, s, mode))
        try:
            b2 = baseline_of(c, day0)
        finally:
            V.event_days = real_event_days
        # one +9 joins the sample: 245 values, median = 123rd = 3 (122 ones come first)
        check(f"not excluding {series} day-0 moves the median to 3.0 (n=245)",
              b2 is not None and close(b2[0], 3.0, 1e-6) and b2[1] == 245)
    c.execute("DROP TRIGGER trg_forward_log_no_delete")
    c.execute("DELETE FROM forward_log WHERE day0 = ?", (days[250].isoformat(),))
    b2 = baseline_of(c, day0)
    check("not excluding a previously logged forward day-0 moves the median to 3.0 (n=245)",
          b2 is not None and close(b2[0], 3.0, 1e-6) and b2[1] == 245)


def part_min_obs() -> None:
    print("\n== minimum 60 observations ==")
    # 66 days, idx 0..65, day 0 = idx 65. Prior window idx 0..64; idx 0 has no change, so 64 values.
    # Excluding k macro day0s leaves 64 - k: k=4 -> 60 (accepted), k=5 -> 59 (rejected).
    days = weekdays(66)
    chg = {k: 1.0 for k in range(1, 66)}
    for k in (10, 11, 12, 13):
        chg[k] = 9.0
    c = make_db(days, chg)
    for k in (10, 11, 12, 13):
        macro_day0(c, "fomc", days[k])
    b = baseline_of(c, days[65])
    check("exactly 60 qualifying observations is accepted (n=60, median 1.0)",
          b is not None and b[1] == 60 and close(b[0], 1.0, 1e-6))
    c2 = make_db(days, {**chg, 14: 9.0})
    for k in (10, 11, 12, 13, 14):
        macro_day0(c2, "fomc", days[k])
    check("59 qualifying observations is refused (None)", baseline_of(c2, days[65]) is None)
    fwd_event(c2, "rbi_mpc", days[65], None)
    check("and log_due writes nothing for it",
          FL.log_due(c2) == [] and c2.execute("SELECT COUNT(*) FROM forward_log").fetchone()[0] == 0)


def part_alignment() -> None:
    print("\n== day-0 alignment through log_due ==")
    # 200 weekdays from Mon 2024-09-02 (>= 60 prior days before the first February event), with
    # 2025-04-18 (Good Friday) treated as a market holiday.
    hol = dt.date(2025, 4, 18)
    days = weekdays(200, start=dt.date(2024, 9, 2), skip={hol})
    c = make_db(days, {k: 1.0 for k in range(1, 200)})
    D = lambda s: dt.date.fromisoformat(s)                         # noqa: E731
    cases = [
        # (label, series, announce date, time, tz, expected day0, expected basis)
        ("RBI, no time, Wednesday trading day -> default 12:00 IST -> same day",
         "rbi_mpc", D("2025-04-09"), None, None, D("2025-04-09"), "inferred_default"),
        ("RBI, no time, on a Saturday -> next trading day (Monday)",
         "rbi_mpc", D("2025-04-05"), None, None, D("2025-04-07"), "inferred_default"),
        ("RBI, no time, on the Good Friday holiday -> Monday",
         "rbi_mpc", hol, None, None, D("2025-04-21"), "inferred_default"),
        ("RBI published 10:00 IST -> same day",
         "rbi_mpc", D("2025-05-07"), "10:00", None, D("2025-05-07"), "published"),
        ("RBI published 15:30 IST exactly -> same day (close is inclusive)",
         "rbi_mpc", D("2025-05-08"), "15:30", None, D("2025-05-08"), "published"),
        ("RBI published 15:31 IST -> next trading day",
         "rbi_mpc", D("2025-05-14"), "15:31", None, D("2025-05-15"), "published"),
        ("FOMC Wed 14:00 ET in February (00:30 IST next morning) -> Thursday's session",
         "fomc", D("2025-02-05"), "14:00", None, D("2025-02-06"), "published"),
        ("FOMC Fri 14:00 ET (00:30 IST Saturday) -> Monday",
         "fomc", D("2025-02-07"), "14:00", None, D("2025-02-10"), "published"),
        ("FOMC Wed 14:00 ET in May (EDT, 23:30 IST same day, after close) -> Thursday",
         "fomc", D("2025-05-07"), "14:00", None, D("2025-05-08"), "published"),
    ]
    for _l, s, d, t, tz, *_ in cases:
        fwd_event(c, s, d, t, tz)
    # And one announced after the last price in the history: it has no day 0 yet.
    fwd_event(c, "rbi_mpc", days[-1] + dt.timedelta(days=30), None)
    FL.log_due(c)
    for label, s, d, t, _tz, want, basis in cases:
        r = c.execute("SELECT day0, timing_basis FROM forward_log WHERE series=? AND announce_date_local=?",
                      (s, d.isoformat())).fetchone()
        check(f"{label} [{r['day0'] if r else None}]",
              r is not None and r["day0"] == want.isoformat() and r["timing_basis"] == basis)
    check("an announcement past the end of the price history is not logged",
          c.execute("SELECT COUNT(*) FROM forward_log").fetchone()[0] == len(cases))
    n0 = len(FL.log_due(c))
    check("a second run logs nothing new (the log is write-once, one row per event)",
          n0 == 0 and c.execute("SELECT COUNT(*) FROM forward_log").fetchone()[0] == len(cases))


def part_day0_refresh() -> None:
    print("\n== the daily run rebuilds event_day0 before it logs ==")
    # 300 weekdays, idx 0..299. An RBI resolution published 11:45 IST on idx 280 is already in the
    # calendar, but the price history ends at idx 270, so the last rebuild gave it no day 0. The
    # run's price update (stubbed: no network) adds idx 271..299; the forward event is idx 290.
    # Daily % changes: 1..39 +10 (outside the window), 40..164 +1, 165..289 +3, except 280 +9 (the
    # resolution); 290 -2.5 (day 0); 291..299 +50. Window = idx 40..289.
    #   resolution excluded: 125 ones + 124 threes, n=249, median = 125th = 1.0, d = -3.5
    #   resolution leaked:   125 ones + 124 threes + one 9, n=250, median = (1+3)/2 = 2.0, d = -4.5
    days = weekdays(300)
    chg = {k: 10.0 for k in range(1, 40)}
    chg.update({k: 1.0 for k in range(40, 165)})
    chg.update({k: 3.0 for k in range(165, 290)})
    chg[280], chg[290] = 9.0, -2.5
    chg.update({k: 50.0 for k in range(291, 300)})
    release = days[280].isoformat()

    def run(rebuild: bool) -> tuple:
        with tempfile.TemporaryDirectory() as tmp:
            path = str(pathlib.Path(tmp) / "es.db")
            c = make_db(days, chg, path, upto=271)
            at = dt.datetime.combine(days[280], dt.time(11, 45), tzinfo=tradingcal.IST)
            c.execute("""INSERT INTO macro_events (series, label, announced_at_utc, announce_date_local,
                             announce_time_local, tz_label, time_precision, source_url, verified_at,
                             created_at)
                         VALUES ('rbi_mpc', 'x', ?, ?, '11:45', 'Asia/Kolkata', 'exact', 'u', 't', 't')""",
                      (at.astimezone(dt.timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ"), release))
            tradingcal.build_day0(c, tradingcal.trading_days(c))
            before = c.execute("SELECT day0 FROM event_day0 WHERE mapping_mode='default'").fetchone()[0]
            fwd_event(c, "rbi_mpc", days[290], None)
            c.commit()
            c.close()

            def fake_update(conn) -> dict:
                add_vix(conn, days, chg, 271, 300)
                conn.commit()
                return {"fetched": 29, "trading": 29, "from": str(days[271]), "to": str(days[299])}

            saved = FL.update_prices, FL.refresh_day0, FL.db.connect, sys.argv
            FL.update_prices = fake_update
            if not rebuild:
                FL.refresh_day0 = lambda conn: {"rows": 0}
            FL.db.connect = lambda *a, **k: saved[2](path)
            sys.argv = ["forward_log.py"]
            try:
                with contextlib.redirect_stdout(io.StringIO()):
                    FL.main()
            finally:
                FL.update_prices, FL.refresh_day0, FL.db.connect, sys.argv = saved
            c = sqlite3.connect(path)
            c.row_factory = sqlite3.Row
            mapped = release in V.event_days(c, "rbi_mpc")
            log = c.execute("SELECT baseline_median_pct, baseline_n, d_pp FROM forward_log").fetchall()
            c.close()
            return before, mapped, log

    before, mapped, log = run(rebuild=True)
    check("fixture: before the run the resolution has no day 0 (its day had not traded)", before is None)
    check(f"with the rebuild, the newly traded {release} is an event day", mapped)
    check("and the entry's baseline excludes it: (1.0, n=249), d = -3.5pp",
          len(log) == 1 and close(log[0][0], 1.0, 1e-6) and log[0][1] == 249 and close(log[0][2], -3.5, 1e-6))
    # Break it: the same run with the rebuild removed.
    _, mapped, log = run(rebuild=False)
    check(f"break-it: without the rebuild, {release} is missing from the event days", not mapped)
    check("break-it: and it leaks into the baseline: (2.0, n=250), d = -4.5pp",
          len(log) == 1 and close(log[0][0], 2.0, 1e-6) and log[0][1] == 250 and close(log[0][2], -4.5, 1e-6))


# ---------------------------------------------------------------- the real, stored entries

REGISTERED = {  # (series, announce_date) -> d_pp as printed in logs/forward-log.out.log
    ("fomc", "2026-10-28"): -6.28,
    ("rbi_mpc", "2026-12-04"): -1.11,
    ("fomc", "2026-12-09"): 1.01,
}
IST = ZoneInfo("Asia/Kolkata")


def independent_day0(ev, days: list[str]) -> str | None:
    """Own day-0 mapping: first trading day whose 15:30 IST close >= the announcement instant."""
    d = dt.date.fromisoformat(ev["announce_date_local"])
    if ev["announce_time_local"]:
        hh, mm = (int(x) for x in ev["announce_time_local"].split(":")[:2])
        when = dt.datetime(d.year, d.month, d.day, hh, mm, tzinfo=ZoneInfo(ev["tz_label"]))
    else:
        assert ev["series"] == "rbi_mpc"
        when = dt.datetime(d.year, d.month, d.day, 12, 0, tzinfo=ZoneInfo(ev["tz_label"]))
    local = when.astimezone(IST)
    for s in days:
        if s < local.date().isoformat():
            continue
        close = dt.datetime.combine(dt.date.fromisoformat(s), dt.time(15, 30), tzinfo=IST)
        if close >= local:
            return s
    return None


def utc(s: str) -> dt.datetime:
    return dt.datetime.fromisoformat(s.replace("Z", "+00:00"))


def part_real() -> None:
    print("\n== stored forward_log rows, recomputed as logged (read-only) ==")
    if not _skip.have(REAL_DB):
        _skip.skip("forward_log stored rows", f"{REAL_DB} not present (local-only data)")
        return
    c = sqlite3.connect(f"file:{REAL_DB}?mode=ro", uri=True, timeout=30)
    c.row_factory = sqlite3.Row
    rows = c.execute("SELECT * FROM forward_log ORDER BY day0").fetchall()
    check(f"forward_log has rows to check ({len(rows)})", len(rows) >= 3)

    days = [r[0] for r in c.execute("SELECT DISTINCT trade_date FROM prices ORDER BY trade_date")]
    pos = {d: i for i, d in enumerate(days)}
    vid = c.execute("SELECT id FROM instruments WHERE canonical='India VIX'").fetchone()[0]
    lvl = {r[0]: r[1] for r in c.execute("SELECT trade_date, close FROM prices WHERE instrument_id=?", (vid,))}
    # Each entry is recomputed from what existed when it was logged: macro_events rows created
    # before its logged_at, and forward day-0s logged before it. "Before" for forward entries is
    # the lower id, not the timestamp: one run logs several entries under a single logged_at, and
    # each later one already excludes the earlier ones. Calendar rows added afterwards are meant to
    # leave a write-once entry behind (NOTES L120: 28 rows on 2027-01-01 moved all three), so the
    # full-calendar figure is printed for the record and never checked.
    macro = [(r[0], utc(r[1])) for r in c.execute(
        """SELECT d.day0, m.created_at FROM event_day0 d JOIN macro_events m ON m.id=d.event_id
           WHERE d.mapping_mode='default' AND d.studiable=1 AND d.day0 IS NOT NULL
             AND m.series IN ('fomc','rbi_mpc','us_cpi','india_cpi','india_gdp')""")]

    def pct(i: int) -> float | None:
        if i < 1 or not lvl.get(days[i - 1]) or not lvl.get(days[i]):
            return None
        return 100.0 * (lvl[days[i]] - lvl[days[i - 1]]) / lvl[days[i - 1]]

    def base(i: int, excluded: set[str]) -> tuple[int, float | None]:
        vals = [pct(j) for j in range(max(0, i - 250), i) if days[j] not in excluded]
        vals = sorted(v for v in vals if v is not None)
        n = len(vals)
        return n, (vals[n // 2] if n % 2 else (vals[n // 2 - 1] + vals[n // 2]) / 2) if n else None

    for r in rows:
        at = utc(r["logged_at"])
        event_days = {d for d, created in macro if created < at}
        event_days |= {x["day0"] for x in rows if x["id"] < r["id"]}
        tag = f"{r['series']} {r['announce_date_local']}"
        ev = c.execute("SELECT * FROM forward_events WHERE id=?", (r["forward_event_id"],)).fetchone()
        d0 = independent_day0(ev, days)
        check(f"{tag}: stored day0 {r['day0']} = independent mapping {d0}", d0 == r["day0"])
        i = pos[r["day0"]]
        check(f"{tag}: vix_prev/vix_day0 are the day -1 and day 0 closes",
              close(r["vix_prev"], lvl[days[i - 1]]) and close(r["vix_day0"], lvl[days[i]]))
        ch = pct(i)
        check(f"{tag}: change {r['vix_change_pct']:+.4f}% recomputed {ch:+.4f}%",
              close(ch, r["vix_change_pct"], 1e-9))
        n, med = base(i, event_days)
        check(f"{tag}: baseline n stored {r['baseline_n']} recomputed as logged {n}", n == r["baseline_n"])
        check(f"{tag}: baseline median stored {r['baseline_median_pct']:+.4f} recomputed as logged "
              f"{med if med is None else round(med, 4):+}", close(med, r["baseline_median_pct"], 1e-9))
        check(f"{tag}: d = change - median, stored {r['d_pp']:+.4f}pp recomputed as logged "
              f"{ch - med:+.4f}pp", close(ch - med, r["d_pp"], 1e-9))
        fn, fmed = base(i, {d for d, _ in macro} | {x["day0"] for x in rows})
        print(f"    (for the record, not checked) {tag} with today's full calendar: baseline n={fn} "
              f"median {fmed:+.4f}, d {ch - fmed:+.4f}pp")
        want = REGISTERED.get((r["series"], r["announce_date_local"]))
        if want is not None:
            check(f"{tag}: d rounds to the reported {want:+.2f}pp", round(r["d_pp"], 2) == want)
    for key in REGISTERED:
        check(f"registered entry {key} is present",
              any((r["series"], r["announce_date_local"]) == key for r in rows))
    c.close()


def main() -> int:
    part_statistic()
    part_min_obs()
    part_alignment()
    part_day0_refresh()
    part_real()
    print(f"\n{len(PASS)} passed, {len(FAIL)} failed")
    if FAIL:
        print("failed: " + ", ".join(FAIL))
    return _skip.exit_code(FAIL)


if __name__ == "__main__":
    sys.exit(_summary.run(main, PASS, FAIL))
