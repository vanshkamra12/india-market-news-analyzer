"""Brain v2: which corpus events qualify, and how many clean independent observations exist.

    python -m eventstudy.v2_funnel <news_snapshot.db> [--json OUT]

Reads a news-corpus SNAPSHOT read-only and eventstudy.db read-only. Computes no returns: it touches
the price table only for the trading calendar. The rules are those registered in HYPOTHESES.md
("Brain v2"); changing one voids that registration.

Arms. The MAIN test is `primary`: trusted/document t0 and >= 2 publishers. The others are reported
for scale only and are not tested.
"""
from __future__ import annotations

import argparse
import json
import re
import sqlite3
from collections import Counter, defaultdict
from datetime import datetime, time, timedelta, timezone
from pathlib import Path

ES_DB = Path(__file__).resolve().parent / "data" / "eventstudy.db"

RULES_VERSION = "v2-rules-1"
FAMILIES = {"govt_policy": "policy", "gst": "policy", "regulatory": "regulatory",
            "tariff_trade": "trade", "crude": "commodity", "commodity_shock": "commodity",
            "monsoon_agri": "commodity", "geopolitical": "geopolitical"}
# Taxonomy sector -> index. A sector absent here has no index we hold, or none that is unambiguously
# its own (agri, sugar, textiles, aviation, psu), and an event it dominates is excluded.
INSTR = {"banking": "Nifty Bank", "nbfc": "Nifty Financial Services",
         "insurance": "Nifty Financial Services", "it": "Nifty IT", "pharma": "Nifty Pharma",
         "auto": "Nifty Auto", "fmcg": "Nifty FMCG", "metals": "Nifty Metal",
         "realty": "Nifty Realty", "oil_gas": "Nifty Oil & Gas", "power": "Nifty Energy",
         "renewables": "Nifty Energy", "media": "Nifty Media", "infra": "Nifty Infrastructure",
         "defence": "Nifty India Defence", "chemicals": "Nifty Chemicals",
         "cement": "Nifty Cement", "telecom": "Nifty Telecommunications",
         "capital_goods": "Nifty Capital Goods", "logistics": "Nifty Transportation & Logistics"}
MAX_KNOW_LAG_SEC = 3600       # 4x the slowest poll interval (900s); median measured lag 969s
EARLY_SEC = 2 * 3600          # family/sector read only from members fetched by known + 2h
OUTAGE_GUARD_SEC = 6 * 3600   # no global outage in [t0 - 6h, known]
DOMINANCE = 2 / 3
MIN_PUBLISHERS_MAIN = 2
WRAP = re.compile(r"\b(sensex|nifty|stocks?|shares?|equit(y|ies)|markets?|indices|index)\b", re.I)
# article_subjects reasons that mark a roundup or a market report rather than one occurrence.
ROUNDUP = {"live_updates", "market_wrap", "daily_rate", "stocks_to_watch", "top_n_list",
           "basket_stocks", "recommendation"}
IST = timezone(timedelta(hours=5, minutes=30))
CLOSE = time(15, 30)
ARMS = {"primary": (False, 2), "primary_1pub": (False, 1),
        "inferred": (True, 2), "inferred_1pub": (True, 1)}


def _ts(s: str) -> datetime:
    return datetime.fromisoformat(s.replace("Z", "+00:00"))


