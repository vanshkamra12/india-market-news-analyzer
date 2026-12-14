"""Importance scoring at article, story and event level.

A weighted heuristic, no model. It only has to rank well enough to sort a terminal feed,
and everything it produces is versioned in the derived tier and rebuilt by reprocess.

Four constraints from earlier findings shape it, and each is a decision rather than a
default:

1. CORROBORATION COUNTS PUBLISHERS, NOT FEEDS. 78% of apparent multi-source agreement was
   one newsroom filing to four sections. `corroboration_feeds` is kept at a small weight
   as a weak prominence signal -- a publication putting a story in four sections does say
   something -- but it can never substitute for independent outlets.

2. WIRE COPY IS DISCOUNTED, NOT IGNORED. 20 stories carry near-identical prose across
   publishers, which is one agency's copy reprinted, not independent corroboration. The
   decision made here: effective publishers = 1 + (n - 1) * wire_discount. At the
   configured 0.25 a story carried by five mastheads from one wire scores like two
   independent outlets rather than five. Not zero, because a wire story every desk chose
   to run is still more prominent than one nobody picked up.

3. FRESHNESS IS NOT COMPUTED FROM AN UNTRUSTED TIMESTAMP. Untrusted rows have
   published_at == fetched_at by construction, so a naive freshness decay would score
   every one of them as maximally fresh -- a systematic bias in favour of exactly the
   sources whose timestamps we do not believe. Those rows get a neutral constant and a
   flag instead, and the flag is stored so the substitution is visible.

4. TIER IS WEIGHTED LIGHTLY. Tier 0 already earns its place through corroboration and
   entity specificity. Giving tier a large direct weight on top would make PIB outrank
   everything by construction rather than on merit.
"""

from __future__ import annotations

import math
import sqlite3
from dataclasses import dataclass

from . import normalize
from .db import utcnow
from .determinism import round_float, stable_json

TS = "%Y-%m-%dT%H:%M:%S.%f"
TRUSTED_FOR_FRESHNESS = ("trusted", "document", "inferred")


@dataclass
class Score:
    value: float
    components: dict


