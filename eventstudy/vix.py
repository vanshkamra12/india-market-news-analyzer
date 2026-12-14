"""India VIX change around events -- the two primary hypotheses.

Statistic: percentage change in the India VIX close from trading day -1 to day 0 (or to +1).
Comparison set: the same statistic on non-event trading days, ERA-MATCHED when an era split is in
play, because VIX behaviour is not stationary across 2015-2026 and an unmatched baseline would
attribute a regime change to an event.
"""
from __future__ import annotations

import sqlite3

import numpy as np
from scipy import stats

from . import returns as R


def vix_series(conn: sqlite3.Connection) -> tuple[list[str], dict[str, int], dict[str, float]]:
    days, index = R.trading_index(conn)
    vid = conn.execute("SELECT id FROM instruments WHERE canonical='India VIX'").fetchone()[0]
    level = {r[0]: r[1] for r in conn.execute(
        "SELECT trade_date, close FROM prices WHERE instrument_id=?", (vid,))}
    return days, index, level


def change(days, index, level, day0: str, offset: int = 0) -> float | None:
    i = index.get(day0)
    if i is None or i - 1 < 0 or i + offset >= len(days):
        return None
    a, b = level.get(days[i - 1]), level.get(days[i + offset])
    if not a or not b:
        return None
    return 100.0 * (b - a) / a


def event_days(conn: sqlite3.Connection, series: str, mode: str = "default") -> list[str]:
    return [r[0] for r in conn.execute(
        """SELECT d.day0 FROM event_day0 d JOIN macro_events m ON m.id = d.event_id
           WHERE d.mapping_mode=? AND d.studiable=1 AND d.day0 IS NOT NULL AND m.series=?""",
        (mode, series))]


def test(conn: sqlite3.Connection, series: str, *, offset: int = 0, mode: str = "default",
         lo: str | None = None, hi: str | None = None,
         exclude_event_days_of: tuple[str, ...] = ()) -> dict:
    """Event vs non-event VIX change, optionally restricted to an era [lo, hi].

    The non-event set excludes the day-0s of every series named in `exclude_event_days_of`, so a
    "non-event" baseline is not quietly full of other events' day-0s.
    """
    days, index, level = vix_series(conn)
    ev = set(event_days(conn, series, mode))
    excluded = set(ev)
    for s in exclude_event_days_of:
        excluded |= set(event_days(conn, s, mode))

    def in_era(d: str) -> bool:
        return (lo is None or d >= lo) and (hi is None or d <= hi)

    e = [change(days, index, level, d, offset) for d in sorted(ev) if in_era(d)]
    e = [x for x in e if x is not None]
    n_ = [change(days, index, level, d, offset) for d in days
          if d not in excluded and in_era(d)]
    n_ = [x for x in n_ if x is not None]
    if len(e) < 5 or len(n_) < 20:
        return {"series": series, "n_event": len(e), "n_non": len(n_), "testable": False}
    t, p_t = stats.ttest_ind(e, n_, equal_var=False)
    u, p_u = stats.mannwhitneyu(e, n_, alternative="two-sided")
    ev_a, nn_a = np.asarray(e), np.asarray(n_)
    # Effect size on a scale that survives a non-stationary baseline: difference of medians, and
    # Cliff's delta, which is distribution-free and is what Mann-Whitney is actually testing.
    cliff = 2.0 * u / (len(e) * len(n_)) - 1.0
    return {"series": series, "era": (lo or "start", hi or "end"),
            "n_event": len(e), "n_non": len(n_), "testable": True,
            "mean_event": float(ev_a.mean()), "median_event": float(np.median(ev_a)),
            "mean_non": float(nn_a.mean()), "median_non": float(np.median(nn_a)),
            "diff_median": float(np.median(ev_a) - np.median(nn_a)),
            "cliffs_delta": float(cliff), "t": float(t), "p_t": float(p_t), "p_u": float(p_u),
            "both_sig": bool(p_t < 0.05 and p_u < 0.05)}


def benjamini_hochberg(pvals: list[float], alpha: float = 0.05) -> list[bool]:
    """Which hypotheses survive BH control of the false discovery rate at `alpha`."""
    m = len(pvals)
    order = sorted(range(m), key=lambda i: pvals[i])
    keep = [False] * m
    kmax = -1
    for rank, i in enumerate(order, start=1):
        if pvals[i] <= alpha * rank / m:
            kmax = rank
    for rank, i in enumerate(order, start=1):
        if rank <= kmax:
            keep[i] = True
    return keep