class Calendar:
    def __init__(self, es: sqlite3.Connection):
        self.es = es
        self.days = [r[0] for r in es.execute(
            "SELECT DISTINCT trade_date FROM prices WHERE instrument_id = "
            "(SELECT id FROM instruments WHERE canonical='Nifty 50') ORDER BY 1")]
        self.pos = {d: i for i, d in enumerate(self.days)}
        self.scheduled = {r[0] for r in es.execute(
            "SELECT day0 FROM event_day0 WHERE mapping_mode='default' AND day0 IS NOT NULL")}
        self.ids = {r[1]: r[0] for r in es.execute("SELECT id, canonical FROM instruments")}

    def usable(self, index: str, day0: str) -> str | None:
        """None if (index, day0) can be measured, else why not. Reads which return ROWS exist and
        their gap flags only -- never a return value -- so it can run before the trigger.

        Clean means: every return in [-5,+5] present, none crossing a gap, each starting from the
        market's previous trading day (a day missing for one index alone -- Healthcare 2021 -- is
        not flagged by the v1 gap rule); and >= 150 clean returns in the [-250,-30] estimation
        window for both the index and Nifty 50 (v1 MIN_ESTIMATION_OBS)."""
        i = self.pos.get(day0)
        if i is None or i + 5 >= len(self.days):
            return "window not yet complete"
        if i - 250 < 1:
            return "before price history"
        for name in (index, "Nifty 50"):
            iid = self.ids[name]
            span = self.days[i - 5:i + 6]
            rows = {r[0]: r for r in self.es.execute(
                f"SELECT trade_date, prev_date, crosses_gap FROM returns WHERE instrument_id=? "
                f"AND trade_date IN ({','.join('?' * len(span))})", (iid, *span))}
            for d in span:
                r = rows.get(d)
                if r is None or r[2] or r[1] != self.days[self.pos[d] - 1]:
                    return "window has a missing or gap-spanning return"
            est = self.days[i - 250:i - 29]
            n = self.es.execute(
                f"SELECT COUNT(*) FROM returns WHERE instrument_id=? AND crosses_gap=0 "
                f"AND trade_date IN ({','.join('?' * len(est))})", (iid, *est)).fetchone()[0]
            if n < 150:
                return "estimation window too short (index history)"
        return None

    def day0(self, t: datetime) -> str | None:
        """v1's standing rule: first trading day whose 15:30 IST close is at or after t."""
        loc = t.astimezone(IST)
        d = loc.date() + (timedelta(days=1) if loc.time() > CLOSE else timedelta(0))
        iso = d.isoformat()
        return next((x for x in self.days if x >= iso), None)


def qualify(news: sqlite3.Connection, cal: Calendar) -> tuple[dict, list[dict]]:
    """(funnel[arm][family] Counter, candidates with the arm(s) each qualifies under)."""
    news.row_factory = sqlite3.Row
    outages = [(_ts(a), _ts(b)) for a, b in news.execute(
        "SELECT started_at, ended_at FROM v_outage_windows WHERE scope='global'")]
    funnel: dict = {a: defaultdict(Counter) for a in ARMS}
    out = []
    events = news.execute("""
      SELECT e.id, e.primary_family fam, e.first_seen_at t0, e.first_seen_trust trust,
             e.first_seen_article_id aid, a.fetched_at known, a.title_raw title,
             (SELECT 1 FROM event_schedule_links l WHERE l.event_id=e.id) sched,
             (SELECT MAX(s.corroboration_publishers) FROM story_event_links k
                JOIN stories s ON s.id=k.story_id WHERE k.event_id=e.id) pubs,
             (SELECT reason FROM article_subjects x WHERE x.article_id=a.id) subj
      FROM events e JOIN articles a ON a.id=e.first_seen_article_id
      WHERE e.superseded_by IS NULL ORDER BY e.id""").fetchall()
    for e in events:
        fam = FAMILIES.get(e["fam"])
        t0, known = _ts(e["t0"]), _ts(e["known"])
        verdict: dict[str, str] = {}
        for arm, (allow_inferred, min_pub) in ARMS.items():
            verdict[arm] = _verdict(news, cal, e, fam, t0, known, outages, allow_inferred, min_pub)
            funnel[arm][fam or "other_family"][verdict[arm]] += 1
        if any(v.startswith("=") for v in verdict.values()):
            out.append(_packet(news, cal, e, fam, t0, known, verdict))
    return funnel, out


def _verdict(news, cal, e, fam, t0, known, outages, allow_inferred, min_pub) -> str:
    if not fam:
        return "x family not in scope"
    if e["sched"]:
        return "x scheduled (calendar-linked)"
    if e["trust"] not in ("trusted", "document"):
        # An inferred t0 is a publisher clock marked suspect, with no error bar. The information was
        # public by our fetch at the latest, so it is used only when day 0 does not depend on it.
        if not (allow_inferred and e["trust"] == "inferred" and cal.day0(t0) == cal.day0(known)):
            return f"x t0 trust {e['trust']}"
    if (known - t0).total_seconds() > MAX_KNOW_LAG_SEC:
        return "x t0 not seen as it broke (>1h)"
    lo = t0 - timedelta(seconds=OUTAGE_GUARD_SEC)
    if any(a < known and b > lo for a, b in outages):
        return "x outage near t0"
    if (e["pubs"] or 0) < min_pub:
        return f"x <{min_pub} publishers"
    if WRAP.search(e["title"] or "") or (e["subj"] in ROUNDUP):
        return "x t0 article is a market report or roundup"
    index, why = _map(news, e["id"], known)
    if index is None:
        return why
    d0 = cal.day0(t0)
    if d0 is None:
        return "x day0 beyond price history"
    if d0 in cal.scheduled:
        return "x day0 is a scheduled-event day"
    why = cal.usable(index, d0)
    if why:
        return "x " + why
    return "= qualifying"