class Scorer:
    def __init__(self, cfg, conn: sqlite3.Connection) -> None:
        self.cfg = cfg
        self.conn = conn
        self.version = cfg.version_of("importance")
        w = cfg.get("importance.weights")
        self.w = {k: float(v) for k, v in w.items()}
        self.tier_weight = {int(k): float(v) for k, v in cfg.get("importance.tier_weights").items()}
        self.severity = sorted({s.lower() for s in cfg.get("importance.severity_keywords")})
        self.severity_cap = int(cfg.get("importance.severity_cap"))
        self.half_life_h = float(cfg.get("importance.freshness_half_life_hours"))
        self.wire_discount = float(cfg.get("importance.wire_copy_discount"))
        self.neutral_freshness = float(cfg.get("importance.untrusted_freshness_value"))
        self.feed_weight = float(cfg.get("importance.feed_prominence_weight"))
        self.gate_share = float(cfg.get("linkage.entity_gate_max_df_share"))

        total = self.conn.execute(
            "SELECT COUNT(*) FROM articles WHERE revision_of IS NULL").fetchone()[0] or 1
        self.df_share = {
            r["entity_id"]: r["df"] / total for r in self.conn.execute(
                "SELECT entity_id, COUNT(DISTINCT article_id) df FROM article_entities "
                "WHERE match_method='specific' GROUP BY entity_id")}

    # ----------------------------------------------------------- components

    def severity_hits(self, text: str) -> tuple[float, list[str]]:
        norm = normalize.normalize_text(text)
        hit = [k for k in self.severity if k in norm]
        return min(len(hit), self.severity_cap) / self.severity_cap, hit[: self.severity_cap]

    def entity_specificity(self, article_ids: list[int]) -> float:
        """Rewards naming a specific listed company over generic market commentary."""
        if not article_ids:
            return 0.0
        marks = ",".join("?" * len(article_ids))
        shares = [self.df_share.get(r["entity_id"], 1.0) for r in self.conn.execute(
            f"SELECT DISTINCT entity_id FROM article_entities WHERE match_method='specific' "
            f"AND article_id IN ({marks})", article_ids)]
        if not shares:
            return 0.0
        # Normalised against the linkage gate's own definition of "specific", not against
        # 1.0. Raw (1 - df_share) barely discriminates because every share is small: the
        # Reserve Bank of India appears in 5% of the corpus and still scored 0.95, the
        # same compression problem that made entity_idf_floor useless.
        rarest = min(shares)
        return round_float(max(0.0, 1.0 - rarest / self.gate_share))

    def freshness(self, published_at: str, trust: str, now: str) -> tuple[float, bool]:
        if trust not in TRUSTED_FOR_FRESHNESS:
            return self.neutral_freshness, True
        from datetime import datetime, timezone
        try:
            then = datetime.strptime(published_at.rstrip("Z"), TS).replace(tzinfo=timezone.utc)
            ref = datetime.strptime(now.rstrip("Z"), TS).replace(tzinfo=timezone.utc)
        except ValueError:
            return self.neutral_freshness, True
        hours = max(0.0, (ref - then).total_seconds() / 3600.0)
        return round_float(math.pow(0.5, hours / self.half_life_h)), False

    def corroboration(self, publishers: int, feeds: int, wire: bool) -> tuple[float, float, dict]:
        """Returns (corroboration, prominence, detail) -- two numbers, never summed.

        These were previously blended: `value + feed_weight * prominence` was returned as a
        single field named `corroboration`, which gave 1,449 single-publisher stories a
        non-zero corroboration score. One publisher is not corroboration, so the field was
        asserting something false. This is the same feeds-vs-publishers distinction that had
        to be settled at the source layer, leaking back in through the scorer.

        `corroboration` counts distinct PUBLISHERS and is exactly zero when there is one.
        `prominence` counts FEEDS -- one newsroom filing to four sections -- and is a
        separate, weaker signal with its own weight. Nothing sums them.
        """
        effective = 1.0 + (max(publishers, 1) - 1) * (self.wire_discount if wire else 1.0)
        # log1p(effective) gave every uncorroborated story a third of the corroboration
        # weight for free, which is most of why routine single-source notices dominated.
        value = math.log1p(max(0.0, effective - 1.0)) / math.log1p(8.0)
        # Capped like every other component: the weighted sum treats each as 0..1, and an
        # uncapped prominence reached 1.131 on a 12-feed story, quietly letting one
        # component exceed its own weight.
        prominence = min(1.0, math.log1p(max(feeds, 1) - 1) / math.log1p(8.0))
        return round_float(value), round_float(prominence), {
            "publishers": publishers, "feeds": feeds, "wire_copy": wire,
            "effective_publishers": round_float(effective)}

    # -------------------------------------------------------------- scoring

    def score_story(self, story: sqlite3.Row, now: str) -> Score:
        # Body text included: severity keywords ("ban", "probe", "penalty", "withdraw")
        # live in the document, not the headline. PIB carries 0% summaries, so scoring it
        # from title+summary meant scoring our highest-value source from an eight-token
        # Hindi headline while the full release sat in article_body_text.
        members = self.conn.execute(
            "SELECT a.id, a.title_raw, a.summary_raw, b.body_text, s.tier "
            "FROM story_members m JOIN articles a ON a.id=m.article_id "
            "JOIN sources s ON s.id=a.source_id "
            "LEFT JOIN article_body_text b ON b.article_id=a.id AND b.extractor_version=? "
            "WHERE m.story_id=?",
            (self.cfg.get("documents.extractor_version"), story["id"])).fetchall()
        ids = [m["id"] for m in members]
        best_tier = min((m["tier"] for m in members), default=3)
        text = " ".join(
            f"{m['title_raw']} {m['summary_raw'] or ''} {m['body_text'] or ''}"
            for m in members)

        sev, sev_terms = self.severity_hits(text)
        corrob, prominence, corrob_detail = self.corroboration(
            story["corroboration_publishers"], story["corroboration_feeds"],
            bool(story["wire_copy_suspected"]))
        fresh, fresh_substituted = self.freshness(
            story["first_seen_at"], story["first_seen_trust"], now)
        spec = self.entity_specificity(ids)
        tier = self.tier_weight.get(best_tier, 0.35)

        value = (self.w["tier"] * tier + self.w["corroboration"] * corrob
                 + self.w["prominence"] * prominence
                 + self.w["severity"] * sev + self.w["entity"] * spec
                 + self.w["freshness"] * fresh)
        return Score(round_float(value), {
            "tier": tier, "corroboration": corrob, "prominence": prominence,
            "severity": sev,
            "entity": spec, "freshness": fresh,
            "freshness_substituted": fresh_substituted,
            "first_seen_trust": story["first_seen_trust"],
            "severity_terms": sev_terms, **corrob_detail})


