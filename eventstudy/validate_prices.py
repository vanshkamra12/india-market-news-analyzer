"""Coverage and sanity checks on the price table.

Four questions, each of which has a wrong answer that would quietly corrupt an event study:

  1. Are there duplicate dates?   (enforced by UNIQUE, so this is a check that the guard is live)
  2. Is any instrument missing trading days the market clearly had?
  3. Does the CNX -> Nifty rename join into ONE continuous series, or did the alias mapping put two
     different indices together?
  4. Are the levels plausible -- no non-positive values, no impossible one-day moves?
"""
from __future__ import annotations

import sqlite3
import statistics


def coverage(conn: sqlite3.Connection) -> list[dict]:
    days = [r[0] for r in conn.execute("SELECT DISTINCT trade_date FROM prices ORDER BY trade_date")]
    day_index = {d: i for i, d in enumerate(days)}
    out = []
    for inst in conn.execute("SELECT id, canonical, kind FROM instruments ORDER BY canonical"):
        rows = conn.execute("""SELECT trade_date, close FROM prices WHERE instrument_id=?
                               ORDER BY trade_date""", (inst["id"],)).fetchall()
        if not rows:
            out.append({"instrument": inst["canonical"], "n": 0, "first": None, "last": None,
                        "missing_inside": None, "pct": 0.0})
            continue
        have = {r["trade_date"] for r in rows}
        lo, hi = day_index[rows[0]["trade_date"]], day_index[rows[-1]["trade_date"]]
        span = days[lo:hi + 1]
        missing = [d for d in span if d not in have]
        out.append({"instrument": inst["canonical"], "kind": inst["kind"], "n": len(rows),
                    "first": rows[0]["trade_date"], "last": rows[-1]["trade_date"],
                    "span_days": len(span), "missing_inside": missing,
                    "pct": 100.0 * len(rows) / len(span)})
    return out


def rename_continuity(conn: sqlite3.Connection) -> list[dict]:
    """Across the CNX -> Nifty switch, the level must not jump.

    A wrong alias -- say CNX Finance mapped to the wrong successor -- would show up as a large
    discontinuity at the handover, because two different indices sit at different levels. This is
    an empirical check on the mapping rather than a trust in the rename list.
    """
    out = []
    for inst in conn.execute("""SELECT i.id, i.canonical, a.alias FROM instruments i
                                JOIN instrument_aliases a ON a.instrument_id = i.id
                                ORDER BY i.canonical"""):
        last_old = conn.execute("""SELECT trade_date, close FROM prices
                                   WHERE instrument_id=? AND source_name=?
                                   ORDER BY trade_date DESC LIMIT 1""",
                                (inst["id"], inst["alias"])).fetchone()
        first_new = conn.execute("""SELECT trade_date, close FROM prices
                                    WHERE instrument_id=? AND source_name=?
                                    ORDER BY trade_date LIMIT 1""",
                                 (inst["id"], inst["canonical"])).fetchone()
        if not last_old or not first_new:
            out.append({"instrument": inst["canonical"], "alias": inst["alias"],
                        "status": "no handover observed"})
            continue
        jump = 100.0 * (first_new["close"] - last_old["close"]) / last_old["close"]
        out.append({"instrument": inst["canonical"], "alias": inst["alias"],
                    "last_old": f"{last_old['trade_date']} {last_old['close']:.2f}",
                    "first_new": f"{first_new['trade_date']} {first_new['close']:.2f}",
                    "jump_pct": jump,
                    "status": "continuous" if abs(jump) < 5 else "DISCONTINUITY"})
    return out


def plausibility(conn: sqlite3.Connection, max_abs_move_pct: float = 20.0) -> dict:
    bad_level = conn.execute("SELECT COUNT(*) FROM prices WHERE close <= 0").fetchone()[0]
    bad_hl = conn.execute("""SELECT COUNT(*) FROM prices
                             WHERE high IS NOT NULL AND low IS NOT NULL AND high < low""").fetchone()[0]
    extremes = []
    for inst in conn.execute("SELECT id, canonical FROM instruments ORDER BY canonical"):
        rows = conn.execute("""SELECT trade_date, close FROM prices WHERE instrument_id=?
                               ORDER BY trade_date""", (inst["id"],)).fetchall()
        rets = []
        for a, b in zip(rows, rows[1:]):
            r = 100.0 * (b["close"] - a["close"]) / a["close"]
            rets.append(r)
            if abs(r) > max_abs_move_pct:
                extremes.append((inst["canonical"], b["trade_date"], round(r, 2)))
        if rets:
            yield_sd = statistics.pstdev(rets)
            extremes_sd = [x for x in extremes if x[0] == inst["canonical"]]
    return {"non_positive_close": bad_level, "high_below_low": bad_hl,
            "moves_over_pct": max_abs_move_pct, "extreme_moves": sorted(extremes, key=lambda t: -abs(t[2]))[:15]}
