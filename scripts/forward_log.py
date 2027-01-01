#!/usr/bin/env python3
"""The forward test. Updates prices, rebuilds event_day0, then logs the registered statistic for any
event now measurable.

The method is FROZEN by HYPOTHESES.md (2026-10-08). This script computes it; it does not choose it.
Nothing here may be changed to improve the result, and `forward_log` has write-once triggers so an
entry cannot be revised after the fact.

Usage, on the Mac only:
    scripts/forward_log.py                      # update prices, rebuild event_day0, log, show status
    scripts/forward_log.py --status             # show status without fetching
    scripts/forward_log.py --add rbi_mpc 2026-12-05 --url <rbi url> [--time 10:00] [--quote "..."]
"""
from __future__ import annotations

import argparse
import datetime as dt
import os
import sys

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

import numpy as np

from eventstudy import db, prices, returns as R, tradingcal, vix as V

BASELINE_LOOKBACK = 250          # trading days, registered
MIN_BASELINE_N = 60              # registered
PENDING_WARN = 4


def update_prices(conn) -> dict:
    last = conn.execute("SELECT MAX(requested_date) FROM raw_snapshots").fetchone()[0]
    start = (dt.date.fromisoformat(last) + dt.timedelta(days=1)) if last else dt.date(2015, 1, 1)
    end = dt.date.today() - dt.timedelta(days=1)
    if start > end:
        return {"fetched": 0, "from": None, "to": None}
    s = prices.download_range(conn, start, end, progress_every=50)
    prices.rebuild_prices(conn)
    R.build_returns(conn)
    return {"fetched": s["requested"], "trading": s["trading"], "from": str(start), "to": str(end)}


def refresh_day0(conn) -> dict:
    """Rebuild event_day0 from the trading days now in prices, before anything is logged.

    event_day0 maps an event only once its day 0 has traded, so a calendar row loaded ahead of time
    stays unmapped until the next rebuild. Left as a manual step (NOTES L120), a forgotten rebuild
    would leave that event's day 0 inside the next entry's "non-event" baseline.
    """
    return tradingcal.build_day0(conn, tradingcal.trading_days(conn))


def baseline(conn, days, index, chg, day0: str) -> tuple[float, int] | None:
    """Median non-event VIX change over the prior BASELINE_LOOKBACK trading days.

    Uses nothing from day 0 or later, so it is computable in real time -- the same property the
    in-sample estimate was built with.
    """
    event_days = set()
    for s in ("fomc", "rbi_mpc", "us_cpi", "india_cpi", "india_gdp"):
        event_days |= set(V.event_days(conn, s))
    event_days |= {r[0] for r in conn.execute("SELECT day0 FROM forward_log")}
    i = index[day0]
    prev = [days[j] for j in range(max(0, i - BASELINE_LOOKBACK), i)]
    vals = [chg[x] for x in prev if x not in event_days and chg.get(x) is not None]
    if len(vals) < MIN_BASELINE_N:
        return None
    return float(np.median(vals)), len(vals)


