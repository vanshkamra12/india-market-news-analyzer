"""Daily returns and gap-aware event windows.

Two gap rules, because a gap damages an event study in two different ways.

**A return that spans a gap is not a daily return.** Marked `crosses_gap`, never used.

**A window containing a gap is not that window.** An event window is a sum of daily returns over
consecutive trading days; if one of those returns actually spans weeks, the cumulative figure is
meaningless. Event windows are therefore required to be gap-free in full -- they are short, and a
contaminated one cannot be repaired. Estimation windows are long (221 trading days) and are allowed
to lose some observations, because requiring 221 clean returns would discard every 2017 and 2018
event; they instead carry a minimum count, and the count actually used is reported per event.
"""
from __future__ import annotations

import math
import sqlite3

# Consecutive observations more than this many calendar days apart cannot be a weekend or a holiday
# bridge. Friday to Tuesday across a Monday holiday is 4 days, which is the longest legitimate span.
MAX_PLAUSIBLE_SPAN_DAYS = 4

# A return crosses an ARCHIVE GAP when more than this many weekdays are missing between the two
# observations. NSE has never closed for more than three consecutive weekdays, so 3 separates a
# holiday bridge (2 missing weekdays, e.g. Holi plus Good Friday) from a hole in the archive (5+).
# Judging by calendar span instead flagged four legitimate long weekends as gaps, which would have
# dropped every event window touching an Indian long weekend.
MAX_HOLIDAY_WEEKDAYS = 3

# An estimation window is -250..-30 trading days: 221 slots. This is the minimum number of CLEAN
# daily returns required inside it. 150 is a deliberate choice: it keeps events whose estimation
# window brushes a gap while still resting on more than half a year of data, and it is reported
# alongside every result so the reader can see which events are thinner than others.
MIN_ESTIMATION_OBS = 150


def build_returns(conn: sqlite3.Connection) -> dict:
    """Recompute `returns` from `prices`. Derived: deletes first."""
    import datetime as dt
    conn.execute("DELETE FROM returns")
    total = crossing = 0
    per_inst = {}
    for inst in conn.execute("SELECT id, canonical FROM instruments ORDER BY canonical"):
        rows = conn.execute("""SELECT trade_date, close FROM prices WHERE instrument_id=?
                               ORDER BY trade_date""", (inst["id"],)).fetchall()
        n = c = 0
        for a, b in zip(rows, rows[1:]):
            d0 = dt.date.fromisoformat(a["trade_date"])
            d1 = dt.date.fromisoformat(b["trade_date"])
            span = (d1 - d0).days
            missing_wd = sum(1 for k in range(1, span)
                             if (d0 + dt.timedelta(days=k)).weekday() < 5)
            gap = 1 if missing_wd > MAX_HOLIDAY_WEEKDAYS else 0
            ret = 100.0 * (b["close"] - a["close"]) / a["close"]
            conn.execute(
                """INSERT INTO returns (instrument_id, trade_date, prev_date, span_days,
                       ret_pct, log_ret, crosses_gap, missing_weekdays)
                   VALUES (?,?,?,?,?,?,?,?)""",
                (inst["id"], b["trade_date"], a["trade_date"], span, ret,
                 math.log(b["close"] / a["close"]), gap, missing_wd))
            n += 1
            c += gap
        per_inst[inst["canonical"]] = {"returns": n, "crossing": c}
        total += n
        crossing += c
    conn.commit()
    return {"returns": total, "crossing_gaps": crossing, "by_instrument": per_inst}


def trading_index(conn: sqlite3.Connection) -> tuple[list[str], dict[str, int]]:
    days = [r[0] for r in conn.execute(
        "SELECT DISTINCT trade_date FROM prices ORDER BY trade_date")]
    return days, {d: i for i, d in enumerate(days)}


def window(conn: sqlite3.Connection, instrument_id: int, day0: str,
           lo: int, hi: int, *, days: list[str] | None = None,
           index: dict[str, int] | None = None) -> dict:
    """Returns over trading-day offsets [lo, hi] relative to day0, with a usability verdict.

    Offset 0 is day 0 itself, and its return is the day-0 close against the previous close -- which
    is the reaction to an announcement made before that close.
    """
    if days is None or index is None:
        days, index = trading_index(conn)
    if day0 not in index:
        return {"usable": False, "reason": "day0 is not a trading day", "n": 0}
    i = index[day0]
    a, b = i + lo, i + hi
    if a < 1 or b >= len(days):
        return {"usable": False, "reason": "window extends outside the price history", "n": 0}
    span = days[a:b + 1]
    rows = conn.execute(
        f"""SELECT trade_date, ret_pct, log_ret, crosses_gap FROM returns
            WHERE instrument_id=? AND trade_date IN ({','.join('?' * len(span))})
            ORDER BY trade_date""", (instrument_id, *span)).fetchall()
    if len(rows) != len(span):
        return {"usable": False, "reason": f"missing returns: have {len(rows)} of {len(span)}",
                "n": len(rows)}
    dirty = [r["trade_date"] for r in rows if r["crosses_gap"]]
    if dirty:
        return {"usable": False, "reason": f"contains a gap-spanning return ({dirty[0]})",
                "n": len(rows)}
    return {"usable": True, "reason": None, "n": len(rows),
            "dates": [r["trade_date"] for r in rows],
            "cum_pct": sum(r["ret_pct"] for r in rows),
            "cum_log": sum(r["log_ret"] for r in rows),
            "rets": [r["ret_pct"] for r in rows]}


def estimation(conn: sqlite3.Connection, instrument_id: int, day0: str,
               lo: int = -250, hi: int = -30, *, days=None, index=None) -> dict:
    """Clean daily returns in the pre-event estimation window.

    Ends at -30 so it cannot touch the event windows: no look-ahead, and no contamination from the
    run-up either. Gap-spanning returns are dropped rather than failing the whole window, and the
    surviving count is returned so every result can state what it rests on.
    """
    if days is None or index is None:
        days, index = trading_index(conn)
    if day0 not in index:
        return {"usable": False, "reason": "day0 is not a trading day", "n": 0}
    i = index[day0]
    a, b = max(1, i + lo), i + hi
    if b <= a:
        return {"usable": False, "reason": "estimation window before the price history", "n": 0}
    span = days[a:b + 1]
    rows = conn.execute(
        f"""SELECT ret_pct, log_ret, crosses_gap FROM returns
            WHERE instrument_id=? AND crosses_gap=0
              AND trade_date IN ({','.join('?' * len(span))})""",
        (instrument_id, *span)).fetchall()
    rets = [r["ret_pct"] for r in rows]
    if len(rets) < MIN_ESTIMATION_OBS:
        return {"usable": False, "n": len(rets),
                "reason": f"only {len(rets)} clean returns, need {MIN_ESTIMATION_OBS}"}
    mean = sum(rets) / len(rets)
    var = sum((x - mean) ** 2 for x in rets) / (len(rets) - 1)
    return {"usable": True, "reason": None, "n": len(rets), "mean": mean,
            "sd": math.sqrt(var), "window": (span[0], span[-1])}
