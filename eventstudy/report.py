"""Step 6: the per-family report.

Three rules it enforces, because each corresponds to a way this kind of report usually misleads:

1. **Every exploratory p-value passes through Benjamini-Hochberg across the whole grid.** The grid is
   ~240 cells per mapping; at alpha=0.05 about 12 would "reach significance" with no effect present.
   An uncorrected exploratory p-value is not a finding.
2. **Every null carries its minimum detectable effect.** "Not significant" without an MDE is
   unreadable: it could mean "no effect" or "no power". The MDE says which.
3. **The primary VIX result is labelled underpowered and under forward test**, not established.
"""
from __future__ import annotations

import sqlite3

import numpy as np
from scipy import stats
from scipy.stats import nct
from scipy.stats import t as tdist

from . import study


def mde_z(n: int, sd: float, alpha: float = 0.05, power: float = 0.80) -> float | None:
    """Smallest |mean z| a two-sided one-sample t-test would detect at `power`, given n and sd."""
    if n < 4 or sd <= 0:
        return None
    crit = tdist.ppf(1 - alpha / 2, n - 1)
    lo, hi = 0.0, 5.0
    for _ in range(60):
        mid = (lo + hi) / 2
        nc = mid / sd * np.sqrt(n)
        p = (1 - nct.cdf(crit, n - 1, nc)) + nct.cdf(-crit, n - 1, nc)
        if p < power:
            lo = mid
        else:
            hi = mid
    return hi


def grid(conn: sqlite3.Connection, mode: str = "default") -> list[dict]:
    """Every exploratory cell: series x window x instrument x (absolute, relative)."""
    out = []
    for series in ("rbi_mpc", "fomc", "us_cpi", "india_cpi", "india_gdp"):
        for window in study.WINDOWS:
            for field, kind in (("z", "absolute"), ("rel_z", "relative to Nifty 50")):
                for r in study.aggregate(conn, mode, window, field=field, series=series):
                    if r.get("n", 0) < 5:
                        continue
                    if field == "rel_z" and r["kind"] != "sector":
                        continue
                    r.update({"series": series, "window": window, "measure": kind})
                    r["mde_z"] = mde_z(r["n"], r["sd"])
                    out.append(r)
    return out


def apply_bh(cells: list[dict], alpha: float = 0.05) -> dict:
    """BH across the whole family, using the more conservative of the two p-values per cell."""
    pv = [max(c["p_t"], c["p_w"]) for c in cells]
    m = len(pv)
    order = sorted(range(m), key=lambda i: pv[i])
    kmax = 0
    for rank, i in enumerate(order, 1):
        if pv[i] <= alpha * rank / m:
            kmax = rank
    survivors = {order[r - 1] for r in range(1, kmax + 1)}
    for i, c in enumerate(cells):
        c["p_used"] = pv[i]
        c["bh_survivor"] = i in survivors
        c["bh_threshold"] = alpha * (order.index(i) + 1) / m
    return {"n_cells": m, "survivors": len(survivors),
            "expected_false_positives_uncorrected": alpha * m,
            "n_uncorrected_sig": sum(1 for p in pv if p < alpha)}
