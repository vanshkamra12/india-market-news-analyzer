"""Step 4: how indices move around scheduled macro events.

Two analyses, because a market-wide event breaks the standard stock-level event study: every index
reacts on the same day, so there is no cross-section of independent observations to average over.

**(a) Index reaction.** Each index's own event-window return against its own normal volatility,
z-scored from a pre-event estimation window (-250..-30 trading days).

**(b) Sector relative reaction.** Sector return minus Nifty 50 return, z-scored against the
DIFFERENCE series' own volatility. Z-scoring each leg separately and subtracting would overstate
everything: sector and benchmark returns are strongly correlated, so the difference is far less
volatile than either, and dividing by the wrong denominator is how a market-wide move gets reported
as a sector effect.

**Aggregation is per event first, then across events.** All indices move together on an event day, so
pooling index-days would treat one event as a dozen observations and overstate significance several
times over. Each event yields one number per instrument per window; the test is then a time series
across events.

**No look-ahead.** The estimation window ends at -30, before the earliest event window begins at -5,
so no estimate sees the event or its run-up. Nothing in the pipeline reads a date later than the
window being measured.
"""
from __future__ import annotations

import math
import sqlite3

from . import returns as R

WINDOWS: dict[str, tuple[int, int]] = {
    "pre[-5,-1]": (-5, -1),
    "day0[0,0]": (0, 0),
    "around[-1,+1]": (-1, 1),
    "post[0,+5]": (0, 5),
}
BENCHMARK = "Nifty 50"


def _diff_estimation(conn: sqlite3.Connection, sector_id: int, bench_id: int,
                     day0: str, days: list[str], index: dict[str, int],
                     lo: int = -250, hi: int = -30) -> tuple[int, float, float] | None:
    """(n, mean, sd) of daily (sector - benchmark) returns in the estimation window."""
    i = index[day0]
    a, b = max(1, i + lo), i + hi
    if b <= a:
        return None
    span = days[a:b + 1]
    q = ",".join("?" * len(span))
    rows = conn.execute(
        f"""SELECT s.trade_date, s.ret_pct - m.ret_pct AS d
            FROM returns s JOIN returns m ON m.trade_date = s.trade_date
            WHERE s.instrument_id=? AND m.instrument_id=?
              AND s.crosses_gap=0 AND m.crosses_gap=0
              AND s.trade_date IN ({q})""", (sector_id, bench_id, *span)).fetchall()
    vals = [r["d"] for r in rows]
    if len(vals) < R.MIN_ESTIMATION_OBS:
        return None
    mean = sum(vals) / len(vals)
    var = sum((x - mean) ** 2 for x in vals) / (len(vals) - 1)
    return len(vals), mean, math.sqrt(var)


def compute_event(conn: sqlite3.Connection, event_id: int, mode: str, day0: str,
                  instruments: list[sqlite3.Row], bench_id: int,
                  days: list[str], index: dict[str, int]) -> list[tuple]:
    """Rows for event_results, one per instrument per window."""
    out = []
    for label, (lo, hi) in WINDOWS.items():
        k = hi - lo + 1
        bench_win = R.window(conn, bench_id, day0, lo, hi, days=days, index=index)
        for inst in instruments:
            w = R.window(conn, inst["id"], day0, lo, hi, days=days, index=index)
            if not w["usable"]:
                out.append((event_id, mode, inst["id"], label, lo, hi, day0,
                            None, None, None, None, None, None, None, None, 0, w["reason"]))
                continue
            est = R.estimation(conn, inst["id"], day0, days=days, index=index)
            if not est["usable"]:
                out.append((event_id, mode, inst["id"], label, lo, hi, day0,
                            w["cum_pct"], None, None, None, est["n"], None, None, None,
                            0, est["reason"]))
                continue
            expected = est["mean"] * k
            sd_cum = est["sd"] * math.sqrt(k)
            z = (w["cum_pct"] - expected) / sd_cum if sd_cum > 0 else None

            rel_cum = rel_sd = rel_z = None
            if inst["id"] != bench_id and inst["kind"] == "sector" and bench_win["usable"]:
                d = _diff_estimation(conn, inst["id"], bench_id, day0, days, index)
                if d:
                    _, dmean, dsd = d
                    rel_cum = w["cum_pct"] - bench_win["cum_pct"]
                    rel_sd = dsd * math.sqrt(k)
                    rel_z = (rel_cum - dmean * k) / rel_sd if rel_sd > 0 else None
            out.append((event_id, mode, inst["id"], label, lo, hi, day0,
                        w["cum_pct"], expected, sd_cum, z, est["n"],
                        rel_cum, rel_sd, rel_z, 1, None))
    return out