def reprocess(conn: sqlite3.Connection, cfg) -> dict:
    """Score every story and event from stored data. No network."""
    scorer = Scorer(cfg, conn)
    # Freshness decay needs a reference instant, and using wall-clock "now" made the
    # whole scores table non-reproducible: a rebuild an hour later produced different
    # freshness for every row. The reference is therefore the newest fetch in the corpus,
    # which is deterministic given the same corpus and semantically what "fresh" means
    # here -- fresh relative to the most recent thing the system knows about.
    reference = conn.execute(
        "SELECT MAX(fetched_at) FROM articles WHERE revision_of IS NULL").fetchone()[0] \
        or utcnow()
    now = reference

    # Same reason as tagging.reprocess: INSERT OR REPLACE cannot remove a row, so every
    # score from a previous scorer version survived alongside the new one. The scores table
    # is keyed by (subject_type, subject_id, score_name, scorer_version), which means a
    # rebuild that produces FEWER subjects -- or a subject that no longer exists because the
    # story layer was rebuilt with different ids -- leaves orphans behind forever. Reading
    # the table without filtering on scorer_version then mixes two generations: the first
    # check of the corroboration/prominence split reported 27,202 stories when only 17,159
    # had been scored, and the 1,449 offending rows it found were all from the old version.
    #
    # Scores are wholly derived and cheap to recompute, so the whole table is cleared.
    conn.execute("DELETE FROM scores")

    run_id = conn.execute(
        "INSERT INTO processing_runs(kind,version,config_hash,started_at) VALUES (?,?,?,?)",
        ("score", scorer.version, cfg.section_hashes.get("importance", ""), now)).lastrowid

    stories = conn.execute("SELECT * FROM stories").fetchall()
    for story in stories:
        s = scorer.score_story(story, now)
        conn.execute(
            "INSERT OR REPLACE INTO scores(subject_type,subject_id,score_name,value,"
            "components,scorer_version,computed_at) VALUES ('story',?,?,?,?,?,?)",
            (story["id"], "importance", s.value, stable_json(s.components),
             scorer.version, now))

    # An event scores as the strongest story in it, plus a small bonus for breadth: an
    # occurrence generating many stories matters more than one generating a single story.
    events = conn.execute("SELECT id FROM events").fetchall()
    for event in events:
        rows = conn.execute(
            "SELECT sc.value FROM story_event_links l JOIN scores sc "
            "ON sc.subject_id=l.story_id AND sc.subject_type='story' "
            "AND sc.scorer_version=? WHERE l.event_id=?",
            (scorer.version, event["id"])).fetchall()
        if not rows:
            continue
        values = sorted((r["value"] for r in rows), reverse=True)
        breadth = math.log1p(len(values) - 1) / math.log1p(8.0)
        value = min(100.0, values[0] * (1.0 + 0.15 * breadth))
        conn.execute(
            "INSERT OR REPLACE INTO scores(subject_type,subject_id,score_name,value,"
            "components,scorer_version,computed_at) VALUES ('event',?,?,?,?,?,?)",
            (event["id"], "importance", round_float(value),
             stable_json({"top_story": values[0], "stories": len(values),
                          "breadth": round_float(breadth)}), scorer.version, now))

    conn.execute("UPDATE processing_runs SET finished_at=?, subject_count=? WHERE run_id=?",
                 (utcnow(), len(stories) + len(events), run_id))
    return {"scorer_version": scorer.version, "stories_scored": len(stories),
            "events_scored": len(events)}