def _early_articles(news, event_id, known) -> list[int]:
    cutoff = (known + timedelta(seconds=EARLY_SEC)).strftime("%Y-%m-%dT%H:%M:%S.999Z")
    return [r[0] for r in news.execute(
        """SELECT DISTINCT m.article_id FROM story_event_links k
           JOIN story_members m ON m.story_id=k.story_id
           JOIN articles a ON a.id=m.article_id
           WHERE k.event_id=? AND a.fetched_at<=? ORDER BY a.fetched_at, a.id""",
        (event_id, cutoff))]


def _map(news, event_id, known) -> tuple[str | None, str]:
    per: Counter = Counter()
    tagged = 0
    for aid in _early_articles(news, event_id, known):
        secs = {r[0] for r in news.execute(
            "SELECT tag FROM article_tags WHERE article_id=? AND tag_type='sector'", (aid,))}
        tagged += bool(secs)
        for x in {INSTR.get(s, "unmapped:" + s) for s in secs}:
            per[x] += 1
    if not tagged:
        return None, "x no sector tag (unmappable)"
    (top, cnt), *rest = per.most_common()
    if top.startswith("unmapped:"):
        return None, "x sector has no index held"
    if cnt / tagged < DOMINANCE or (rest and rest[0][1] == cnt):
        return None, "x ambiguous sector"
    return top, "mapped"


def _packet(news, cal, e, fam, t0, known, verdict) -> dict:
    index, _ = _map(news, e["id"], known)
    arts = []
    for aid in _early_articles(news, e["id"], known):
        a = news.execute("""SELECT a.title_raw, a.summary_raw, a.fetched_at, s.name
                            FROM articles a JOIN sources s ON s.id=a.source_id WHERE a.id=?""",
                         (aid,)).fetchone()
        arts.append({"source": a["name"], "fetched_at": a["fetched_at"],
                     "title": a["title_raw"], "summary": (a["summary_raw"] or "")[:600]})
    return {"event_id": e["id"], "seed_article_id": e["aid"], "family": fam, "index": index, "t0": e["t0"],
            "t0_as_known_at": e["known"], "trust": e["trust"], "day0": cal.day0(t0),
            "arms": sorted(a for a, v in verdict.items() if v.startswith("=")), "articles": arts}


def observations(cands: list[dict], arm: str = "primary") -> set[tuple[str, str]]:
    """Independent observations: one per (index, day 0). Several events on the same index and day
    share one return, whatever their families, so they are one observation."""
    return {(c["index"], c["day0"]) for c in cands if arm in c["arms"]}


def main() -> int:
    ap = argparse.ArgumentParser()
    ap.add_argument("news_db")
    ap.add_argument("--json", help="write qualifying candidates (with early articles) here")
    args = ap.parse_args()
    news = sqlite3.connect(f"file:{args.news_db}?mode=ro", uri=True)
    es = sqlite3.connect(f"file:{ES_DB}?mode=ro", uri=True)
    cal = Calendar(es)
    funnel, cands = qualify(news, cal)
    span = news.execute("SELECT MIN(first_seen_at), MAX(first_seen_at) FROM events").fetchone()
    print(f"rules {RULES_VERSION}; events {span[0]} .. {span[1]}; prices to {cal.days[-1]}")
    for arm in ARMS:
        obs = observations(cands, arm)
        print(f"\n== arm {arm}: {sum(arm in c['arms'] for c in cands)} events, {len(obs)} observations, "
              f"{len({o[1] for o in obs})} distinct days")
        fam_obs = {(c["family"], c["index"], c["day0"]) for c in cands if arm in c["arms"]}
        print("   by family (an observation may belong to two):", dict(Counter(o[0] for o in fam_obs)))
        print("   by index :", dict(Counter(o[0] for o in obs)))
        if arm == "primary":
            for fam in sorted(funnel[arm]):
                print(f"   {fam}: " + ", ".join(f"{k} {v}" for k, v in sorted(funnel[arm][fam].items())))
    if args.json:
        Path(args.json).write_text(json.dumps(cands, ensure_ascii=False, indent=1))
        print(f"\n{len(cands)} candidates written to {args.json}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
