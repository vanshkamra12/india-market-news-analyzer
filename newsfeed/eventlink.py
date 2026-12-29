"""The EVENT layer: linking stories to real-world occurrences.

An EVENT is a real-world occurrence that generates M stories over days, weeks or months.
Stories are linked to it by shared entities, a shared coarse supergroup, and narrative
continuity — never by text similarity. This module deliberately shares no similarity
function with dedup.py and does not import it; tests/separation_test.py enforces that,
because the two metrics converging quietly is the failure this architecture is built to
prevent.

Governing rules, all established earlier and none of them negotiable here:

  * Error asymmetry. Wrongly merging two events is unrecoverable; failing to merge is
    cheap. Uncertain linkage becomes a candidate_link with a confidence, left unresolved.
  * story_event_links is M:N by design, so the common ambiguous case never requires a
    merge decision at all.
  * Anchors are weighted only when present on BOTH sides. They appear at the official
    stage and are absent at the rumour stage, so scoring their absence would fail the
    rumour->official link specifically and bias every t0 late in the same direction.
  * Early-state stories always surface as candidates regardless of score, for the same
    reason.
  * events.first_seen_at is write-once and records the trust of the article that supplied
    it. It is the t0 every abnormal-return window is measured from.
"""

from __future__ import annotations

import math
import sqlite3
from functools import lru_cache
from collections import Counter, defaultdict
from dataclasses import dataclass, field
from datetime import datetime, timedelta, timezone

from . import calendar, decisions as decisions_mod, maintenance, publishers
from .config import supergroup_of
from .db import utcnow
from .determinism import round_float, sha256_text, stable_json

TS = "%Y-%m-%dT%H:%M:%S.%f"


@lru_cache(maxsize=1 << 16)
def _parse(ts: str) -> datetime:
    return datetime.strptime(ts.rstrip("Z"), TS).replace(tzinfo=timezone.utc)


@dataclass
class StoryFeatures:
    story_id: int
    first_seen_at: str
    first_seen_trust: str
    canonical_article_id: int
    title: str
    supergroup: str | None
    family: str | None
    entities: dict[int, float]          # entity_id -> idf
    anchors: set[str]
    state: str
    multi_subject: bool = False


@dataclass
class Scored:
    event_id: int
    confidence: float
    components: dict
    anchors_present: bool


@dataclass
class EventReport:
    stories_seen: int = 0
    stories_gated_out: int = 0
    events_created: int = 0
    links_written: int = 0
    candidates_written: int = 0
    candidates_from_early_state: int = 0
    transitions: int = 0
    multi_event_stories: int = 0
    merge_hints: int = 0
    calendar_matched: int = 0
    df_share_snapshot_id: int = 0
    cannot_link_blocks: int = 0
    must_link_forced: int = 0
    must_link_satisfied: int = 0
    decision_conflicts: int = 0
    by_supergroup: dict = field(default_factory=dict)
    t0_trust: dict = field(default_factory=dict)


