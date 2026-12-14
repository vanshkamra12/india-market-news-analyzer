"""Step 5: prove the method before reporting anything from it.

Three checks, each of which must be shown to FAIL when the pipeline is deliberately broken --
otherwise passing them says nothing.

**Placebo.** Run the identical test on random non-event trading days, many times. At alpha=0.05 the
false-positive rate must come out near 5%. Materially above and the test is miscalibrated; materially
below and it is throwing away power, which matters because every null we report depends on the test
being able to find something.

**Power / minimum detectable effect.** Inject a known artificial VIX change on the real event dates and
measure how often the test finds it, sweeping the injected size. The smallest effect detected at 80%
power is the floor below which a null result means "we cannot see it", not "it is not there".

**Breakage.** A biased placebo sampler must inflate the false-positive rate; injecting on the wrong
dates must collapse detection to the placebo rate; and a look-ahead estimation window must visibly
change the exploratory z-scores.
"""
from __future__ import annotations

import sqlite3

import numpy as np
from scipy import stats

from . import vix as V
from . import returns as R


def _changes(days, index, level, offset=0):
    return {d: V.change(days, index, level, d, offset) for d in days}


def placebo(conn: sqlite3.Connection, *, n_event: int, draws: int = 2000,
            offset: int = 0, seed: int = 20261008,
            biased_near_events: bool = False, series_for_bias: str = "rbi_mpc") -> dict:
    """False-positive rate of the VIX test on random NON-event days.

    `biased_near_events=True` is the deliberate breakage: it draws pseudo-event days ADJACENT to real
    event days, which share their market conditions, so the rate must rise above 5%.
    """
    days, index, level = V.vix_series(conn)
    chg = _changes(days, index, level, offset)
    all_event = set()
    for s in ("fomc", "rbi_mpc", "us_cpi", "india_cpi", "india_gdp"):
        all_event |= set(V.event_days(conn, s))
    pool = [d for d in days if d not in all_event and chg.get(d) is not None]

    if biased_near_events:
        real = sorted(set(V.event_days(conn, series_for_bias)))
        near = []
        for d in real:
            i = index.get(d)
            if i is None:
                continue
            for k in (-1, 1):
                j = i + k
                if 0 <= j < len(days) and days[j] not in all_event and chg.get(days[j]) is not None:
                    near.append(days[j])
        pool_draw = sorted(set(near))
    else:
        pool_draw = pool

    rng = np.random.default_rng(seed)
    base_all = np.asarray([chg[d] for d in pool], dtype=float)
    hits_both = hits_t = hits_u = 0
    pool_arr = np.asarray(pool_draw)
    usable = 0
    for _ in range(draws):
        if len(pool_arr) < n_event:
            continue
        pick = rng.choice(pool_arr, size=n_event, replace=False)
        ev = np.asarray([chg[d] for d in pick], dtype=float)
        picked = set(pick.tolist())
        base = np.asarray([chg[d] for d in pool if d not in picked], dtype=float)
        _, p_t = stats.ttest_ind(ev, base, equal_var=False)
        _, p_u = stats.mannwhitneyu(ev, base, alternative="two-sided")
        usable += 1
        hits_t += p_t < 0.05
        hits_u += p_u < 0.05
        hits_both += (p_t < 0.05 and p_u < 0.05)
    return {"draws": usable, "n_event": n_event, "pool": len(pool_draw),
            "fpr_t": hits_t / usable, "fpr_u": hits_u / usable, "fpr_both": hits_both / usable,
            "biased": biased_near_events, "baseline_median": float(np.median(base_all))}


def power(conn: sqlite3.Connection, series: str | None, *, effects_pp: list[float],
          n_event: int | None = None, draws: int = 500, offset: int = 0,
          seed: int = 20261008, mode: str = "null_pool",
          inject_into_baseline: bool = False) -> list[dict]:
    """Detection rate as a function of a known injected effect.

    THE FIRST VERSION OF THIS WAS WRONG AND THE OUTPUT SAID SO. It bootstrapped the REAL event
    observations and added an injection, so at an injected effect of 0.00pp the detection rate came
    out at 54% (FOMC) and 90% (RBI) instead of the placebo rate. It was measuring "the real effect
    plus the injection", which cannot distinguish a powerful test from a test looking at data that
    already contains a signal -- a power curve whose null point is not the false-positive rate is not
    a power curve. A design incapable of reporting LOW power is exactly the kind of instrument this
    project refuses to trust.

    Two valid modes, both anchored so that effect 0 must reproduce the placebo rate:

    `null_pool` -- draw the pseudo-event set from NON-event days, so no real effect is present, then
        inject. This gives the minimum detectable effect in clean conditions.

    `neutralised_events` -- use the REAL event dates, but first shift them so their median equals the
        baseline median, removing the measured effect while keeping their actual dispersion and
        clustering, then inject. This is the stricter number, because real event days are more
        volatile than ordinary days and that volatility costs power.

    `inject_into_baseline=True` is the breakage: the injection goes into the comparison set instead of
    the events, so detection must fall back to the false-positive rate.
    """
    days, index, level = V.vix_series(conn)
    chg = _changes(days, index, level, offset)
    all_event = set()
    for s in ("fomc", "rbi_mpc", "us_cpi", "india_cpi", "india_gdp"):
        all_event |= set(V.event_days(conn, s))
    pool = [d for d in days if d not in all_event and chg.get(d) is not None]
    base_full = np.asarray([chg[d] for d in pool], dtype=float)
    base_median = float(np.median(base_full))

    if mode == "neutralised_events":
        ev_days = [d for d in sorted(set(V.event_days(conn, series))) if chg.get(d) is not None]
        ev0 = np.asarray([chg[d] for d in ev_days], dtype=float)
        ev0 = ev0 - (np.median(ev0) - base_median)      # remove the real effect, keep the spread
        n = ev0.size
    elif mode == "null_pool":
        n = n_event if n_event is not None else len(set(V.event_days(conn, series)))
        ev0 = None
    else:
        raise ValueError(f"unknown mode {mode!r}")

    rng = np.random.default_rng(seed)
    out = []
    for eff in effects_pp:
        hits = 0
        for _ in range(draws):
            if mode == "neutralised_events":
                ev = rng.choice(ev0, size=n, replace=True)
                base = base_full
            else:
                pick = rng.choice(np.asarray(pool), size=n, replace=False)
                picked = set(pick.tolist())
                ev = np.asarray([chg[d] for d in pick], dtype=float)
                base = np.asarray([chg[d] for d in pool if d not in picked], dtype=float)
            if inject_into_baseline:
                base = base + eff
            else:
                ev = ev + eff
            _, p_t = stats.ttest_ind(ev, base, equal_var=False)
            _, p_u = stats.mannwhitneyu(ev, base, alternative="two-sided")
            hits += (p_t < 0.05 and p_u < 0.05)
        out.append({"effect_pp": eff, "n_event": int(n), "draws": draws, "mode": mode,
                    "detect_rate": hits / draws, "inject_into_baseline": inject_into_baseline})
    return out


def mde(rows: list[dict], target: float = 0.80) -> float | None:
    """Smallest |effect| whose detection rate reaches `target`, by linear interpolation."""
    pts = sorted(((abs(r["effect_pp"]), r["detect_rate"]) for r in rows), key=lambda x: x[0])
    for (e0, d0), (e1, d1) in zip(pts, pts[1:]):
        if d0 < target <= d1:
            if d1 == d0:
                return e1
            return e0 + (target - d0) * (e1 - e0) / (d1 - d0)
    return pts[-1][0] if pts and pts[-1][1] >= target else None