def run(conn: sqlite3.Connection, mode: str = "default", *, progress: bool = True) -> dict:
    """Compute and store results for every studiable event under one timing mapping."""
    days, index = R.trading_index(conn)
    instruments = conn.execute("SELECT id, canonical, kind FROM instruments WHERE in_v1=1 "
                               "ORDER BY canonical").fetchall()
    bench_id = next(i["id"] for i in instruments if i["canonical"] == BENCHMARK)
    events = conn.execute("""SELECT d.event_id, d.day0 FROM event_day0 d
                             WHERE d.mapping_mode=? AND d.studiable=1 AND d.day0 IS NOT NULL
                             ORDER BY d.day0""", (mode,)).fetchall()
    conn.execute("DELETE FROM event_results WHERE mapping_mode=?", (mode,))
    n = 0
    for j, e in enumerate(events, 1):
        rows = compute_event(conn, e["event_id"], mode, e["day0"], instruments, bench_id, days, index)
        conn.executemany(
            """INSERT INTO event_results (event_id, mapping_mode, instrument_id, window_label,
                   lo, hi, day0, cum_pct, expected_pct, sd_cum, z, est_n,
                   rel_cum_pct, rel_sd_cum, rel_z, usable, reason)
               VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)""", rows)
        n += len(rows)
        if progress and j % 100 == 0:
            conn.commit()
            print(f"    {j}/{len(events)} events", flush=True)
    conn.commit()
    return {"mode": mode, "events": len(events), "result_rows": n}


# --------------------------------------------------------------------------- aggregation

def _tests(vals: list[float]) -> dict:
    """n, mean, median, hit rate, and both a parametric and a non-parametric test.

    Both are reported because they fail differently. The t-test assumes approximate normality of the
    mean, which event-window returns violate in the tails; the signed-rank test does not, but has
    less power. A result that only one of them likes is a result to distrust.
    """
    import numpy as np
    from scipy import stats
    a = np.asarray([v for v in vals if v is not None], dtype=float)
    n = int(a.size)
    if n < 3:
        return {"n": n}
    t, p_t = stats.ttest_1samp(a, 0.0)
    try:
        _, p_w = stats.wilcoxon(a, zero_method="wilcox", alternative="two-sided")
    except ValueError:
        p_w = float("nan")
    pos = int((a > 0).sum())
    return {"n": n, "mean": float(a.mean()), "median": float(np.median(a)),
            "sd": float(a.std(ddof=1)), "hit": pos / n,
            "t": float(t), "p_t": float(p_t), "p_w": float(p_w)}


def aggregate(conn: sqlite3.Connection, mode: str, window: str, *,
              field: str = "z", series: str | None = None,
              decision: str | None = None) -> list[dict]:
    """One row per instrument: the cross-event distribution of the per-event statistic."""
    out = []
    where = ["r.mapping_mode=?", "r.window_label=?", "r.usable=1", f"r.{field} IS NOT NULL"]
    args: list = [mode, window]
    if series:
        where.append("m.series=?"); args.append(series)
    if decision:
        where.append("m.decision=?"); args.append(decision)
    # in_v1 only: v2 instruments (migration 012) must not enter the v1 family.
    for inst in conn.execute("SELECT id, canonical, kind FROM instruments WHERE in_v1=1 ORDER BY canonical"):
        rows = conn.execute(
            f"""SELECT r.{field} v FROM event_results r JOIN macro_events m ON m.id=r.event_id
                WHERE {' AND '.join(where)} AND r.instrument_id=?""",
            (*args, inst["id"])).fetchall()
        st = _tests([r["v"] for r in rows])
        st.update({"instrument": inst["canonical"], "kind": inst["kind"]})
        out.append(st)
    return out


def fmt(rows: list[dict], *, title: str, kinds: tuple[str, ...] = ("broad", "sector", "volatility"),
        alpha: float = 0.05) -> str:
    lines = [f"  {title}",
             f"    {'instrument':26s} {'n':>4s} {'mean':>7s} {'median':>7s} {'hit':>6s} "
             f"{'t':>7s} {'p(t)':>9s} {'p(rank)':>9s}"]
    for r in rows:
        if r.get("kind") not in kinds or r.get("n", 0) < 3:
            continue
        star = " *" if (r["p_t"] < alpha and r["p_w"] < alpha) else ("  ~" if min(r["p_t"], r["p_w"]) < alpha else "")
        lines.append(f"    {r['instrument']:26s} {r['n']:4d} {r['mean']:+7.3f} {r['median']:+7.3f} "
                     f"{r['hit']:6.1%} {r['t']:+7.2f} {r['p_t']:9.4f} {r['p_w']:9.4f}{star}")
    return "\n".join(lines)