class EventLinker:
    def __init__(self, cfg, conn: sqlite3.Connection) -> None:
        self.cfg = cfg
        self.conn = conn
        self.version = cfg.version_of("linkage")
        self.state_version = cfg.version_of("event_states")
        self.tagger_version = cfg.version_of("taxonomy")

        link = cfg["linkage"]
        self.w = {k: float(v) for k, v in link["weights"].items()}
        self.redist = {k: float(v) for k, v in link["anchor_redistribution"].items()}
        self.link_threshold = float(link["thresholds"]["link"])
        self.multi_subject_threshold = float(link["thresholds"]["link_multi_subject"])
        self.review_floor = float(link["thresholds"]["review_floor"])
        self.early_floor = float(link["thresholds"]["review_floor_early_state"])
        self.early_states = set(link["early_states"])
        self.idf_floor = float(link["entity_idf_floor"])
        self.min_shared = int(link["min_shared_entities"])
        # IDF turned out to be the wrong gate parameter: log compresses the range to
        # 3.97-7.14 across this corpus, so any floor either admits everything or nothing.
        # Document-frequency SHARE is direct and interpretable -- an entity naming 5% of
        # the corpus ("Reserve Bank of India", "Delhi") is a topic, not a discriminator.
        self.gate_max_df_share = float(link["entity_gate_max_df_share"])
        self.gate_min_shared_topical = int(link["entity_gate_min_shared_topical"])
        self.non_gating_kinds = frozenset(link["non_gating_kinds"])
        self.kind_of: dict[int, str] = {
            r[0]: r[1] for r in conn.execute("SELECT id, kind FROM entities")}
        self.df_share: dict[int, float] = {}
        self._rejections: list[tuple] = []
        # Human verdicts are HARD constraints, not scores. They are loaded once per run.
        self._must_link, self._cannot_link = decisions_mod.load(conn)
        self._article_of_story: dict[int, set[int]] = {}
        self.record_empty_rejections = bool(link.get("record_empty_gate_rejections", False))
        self.half_life = float(link["recency_half_life_days"])
        self.max_gap = float(link["max_gap_days"])
        self.calendar_window_hours = float(link["calendar_match_window_hours"])
        self.entity_name: dict[int, str] = {
            r[0]: r[1] for r in conn.execute("SELECT id, name FROM entities")}
        self._story_text_cache: dict[int, str] = {}
        self.supergroup_of = supergroup_of(cfg)

        import re
        self.state_rules = {
            state: [re.compile(p, re.I) for p in patterns]
            for state, patterns in cfg.get("event_states.rules").items()
        }
        self.state_vetoes = {
            state: [re.compile(p, re.I) for p in patterns]
            for state, patterns in (cfg.get("event_states.vetoes") or {}).items()
        }
        self.allowed = cfg.get("event_states.allowed_transitions")
        self.initial_state = cfg.get("event_states.initial_state")

    def _build_state_tables(self) -> None:
        """Derived lazily from `state_rules` / `state_vetoes`, so anything that sets those two
        (including the detector-only stub in tests/state_test.py) gets the fast path too."""
        self._state_order = list(self.cfg.get("event_states.states"))
        # One alternation per state: "any pattern matches" is exactly "the alternation matches",
        # and one scan of a long body beats N. Every pattern is wrapped as (?:...) so a
        # top-level `|` inside one cannot leak into its neighbour.
        self._state_rule_any = {st: self._any_of(ps) for st, ps in self.state_rules.items() if ps}
        self._state_veto_any = {st: self._any_of(ps) for st, ps in self.state_vetoes.items() if ps}

    @staticmethod
    def _any_of(patterns):
        import re
        if len(patterns) == 1:
            return patterns[0]
        return re.compile("|".join(f"(?:{p.pattern})" for p in patterns), re.I)

    # ------------------------------------------------------------- features

    def features(self, story: sqlite3.Row) -> StoryFeatures:
        # Body text is included deliberately. State detection over title+summary alone
        # never saw the PIB release bodies and RBI circular text we fetch, so `official`
        # language sitting in the document was invisible: the detector produced
        # `official` for 22 of 30 Tier 0 documents when given the body, and never once
        # inside the linker.
        members = self.conn.execute(
            "SELECT a.id, a.title_raw, a.summary_raw, b.body_text FROM story_members m "
            "JOIN articles a ON a.id = m.article_id "
            "LEFT JOIN article_body_text b ON b.article_id = a.id AND b.extractor_version = ? "
            "WHERE m.story_id=? ORDER BY a.id",
            (self.cfg.get("documents.extractor_version"), story["id"])).fetchall()
        ids = [m["id"] for m in members] or [story["canonical_article_id"]]
        marks = ",".join("?" * len(ids))

        families = Counter(
            r["tag"] for r in self.conn.execute(
                f"SELECT tag FROM article_tags WHERE tag_type='event_family' "
                f"AND tagger_version=? AND article_id IN ({marks})",
                (self.tagger_version, *ids)))
        family = families.most_common(1)[0][0] if families else None
        supergroup = self.supergroup_of.get(family) if family else None

        entities = {
            r["entity_id"]: (r["idf"] if r["idf"] is not None else 9.0)
            for r in self.conn.execute(
                f"SELECT ae.entity_id, e.idf FROM article_entities ae "
                f"JOIN entities e ON e.id = ae.entity_id "
                f"WHERE ae.match_method='specific' AND COALESCE(e.idf, 9) >= ? "
                f"AND ae.article_id IN ({marks})", (self.idf_floor, *ids))}

        anchors = {r["anchor_norm"] for r in self.conn.execute(
            f"SELECT anchor_norm FROM article_anchors WHERE article_id IN ({marks})", ids)}

        # A story is multi-subject when its members are. Every one of the five EVENT false
        # positives in the week-38 grade was a recurring daily report -- "Rupee falls 28
        # paise", then 25, then 10 -- collapsed into a single event. Such a story shares
        # entities and family with every other day's edition, so the ordinary gate cannot
        # separate them: what differs is that the article is a series, not an occurrence.
        multi = bool(self.conn.execute(
            f"SELECT 1 FROM article_subjects WHERE multi_subject=1 "
            f"AND article_id IN ({marks}) LIMIT 1", ids).fetchone())

        text = " ".join(
            f"{m['title_raw']} {m['summary_raw'] or ''} {m['body_text'] or ''}"
            for m in members)
        return StoryFeatures(
            story_id=story["id"], first_seen_at=story["first_seen_at"],
            first_seen_trust=story["first_seen_trust"],
            canonical_article_id=story["canonical_article_id"],
            title=members[0]["title_raw"] if members else "",
            supergroup=supergroup, family=family, entities=entities,
            anchors=anchors, state=self.detect_state(text), multi_subject=multi)

    def detect_state(self, text: str) -> str:
        """Most advanced state whose rule matches. Deterministic, rule-based, no model.

        States are scanned from the most advanced down and the first one that is not vetoed
        and has a matching rule wins. That is the same answer as scanning forward and keeping
        the last match (the result is "the last state in order that qualifies"), but it stops
        at the first hit instead of testing every state's patterns against the full body text.
        """
        if "_state_rule_any" not in self.__dict__:
            self._build_state_tables()
        for state in reversed(self._state_order):
            # A veto suppresses the whole state for this document, exactly as the tagger's
            # `veto` differs from `exclude`: it identifies the KIND of statement being made
            # rather than masking one phrase. An analyst revising a price target is not an
            # amendment however many amendment-shaped words surround it, and masking the word
            # would not help because the sentence is the problem.
            rule = self._state_rule_any.get(state)
            if rule is None:
                continue
            if rule.search(text):
                veto = self._state_veto_any.get(state)
                if veto is not None and veto.search(text):
                    continue
                return state
        return self.initial_state

    def _gate_passes(self, shared: set[int]) -> bool:
        """At least one SPECIFIC shared entity, or several topical ones together.

        A single shared topical entity is not evidence: two unrelated RBI circulars share
        "Reserve Bank of India" and nothing else, and linking them merged a forex-swap
        story with four CRR notices. But a combination is evidence -- "Crude Oil" and
        "Iran" together identify a story that neither does alone -- so commodities and
        geographies stay usable as gate keys, which the ethanol/sugar case requires.

        Topicality is a property of the entity's KIND, not of its document frequency.
        Relying on `entity_gate_max_df_share` alone was insufficient in a way that only
        showed up at 33k articles: it demotes an entity for being COMMON, and a topical
        entity can be rare. "Production Linked Incentive" (kind `scheme`, df share 0.164%)
        passed the gate as a sole key and glued five unrelated PLI programmes -- bank staff,
        agrochemicals, auto, bulk drugs, aggregate disbursement -- into event 309. No df
        threshold can separate that case, because the entity is rare by construction: it
        names an umbrella policy instrument, not an occurrence.

        The docstring above also over-described the old behaviour. Commodities and
        geographies were only *effectively* topical, via frequency; a rare one gated alone
        just as PLI did. `non_gating_kinds` now makes the kind itself decisive, so the rule
        matches the reasoning.
        """
        return self._gate_verdict(shared)[0]

    def _gate_verdict(self, shared: set[int]) -> tuple[bool, str | None]:
        """The gate decision plus WHICH clause refused it.

        The reason is the point. A rejection used to leave no row anywhere, so the 13,394
        gated-out stories were uninspectable and recall could not be attributed to any
        specific rule. Returning the clause lets every refusal be recorded and counted.
        """
        if not shared:
            return False, "no_shared_entity"
        rare_enough = [e for e in shared
                       if self.df_share.get(e, 0.0) <= self.gate_max_df_share]
        specific = [e for e in rare_enough
                    if self.kind_of.get(e) not in self.non_gating_kinds]
        if len(specific) >= self.min_shared:
            return True, None
        if len(shared) >= self.gate_min_shared_topical:
            return True, None
        # Distinguish the two ways a shared entity can fail to be specific, because they
        # imply different fixes: too common is a threshold question, wrong kind is a
        # taxonomy question.
        if not rare_enough:
            return False, "df_share_too_high"
        return False, "non_gating_kinds_only"

    def _record_rejection(self, story_id: int, event_id: int | None,
                          clause: str, shared: set[int] | None) -> None:
        """Append a gate refusal. Never promoted: this is evidence, not a candidate."""
        kinds: dict[str, int] = {}
        if shared:
            for e in shared:
                k = self.kind_of.get(e) or "unknown"
                kinds[k] = kinds.get(k, 0) + 1
        self._rejections.append((
            story_id, event_id, clause,
            stable_json(sorted(shared)) if shared else None,
            stable_json(kinds) if shared else None,
            self.version, utcnow(), self.df_share_snapshot_id))
        if len(self._rejections) >= 2000:
            self._flush_rejections()

    def _flush_rejections(self) -> None:
        if not self._rejections:
            return
        self.conn.executemany(
            "INSERT INTO gate_rejections(story_id,event_id,clause,shared_entity_ids,"
            "shared_kinds,linker_version,created_at,df_share_snapshot_id) "
            "VALUES (?,?,?,?,?,?,?,?)",
            self._rejections)
        self._rejections.clear()

    # -------------------------------------------------------------- scoring

    def score(self, story: StoryFeatures, event: sqlite3.Row,
              event_entities: dict[int, float], event_anchors: set[str],
              now: datetime) -> Scored:
        shared = set(story.entities) & set(event_entities)
        union = set(story.entities) | set(event_entities)
        weight = sum(max(story.entities.get(e, 0.0), event_entities.get(e, 0.0))
                     for e in union) or 1.0
        # Down-weight topical entities so a shared "Reserve Bank of India" contributes
        # far less than a shared "UltraTech Cement".
        entity_component = sum(
            max(story.entities.get(e, 0.0), event_entities.get(e, 0.0))
            * (1.0 - min(self.df_share.get(e, 0.0) / self.gate_max_df_share, 1.0) * 0.75)
            for e in shared) / weight

        both_have_anchors = bool(story.anchors) and bool(event_anchors)
        anchor_component = 0.0
        if both_have_anchors:
            inter = story.anchors & event_anchors
            uni = story.anchors | event_anchors
            anchor_component = len(inter) / len(uni) if uni else 0.0

        gap_days = max(0.0, (now - _parse(event["last_activity_at"])).total_seconds() / 86400.0)
        recency_component = math.pow(0.5, gap_days / self.half_life)
        # The supergroup match is a precondition, so it must not also hand out a free
        # full score. Only an exact fine-grained family match earns that.
        supergroup_component = 1.0 if event["primary_family"] == story.family else 0.4

        weights = dict(self.w)
        if not both_have_anchors:
            # The standing correction: absence of anchors on one side is not evidence of
            # non-match, so the anchor weight is redistributed rather than scored zero.
            spare = weights.pop("anchor")
            for key, share in self.redist.items():
                weights[key] = weights.get(key, 0.0) + spare * share
        else:
            weights.pop("anchor")

        confidence = (weights.get("entity", 0.0) * entity_component
                      + weights.get("supergroup", 0.0) * supergroup_component
                      + weights.get("recency", 0.0) * recency_component
                      + (self.w["anchor"] * anchor_component if both_have_anchors else 0.0))

        return Scored(event["id"], round_float(confidence), {
            "entity": round_float(entity_component),
            "anchor": round_float(anchor_component),
            "supergroup": round_float(supergroup_component),
            "recency": round_float(recency_component),
            "anchors_present": both_have_anchors,
            "shared_entities": sorted(shared),
        }, both_have_anchors)

    # ------------------------------------------------------------------ run

    def run(self, *, rebuild: bool = False) -> EventReport:
        report = EventReport()
        if rebuild:
            self._supervised_rebuild()

        publishers.ensure(self.conn, self.cfg)
        # df_share is PINNED to a snapshot, exactly as IDF is. Recomputing it from the live corpus
        # on every run made the gate drift with corpus size: the same story layer produced 3,374
        # events in one run and 3,368 in a replica minutes later, purely because the denominator
        # moved. A rebuild mints a fresh snapshot and records it; an incremental run loads the
        # active one, so the gate does not shift between rebuilds and counts stay comparable.
        self.df_share_snapshot_id = (
            self._mint_df_share_snapshot() if rebuild else self._load_df_share_snapshot())
        report.df_share_snapshot_id = self.df_share_snapshot_id

        stories = self.conn.execute(
            "SELECT * FROM stories ORDER BY first_seen_at, id").fetchall()

        cache_ent: dict[int, dict[int, float]] = defaultdict(dict)
        cache_anc: dict[int, set[str]] = defaultdict(set)
        if not rebuild:
            stories = self._resume_from_stored(stories, cache_ent, cache_anc)

        # The connection is in autocommit mode, so without an explicit transaction every INSERT
        # and UPDATE below is its own commit -- 20 of the 56 seconds of a 22k-story rebuild
        # were spent committing 327k one-row gate_rejections inserts. Writes are grouped into
        # transactions of COMMIT_EVERY stories: the result is identical, and the writer lock is
        # never held for more than a few seconds, so a live database is not starved.
        self._load_event_window()
        # The per-story lookups (members, body text, tags, entities) are random reads over a
        # database far larger than SQLite's 2 MB default page cache. 64 MB, restored afterwards.
        prev_cache = self.conn.execute("PRAGMA cache_size").fetchone()[0]
        self.conn.execute(f"PRAGMA cache_size = {-self.CACHE_KIB}")
        try:
            return self._run_stories(stories, report, cache_ent, cache_anc)
        finally:
            self.conn.execute(f"PRAGMA cache_size = {prev_cache}")

    CACHE_KIB = 65536

    def _resume_from_stored(self, stories, cache_ent, cache_anc) -> list:
        """An incremental run continues the stored event layer instead of re-scoring it.

        Without this, `run(rebuild=False)` re-scored every story from the start with empty caches:
        the first story that already had an event failed `_create_event` on UNIQUE
        events.event_key and the run aborted, and had it not, no new story could ever have linked
        to an older event because the caches start empty.

        A story is DONE once it has a link or a gate refusal with no event (refused before
        scoring: no supergroup or no specific entity); every story a run sees ends in one or the
        other. The caches are rebuilt exactly as the scoring pass built them: in story order, each
        story's entities and anchors go to its PRIMARY event, the one `_link_stories` filed it
        under -- its highest-confidence link, ties to the lower event id (the `scored` sort), or
        the event it seeded. Human must-links are applied after the scoring pass and never fed the
        caches, so they are left out here too.

        The result equals a rebuild when the new stories sort after every done one and nothing
        else changed (shown on real data, NOTES L117 s17). Where it does not, a rebuild resets it:
          * A done story is never re-featured. Members that join a linked story do not reach its
            event (measured small: 3 events on the Oct-7 corpus), and a story refused before
            scoring stays refused even if a later `reprocess --stage tag|entity` gives it a
            supergroup or entities (reproduced). Rebuild after any reprocess.
          * A late story (first_seen_at before done stories) is scored against an event layer
            that has already moved past it; a rebuild would process it first and might seed
            differently. t0 is never moved (tests/t0_revision_test.py).
          * The cannot-link check reads event membership from stored links, including human
            must-links an earlier run applied, which a rebuild applies only after scoring. The
            incremental run can therefore refuse a pair the rebuild would link (the safe side).
          * df_share and IDF stay on the active snapshot.
          * apply_must_links runs again on every run; a must-link that still clashes files a new
            candidate_decision_conflicts row each time, as repeated rebuilds already do (that
            table is not cleared by a rebuild).
        """
        done = {r[0] for r in self.conn.execute(
            "SELECT story_id FROM story_event_links UNION "
            "SELECT story_id FROM gate_rejections WHERE event_id IS NULL")}
        if not done:
            return stories
        primary: dict[int, tuple[float, int]] = {}
        for r in self.conn.execute(
                "SELECT story_id, event_id, confidence FROM story_event_links "
                "WHERE method IN ('seed', 'scored')"):
            key = (-r["confidence"], r["event_id"])
            cur = primary.get(r["story_id"])
            if cur is None or key < cur:
                primary[r["story_id"]] = key
        for story in stories:
            key = primary.get(story["id"])
            if key is not None:
                f = self.features(story)
                cache_ent[key[1]].update(f.entities)
                cache_anc[key[1]] |= f.anchors
        return [s for s in stories if s["id"] not in done]

    def _run_stories(self, stories, report, cache_ent, cache_anc) -> EventReport:
        own_txn = not self.conn.in_transaction
        if own_txn:
            self.conn.execute("BEGIN IMMEDIATE")
        try:
            self._link_stories(stories, report, cache_ent, cache_anc, own_txn)
            self._flush_rejections()
            if self._must_link:
                self.apply_must_links(report)
        except BaseException:
            if own_txn and self.conn.in_transaction:
                self.conn.execute("ROLLBACK")
            raise
        if own_txn:
            self.conn.execute("COMMIT")
        return report

    # IMMEDIATE, not deferred: a deferred BEGIN followed by a read takes a snapshot, and if another
    # connection commits before this transaction's first write, that write fails at once with
    # SQLITE_BUSY_SNAPSHOT -- busy_timeout does not apply. Taking the write lock up front waits on
    # busy_timeout like the old autocommit statements did. (Review of 1d6ec10; reproduced on WAL.)
    COMMIT_EVERY = 500

    # ---------------------------------------------------- in-memory event window
    #
    # The candidate query used to be `SELECT * FROM events WHERE supergroup=? AND superseded_by
    # IS NULL AND julianday(?) - julianday(last_activity_at) <= ?`, which SQLite answers with a
    # full scan of `events` for every story (no index covers it). The linker is the only writer
    # of the three columns that matter while it runs -- a new event is inserted by
    # `_create_event` and `last_activity_at` moves only in `_link` -- so the run keeps them in
    # memory and applies the same two writes there. The julianday values come from SQLite
    # itself (memoised), so the window test is the same double subtraction, bit for bit.

    def _jd(self, ts: str | None) -> float | None:
        if ts not in self._jd_memo:
            self._jd_memo[ts] = self.conn.execute("SELECT julianday(?)", (ts,)).fetchone()[0]
        return self._jd_memo[ts]

    def _load_event_window(self) -> None:
        self._jd_memo: dict = {}
        self._events_by_sg: dict[str, list[dict]] = defaultdict(list)
        for r in self.conn.execute(
                "SELECT id, supergroup, primary_family, last_activity_at FROM events "
                "WHERE superseded_by IS NULL ORDER BY id"):
            self._events_by_sg[r["supergroup"]].append(self._event_entry(
                r["id"], r["primary_family"], r["last_activity_at"]))
        self._event_entry_by_id = {e["id"]: e for v in self._events_by_sg.values() for e in v}

    def _event_entry(self, event_id: int, family: str | None, last_activity_at: str) -> dict:
        return {"id": event_id, "primary_family": family,
                "last_activity_at": last_activity_at, "_jd": self._jd(last_activity_at)}

    def _candidate_events(self, supergroup: str, first_seen_at: str) -> list[dict]:
        jd_now = self._jd(first_seen_at)
        if jd_now is None:
            return []
        gap = self.max_gap
        return [e for e in self._events_by_sg.get(supergroup, ())
                if e["_jd"] is not None and jd_now - e["_jd"] <= gap]

    def _link_stories(self, stories, report, cache_ent, cache_anc, own_txn: bool) -> None:
        for story in stories:
            if own_txn and report.stories_seen and report.stories_seen % self.COMMIT_EVERY == 0:
                self._flush_rejections()
                self.conn.execute("COMMIT")
                self.conn.execute("BEGIN IMMEDIATE")
            report.stories_seen += 1
            f = self.features(story)
            if not f.supergroup or len(f.entities) < self.min_shared:
                # No supergroup or no specific entity: nothing to gate on. Deliberately
                # left unlinked rather than guessed at -- but now RECORDED, so that
                # "gated out" is an inspectable population rather than a counter.
                self._record_rejection(
                    f.story_id, None,
                    "no_supergroup" if not f.supergroup else "no_specific_entity", None)
                report.stories_gated_out += 1
                continue
            now = _parse(f.first_seen_at)

            candidates = self._candidate_events(f.supergroup, f.first_seen_at)

            scored: list[Scored] = []
            for event in candidates:
                ents = cache_ent[event["id"]]
                shared = set(ents) & set(f.entities)
                if self._cannot_link and self._violates_cannot_link(f.story_id, event["id"]):
                    # A human said these articles are NOT the same event. That outranks any score,
                    # so the pair is refused before scoring rather than scored and declined.
                    report.cannot_link_blocks += 1
                    continue
                ok, clause = self._gate_verdict(shared)
                if not ok:
                    # Bounded by construction: `candidates` already applied the supergroup
                    # and recency window, and a pair with no shared entity at all is the
                    # cheapest and most numerous case, so it is recorded only when the
                    # configured limit allows.
                    if shared or self.record_empty_rejections:
                        self._record_rejection(f.story_id, event["id"], clause, shared)
                    continue
                scored.append(self.score(f, event, ents, cache_anc[event["id"]], now))
            scored.sort(key=lambda s: (-s.confidence, s.event_id))

            # story_event_links is M:N by design. Linking only to the single best event
            # was a 1:N implementation of an M:N model, and it showed: "Glass Wall Systems
            # IPO fully booked on day 1" scored 0.925 against the Glass Wall Systems IPO
            # event and was filed as a declined candidate because another event scored a
            # fraction higher. Every event clearing the threshold gets a link.
            # Multi-subject stories are held to a raised bar rather than excluded. Over-
            # merging is the unrecoverable direction, and a recurring series is precisely
            # the case where the ordinary threshold over-merges, so anything it does not
            # clear falls through to `candidate_links` with its confidence recorded and
            # stays reviewable. Eligibility is lowered; nothing is discarded.
            threshold = (self.multi_subject_threshold if f.multi_subject
                         else self.link_threshold)
            winners = [x for x in scored if x.confidence >= threshold]
            if winners:
                for w in winners:
                    self._link(f, w, report)
                event_id = winners[0].event_id
            else:
                event_id = self._create_event(f, report)

            if len(winners) > 1:
                # A story linking to several events is evidence those events may be one
                # event. Recorded, never acted on: merging is the unrecoverable error.
                self._note_merge_candidates(f, winners, report)

            linked_ids = {w.event_id for w in winners}
            for x in scored:
                if x.event_id in linked_ids:
                    continue
                early = f.state in self.early_states
                floor = self.early_floor if early else self.review_floor
                if x.confidence >= floor:
                    self._candidate(f, x, "early_state" if early else "score", report)
                    if early:
                        report.candidates_from_early_state += 1

            cache_ent[event_id].update(f.entities)
            cache_anc[event_id] |= f.anchors

    def _supervised_rebuild(self) -> None:
        maintenance.clear_event_layer(self.conn)

    # ------------------------------------------------------------- writing

    # ------------------------------------------------- human decisions as constraints

    def _story_articles(self, story_id: int) -> set[int]:
        if story_id not in self._article_of_story:
            self._article_of_story[story_id] = {
                r[0] for r in self.conn.execute(
                    "SELECT article_id FROM story_members WHERE story_id=?", (story_id,))}
        return self._article_of_story[story_id]

    def _event_articles(self, event_id: int) -> set[int]:
        return {r[0] for r in self.conn.execute(
            "SELECT m.article_id FROM story_event_links l JOIN story_members m "
            "ON m.story_id = l.story_id WHERE l.event_id=?", (event_id,))}

    def _violates_cannot_link(self, story_id: int, event_id: int) -> bool:
        sa, ea = self._story_articles(story_id), self._event_articles(event_id)
        if not sa or not ea:
            return False
        for x in sa:
            for y in ea:
                if (min(x, y), max(x, y)) in self._cannot_link:
                    return True
        return False

    def apply_must_links(self, report: "EventReport") -> None:
        """Force every must-link pair into one event, after the scoring pass.

        Done afterwards rather than during, because a must-link is an instruction about the OUTCOME
        and the scoring pass has no say in it. A must-link that would drag a cannot-link pair into
        the same event is a contradiction in the human input: it is RECORDED and skipped, never
        silently resolved, because choosing which verdict to honour would hide a real disagreement.
        """
        now = utcnow()
        for (a, b), decision_id in sorted(self._must_link.items()):
            sa = self.conn.execute(
                "SELECT story_id FROM story_members WHERE article_id=?", (a,)).fetchone()
            sb = self.conn.execute(
                "SELECT story_id FROM story_members WHERE article_id=?", (b,)).fetchone()
            if not sa or not sb:
                continue
            ea = self.conn.execute(
                "SELECT event_id FROM story_event_links WHERE story_id=? LIMIT 1",
                (sa[0],)).fetchone()
            eb = self.conn.execute(
                "SELECT event_id FROM story_event_links WHERE story_id=? LIMIT 1",
                (sb[0],)).fetchone()
            if not ea and not eb:
                continue
            target = (ea or eb)[0]
            if ea and eb and ea[0] == eb[0]:
                report.must_link_satisfied += 1
                continue

            # Would joining them put a cannot-link pair in one event?
            merged = self._event_articles(target) | self._story_articles(sa[0]) \
                | self._story_articles(sb[0])
            clash = None
            for x in sorted(merged):
                for y in sorted(merged):
                    if x < y and (x, y) in self._cannot_link:
                        clash = self._cannot_link[(x, y)]
                        break
                if clash:
                    break
            if clash is not None:
                self.conn.execute(
                    "INSERT INTO candidate_decision_conflicts"
                    "(must_link_id,blocked_by_id,detail,linker_version,detected_at) "
                    "VALUES (?,?,?,?,?)",
                    (decision_id, clash,
                     f"must-link ({a},{b}) would place a cannot-link pair in event {target}",
                     self.version, now))
                report.decision_conflicts += 1
                continue

            for story_id in {sa[0], sb[0]}:
                self.conn.execute(
                    "INSERT OR IGNORE INTO story_event_links(story_id,event_id,confidence,method,"
                    "components,anchors_present,linker_version,created_at,df_share_snapshot_id) "
                    "VALUES (?,?,?,?,?,?,?,?,?)",
                    (story_id, target, 1.0, "human_must_link", stable_json({}), 0,
                     self.version, now, self.df_share_snapshot_id))
            report.must_link_forced += 1

    # ------------------------------------------------------- df_share snapshots

    def _compute_df_share(self) -> tuple[dict[int, tuple[int, float]], int]:
        total = self.conn.execute(
            "SELECT COUNT(*) FROM articles WHERE revision_of IS NULL").fetchone()[0] or 1
        rows = self.conn.execute(
            "SELECT entity_id, COUNT(DISTINCT article_id) df FROM article_entities "
            "WHERE match_method='specific' GROUP BY entity_id").fetchall()
        return {r["entity_id"]: (r["df"], r["df"] / total) for r in rows}, total

    def _mint_df_share_snapshot(self) -> int:
        """Compute df_share from the current corpus and store it as the active snapshot."""
        values, total = self._compute_df_share()
        fingerprint = sha256_text(stable_json(
            {str(k): round_float(v[1]) for k, v in sorted(values.items())}))
        label = f"df-{self.version}-{total}-{fingerprint[:8]}"
        row = self.conn.execute(
            "SELECT id FROM df_share_snapshots WHERE label=?", (label,)).fetchone()
        if row is None:
            snapshot_id = self.conn.execute(
                "INSERT INTO df_share_snapshots(label,fingerprint,n_docs,n_entities,"
                "config_hash,created_at) VALUES (?,?,?,?,?,?)",
                (label, fingerprint, total, len(values),
                 self.cfg.section_hashes.get("linkage", ""), utcnow())).lastrowid
            self.conn.executemany(
                "INSERT INTO df_share_values(snapshot_id,entity_id,df,df_share) "
                "VALUES (?,?,?,?)",
                [(snapshot_id, e, d, sh) for e, (d, sh) in sorted(values.items())])
        else:
            snapshot_id = row["id"]
        self.conn.execute("UPDATE df_share_snapshots SET active=0")
        self.conn.execute("UPDATE df_share_snapshots SET active=1 WHERE id=?", (snapshot_id,))
        self.df_share = {e: sh for e, (_, sh) in values.items()}
        return snapshot_id

    def _load_df_share_snapshot(self) -> int:
        """Use the active snapshot; mint one only if none exists yet."""
        row = self.conn.execute(
            "SELECT id FROM df_share_snapshots WHERE active=1").fetchone()
        if row is None:
            return self._mint_df_share_snapshot()
        self.df_share = {
            r["entity_id"]: r["df_share"] for r in self.conn.execute(
                "SELECT entity_id, df_share FROM df_share_values WHERE snapshot_id=?",
                (row["id"],))}
        return row["id"]

    # ------------------------------------------------------- scheduled events

    # Which event families correspond to a scheduled announcement series. The mapping is
    # explicit rather than inferred: a family not listed here is treated as unscheduled, which
    # is the safe default -- wrongly calling an unscheduled event scheduled would suppress its
    # warning lead, discarding the one measurement the machinery exists to produce.
    # Calendar matching keys on SPECIFIC SIGNALS, not on an event family.
    #
    # Family alone could only ever match `fed`, because families are topics. `rbi` covers all RBI
    # news, so a window around six MPC dates would have wrongly marked roughly a fifth of RBI
    # events as scheduled and suppressed their warning lead -- a real leak reported as routine,
    # which is the dangerous direction. And India CPI/GDP had no family at all.
    #
    # Each rule instead requires an institution entity AND a topical signal AND proximity to a
    # published date. The conjunction is what makes it safe: an RBI story without policy-rate
    # vocabulary is not an MPC decision however close to an MPC date it falls.
    #
    # `window_hours` is per-series and deliberately tight for the conjunction rules (48h), wide
    # for `fed` (the configured default) where the family signal is already specific.
    CALENDAR_RULES: tuple[dict, ...] = (
        # `fed` family alone was NOT specific enough, and the hand-check caught it: 117 events
        # matched one FOMC date, including "Japan Nikkei falls as oil tops $100, BOJ rate hike
        # bets rise", chip stocks falling, and gold moving on Fed bets. Those are rate-
        # expectation stories, not the FOMC decision -- and marking them scheduled suppresses
        # their warning lead, which is the dangerous direction. This is the same defect the
        # `rbi` family was rejected for, so the same conjunction applies here.
        {"series": "fomc", "families": ("fed",),
         "entities": ("Federal Reserve",),
         "macro": (),
         "anchors": (r"\bFOMC\b", r"\bfederal\s+open\s+market\s+committee\b",
                     r"\bFed(?:eral\s+Reserve)?\s+(?:rate\s+)?decision\b",
                     r"\bFed\s+(?:raises?|raised|hikes?|hiked|cuts?|cut|holds?|held)\b",
                     r"\brate\s+decision\b", r"\bpolicy\s+(?:statement|meeting)\b"),
         "window_hours": 96.0},
        {"series": "rbi_mpc", "families": (),
         "entities": ("Reserve Bank of India",),
         "macro": (),
         # A policy-decision signal, not merely an RBI mention.
         "anchors": (r"\brepo\s+rate\b", r"\bpolicy\s+rate\b", r"\bMPC\b",
                     r"\bmonetary\s+policy\s+(?:statement|committee|review|decision)\b",
                     r"\bbi-?monthly\s+policy\b"),
         "window_hours": 48.0},
        {"series": "india_cpi", "families": (),
         "entities": ("Ministry of Statistics and Programme Implementation",),
         "macro": ("inflation",), "anchors": (), "window_hours": 48.0},
        {"series": "india_gdp", "families": (),
         "entities": ("Ministry of Statistics and Programme Implementation",),
         "macro": ("gdp",), "anchors": (), "window_hours": 48.0},
    )

    def _match_calendar(self, event_id: int, f: StoryFeatures,
                        report: EventReport) -> None:
        """Link an event to a calendar entry when a rule's conjunction is satisfied.

        Matched on proximity to a published date plus the signals the rule names, never on text
        similarity. The window is wide for `fed` because an event is seeded by its EARLIEST
        story, which for a scheduled announcement is a preview written days ahead -- precisely
        the case this exists to handle -- and tight for the conjunction rules, where the
        institution and topic signals already carry the specificity.
        """
        import re as _re
        story_ents = {self.entity_name.get(e) for e in f.entities}
        macro = self._macro_tags(f.story_id)
        text = f.title or ""
        for rule in self.CALENDAR_RULES:
            if rule["families"] and (f.family or "") not in rule["families"]:
                continue
            if rule["entities"] and not set(rule["entities"]) & story_ents:
                continue
            if rule["macro"] and not set(rule["macro"]) & macro:
                continue
            if rule["anchors"] and not any(
                    _re.search(p, self._story_text(f.story_id), _re.I)
                    for p in rule["anchors"]):
                continue
            window = rule["window_hours"] or self.calendar_window_hours
            entry = calendar.find_entry(self.conn, rule["series"], f.first_seen_at, window)
            if entry is None:
                continue
            self.conn.execute(
                "INSERT OR IGNORE INTO event_schedule_links(event_id,scheduled_id,match_method,"
                "matcher_version,created_at) VALUES (?,?,?,?,?)",
                (event_id, entry["id"], f"rule:{rule['series']}", calendar.VERSION, utcnow()))
            self.conn.execute(
                "UPDATE events SET t0_official_source='calendar', "
                "warning_lead_suppressed_reason=? WHERE id=?",
                ("scheduled event: lead time measures preview timing, not information leakage",
                 event_id))
            report.calendar_matched += 1
            return

    def _macro_tags(self, story_id: int) -> set[str]:
        return {r[0] for r in self.conn.execute(
            "SELECT DISTINCT t.tag FROM story_members m JOIN article_tags t "
            "ON t.article_id = m.article_id WHERE m.story_id=? AND t.tag_type='macro'",
            (story_id,))}

    def _story_text(self, story_id: int) -> str:
        if story_id in self._story_text_cache:
            return self._story_text_cache[story_id]
        rows = self.conn.execute(
            "SELECT a.title_raw, a.summary_raw FROM story_members m "
            "JOIN articles a ON a.id = m.article_id WHERE m.story_id=?", (story_id,)).fetchall()
        text = " ".join(f"{r[0]} {r[1] or ''}" for r in rows)
        self._story_text_cache[story_id] = text
        return text

    def _create_event(self, f: StoryFeatures, report: EventReport) -> int:
        key = "event-" + sha256_text(f"{f.supergroup}|{f.story_id}|{f.first_seen_at}")[:16]
        event_id = self.conn.execute(
            "INSERT INTO events(event_key,title,supergroup,primary_family,state,"
            "first_seen_at,first_seen_trust,first_seen_article_id,last_activity_at,"
            "linker_version,created_at) VALUES (?,?,?,?,?,?,?,?,?,?,?)",
            (key, f.title[:200], f.supergroup, f.family, f.state, f.first_seen_at,
             f.first_seen_trust, f.canonical_article_id, f.first_seen_at,
             self.version, utcnow())).lastrowid
        entry = self._event_entry(event_id, f.family, f.first_seen_at)
        self._events_by_sg[f.supergroup].append(entry)
        self._event_entry_by_id[event_id] = entry
        self.conn.execute(
            "INSERT INTO story_event_links(story_id,event_id,confidence,method,components,"
            "anchors_present,linker_version,created_at,df_share_snapshot_id) "
            "VALUES (?,?,?,?,?,?,?,?,?)",
            (f.story_id, event_id, 1.0, "seed", stable_json({}), 1 if f.anchors else 0,
             self.version, utcnow(), self.df_share_snapshot_id))
        self.conn.execute(
            "INSERT INTO event_state_transitions(event_id,from_state,to_state,at_utc,"
            "at_trust,triggering_article_id,triggering_story_id,rule_id,rule_version,"
            "created_at) VALUES (?,?,?,?,?,?,?,?,?,?)",
            (event_id, None, f.state, f.first_seen_at, f.first_seen_trust,
             f.canonical_article_id, f.story_id, "initial", self.state_version, utcnow()))
        report.events_created += 1
        report.links_written += 1
        report.transitions += 1
        self._match_calendar(event_id, f, report)
        report.by_supergroup[f.supergroup] = report.by_supergroup.get(f.supergroup, 0) + 1
        report.t0_trust[f.first_seen_trust] = report.t0_trust.get(f.first_seen_trust, 0) + 1
        return event_id

    def _link(self, f: StoryFeatures, s: Scored, report: EventReport) -> None:
        self.conn.execute(
            "INSERT OR IGNORE INTO story_event_links(story_id,event_id,confidence,method,"
            "components,anchors_present,linker_version,created_at,df_share_snapshot_id) "
            "VALUES (?,?,?,?,?,?,?,?,?)",
            (f.story_id, s.event_id, s.confidence, "scored", stable_json(s.components),
             1 if s.anchors_present else 0, self.version, utcnow(),
             self.df_share_snapshot_id))
        report.links_written += 1
        self.conn.execute(
            "UPDATE events SET last_activity_at=? WHERE id=? AND last_activity_at < ?",
            (f.first_seen_at, s.event_id, f.first_seen_at))
        entry = self._event_entry_by_id[s.event_id]
        if entry["last_activity_at"] < f.first_seen_at:
            entry["last_activity_at"] = f.first_seen_at
            entry["_jd"] = self._jd(f.first_seen_at)
        self._maybe_transition(f, s.event_id, report)

    def _note_merge_candidates(self, f: StoryFeatures, winners: list[Scored],
                               report: EventReport) -> None:
        """One story linking to several events suggests those events are the same event.

        Recorded as candidate_links between the story and each event, and counted --
        never executed as a merge. Wrongly merging two events is the unrecoverable error;
        an M:N link costs nothing and leaves the question open.
        """
        report.multi_event_stories += 1
        report.merge_hints += len(winners) - 1

    def _candidate(self, f: StoryFeatures, s: Scored, reason: str,
                   report: EventReport) -> None:
        self.conn.execute(
            "INSERT OR IGNORE INTO candidate_links(story_id,event_id,confidence,components,"
            "anchors_present,surfaced_reason,linker_version,created_at) "
            "VALUES (?,?,?,?,?,?,?,?)",
            (f.story_id, s.event_id, s.confidence, stable_json(s.components),
             1 if s.anchors_present else 0, reason, self.version, utcnow()))
        report.candidates_written += 1

    def _maybe_transition(self, f: StoryFeatures, event_id: int, report: EventReport) -> None:
        event = self.conn.execute("SELECT state FROM events WHERE id=?", (event_id,)).fetchone()
        current = event["state"]
        if f.state == current or f.state not in self.allowed.get(current, []):
            return
        self.conn.execute(
            "INSERT INTO event_state_transitions(event_id,from_state,to_state,at_utc,"
            "at_trust,triggering_article_id,triggering_story_id,rule_id,rule_version,"
            "created_at) VALUES (?,?,?,?,?,?,?,?,?,?)",
            (event_id, current, f.state, f.first_seen_at, f.first_seen_trust,
             f.canonical_article_id, f.story_id, f"rule:{f.state}", self.state_version,
             utcnow()))
        self.conn.execute("UPDATE events SET state=? WHERE id=?", (f.state, event_id))
        report.transitions += 1