def log_due(conn) -> list[dict]:
    days, index, level = V.vix_series(conn)
    chg = {d: V.change(days, index, level, d, 0) for d in days}
    # vix_series/returns.trading_index hand back ISO STRINGS; tradingcal.map_to_day0 works in
    # datetime.date. Mixing them raised TypeError on the first run, which is exactly why this was
    # exercised on a throwaway copy of the database before the write-once log could record anything.
    day_dates = [dt.date.fromisoformat(d) for d in days]
    now = dt.datetime.now(dt.timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")
    written = []
    done = {r[0] for r in conn.execute("SELECT forward_event_id FROM forward_log")}
    for e in conn.execute("SELECT * FROM forward_events ORDER BY announce_date_local"):
        if e["id"] in done:
            continue
        d_local = dt.date.fromisoformat(e["announce_date_local"])
        if e["announce_time_local"]:
            hh, mm = (int(x) for x in e["announce_time_local"].split(":")[:2])
            from zoneinfo import ZoneInfo
            when = dt.datetime(d_local.year, d_local.month, d_local.day, hh, mm,
                               tzinfo=ZoneInfo(e["tz_label"])).astimezone(dt.timezone.utc)
            basis = "published"
        else:
            assumed = tradingcal.SERIES_DEFAULT_TIME.get(e["series"])
            from zoneinfo import ZoneInfo
            when = dt.datetime.combine(d_local, assumed,
                                       tzinfo=ZoneInfo(e["tz_label"])).astimezone(dt.timezone.utc)
            basis = "inferred_default"
        day0 = tradingcal.map_to_day0(when, day_dates)
        if day0 is None:
            continue                       # day 0 has not traded yet
        d0 = day0.isoformat()
        i = index.get(d0)
        if i is None or i - 1 < 0 or chg.get(d0) is None:
            continue
        b = baseline(conn, days, index, chg, d0)
        if b is None:
            continue
        med, bn = b
        conn.execute(
            """INSERT INTO forward_log (forward_event_id, series, announce_date_local, day0,
                   timing_basis, vix_prev, vix_day0, vix_change_pct, baseline_median_pct,
                   baseline_n, d_pp, logged_at)
               VALUES (?,?,?,?,?,?,?,?,?,?,?,?)""",
            (e["id"], e["series"], e["announce_date_local"], d0, basis,
             level[days[i - 1]], level[d0], chg[d0], med, bn, chg[d0] - med, now))
        written.append({"series": e["series"], "announce": e["announce_date_local"], "day0": d0,
                        "chg": chg[d0], "baseline": med, "d": chg[d0] - med, "basis": basis})
    conn.commit()
    return written


def status(conn) -> None:
    from scipy import stats
    rows = conn.execute("SELECT * FROM forward_log ORDER BY day0").fetchall()
    print(f"\n  forward log: {len(rows)} event(s) recorded")
    if rows:
        print(f"    {'series':9s} {'announced':11s} {'day0':11s} {'VIX chg':>9s} {'baseline':>9s} {'d (pp)':>9s}  basis")
        for r in rows:
            print(f"    {r['series']:9s} {r['announce_date_local']:11s} {r['day0']:11s} "
                  f"{r['vix_change_pct']:+9.2f} {r['baseline_median_pct']:+9.2f} {r['d_pp']:+9.2f}  {r['timing_basis']}")
        d = np.asarray([r["d_pp"] for r in rows])
        print(f"\n    pooled n={d.size}  median d={np.median(d):+.2f}pp  mean d={d.mean():+.2f}pp  "
              f"fraction d<0 = {(d < 0).mean():.1%}")
        print(f"    registered expectation: median d ~ -1.81pp, mean ~ -1.51pp, fraction d<0 ~ 63%")
        if d.size >= 6:
            _, p = stats.wilcoxon(d, alternative="less")
            print(f"    one-sided Wilcoxon signed-rank p = {p:.4f}   "
                  f"(interim alpha 0.001 at n=25; final alpha 0.05 at n=50)")
            if d.size >= 50:
                print(f"    VERDICT at n>=50: {'CONFIRMED' if p < 0.05 else 'FAILED TO REPLICATE'}")
            elif d.size >= 25:
                print(f"    interim at n>=25: {'CONFIRMED EARLY' if p < 0.001 else 'continue'}")
    pend = conn.execute("""SELECT series, announce_date_local, tentative FROM forward_events
                           WHERE id NOT IN (SELECT forward_event_id FROM forward_log)
                           ORDER BY announce_date_local""").fetchall()
    print(f"\n  pending registered events: {len(pend)}")
    for p_ in pend[:12]:
        print(f"    {p_['series']:9s} {p_['announce_date_local']}" + ("  (tentative)" if p_["tentative"] else ""))
    by = {}
    for p_ in pend:
        by[p_["series"]] = by.get(p_["series"], 0) + 1
    for s in ("rbi_mpc", "fomc"):
        if by.get(s, 0) < PENDING_WARN:
            print(f"    !! only {by.get(s,0)} pending {s} date(s). Add the next ones with --add; "
                  f"each RBI resolution names its successor.")


def main() -> int:
    ap = argparse.ArgumentParser(description=__doc__)
    ap.add_argument("--status", action="store_true", help="report without fetching prices")
    ap.add_argument("--add", nargs=2, metavar=("SERIES", "DATE"))
    ap.add_argument("--url"); ap.add_argument("--time"); ap.add_argument("--quote")
    ap.add_argument("--tentative", action="store_true")
    a = ap.parse_args()
    conn = db.connect()
    if a.add:
        series, date = a.add
        if not a.url:
            print("  --add requires --url: an unsourced event date is not registerable"); return 2
        conn.execute("""INSERT OR IGNORE INTO forward_events (series, announce_date_local,
                            announce_time_local, tz_label, tentative, source_url, source_quote, added_at)
                        VALUES (?,?,?,?,?,?,?,?)""",
                     (series, date, a.time,
                      "Asia/Kolkata" if series == "rbi_mpc" else "America/New_York",
                      1 if a.tentative else 0, a.url, a.quote,
                      dt.datetime.now(dt.timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")))
        conn.commit()
        print(f"  registered {series} {date}")
    if not a.status:
        u = update_prices(conn)
        print(f"  prices: fetched {u['fetched']} date(s)" + (f" {u['from']}..{u['to']}" if u["from"] else " (up to date)"))
        print(f"  event_day0: rebuilt, {refresh_day0(conn)['rows']} rows")
        for w in log_due(conn):
            print(f"  LOGGED {w['series']} announced {w['announce']} -> day0 {w['day0']}: "
                  f"VIX {w['chg']:+.2f}%, baseline {w['baseline']:+.2f}%, d={w['d']:+.2f}pp ({w['basis']})")
    status(conn)
    conn.close()
    return 0


if __name__ == "__main__":
    sys.exit(main())
