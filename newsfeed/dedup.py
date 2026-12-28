"""The STORY layer: three deduplication passes.

A story is N articles reporting the same publication event, linked by textual
near-duplication inside a window of hours at a high threshold. This is deduplication and
nothing else -- the metric here is deliberately never reused by the EVENT layer.

Three passes, cheapest and most precise first:

  1. Canonical URL. Two sources carrying the identical link are the same article.
  2. Normalised title hash. Catches syndicated reprints with identical headlines.
  3. MinHash Jaccard over word shingles, above a configured threshold, inside the window.

Everything is seeded and sorted so a re-run over the same corpus produces byte-identical
output: the MinHash seed comes from config, articles are processed in (published_at, id)
order, and candidate lists are sorted before selection.
"""

from __future__ import annotations

import heapq
import re
import sqlite3
from dataclasses import dataclass, field
from datetime import datetime, timedelta, timezone

from . import maintenance, normalize, publishers, similarity
from .db import utcnow
from .determinism import round_float, sha256_text

TS = "%Y-%m-%dT%H:%M:%S.%f"


_TAG_RE = re.compile(r"<[^>]+>")
_WORD_RE = re.compile(r"\w+")


def story_text(row) -> tuple[str, str | None]:
    """(title, summary) as the similarity metric should see them.

    Unchanged for every article except an aggregator item with a recorded <source>. Google News
    titles it "Headline - The Economic Times" and its summary is a link to news.google.com plus
    the outlet's name. Left in, the outlet suffix and the unseen base64 link token (maximum idf)
    pull the copy away from the original it duplicates. Suffix and echo-only summary go; nothing
    stored changes.
    """
    title, summary = row["title_raw"] or "", row["summary_raw"]
    source_title = row["source_title"] if "source_title" in row.keys() else None
    if not source_title:
        return title, summary
    suffix = " - " + source_title
    if title.endswith(suffix):
        title = title[: -len(suffix)].rstrip()
    if summary is not None:
        residual = _TAG_RE.sub(" ", summary).replace("&nbsp;", " ")
        echo = {w.lower() for w in _WORD_RE.findall(f"{title} {source_title}")}
        if not {w.lower() for w in _WORD_RE.findall(residual)} - echo:
            summary = None
    return title, summary


def _parse(ts: str) -> datetime:
    return datetime.strptime(ts.rstrip("Z"), TS).replace(tzinfo=timezone.utc)


@dataclass
class Candidate:
    article_id: int
    similarity: float
    title_jaccard: float
    full_jaccard: float
    method: str
    same_source: bool
    hours_apart: float


@dataclass
class DedupReport:
    articles_seen: int = 0
    articles_clustered: int = 0
    revisions_skipped: int = 0
    stories_created: int = 0
    members_added: int = 0
    by_method: dict[str, int] = field(default_factory=dict)
    metric: str = ""
    idf_fingerprint: str = ""
    idf_snapshot_id: int | None = None
    wire_copy_flagged: int = 0
    idf_reused: bool = False
    near_misses: int = 0
    span_capped: int = 0
    canonical_revisions: int = 0

    @property
    def collapse_rate(self) -> float:
        """Fraction of articles that folded into an existing story rather than opening one."""
        if not self.articles_clustered:
            return 0.0
        return 1.0 - (self.stories_created / self.articles_clustered)


class Deduper:
    def __init__(self, cfg, conn: sqlite3.Connection) -> None:
        self.cfg = cfg
        self.conn = conn
        self.version = cfg.version_of("dedup")
        self.threshold = float(cfg.get("dedup.near_dup_threshold"))
        self.margin = float(cfg.get("dedup.near_miss_margin"))
        self.window = timedelta(hours=float(cfg.get("dedup.window_hours")))
        self.max_span = timedelta(hours=float(cfg.get("dedup.max_story_span_hours")))
        self.metric = similarity.build(cfg)
        self.snapshot_id: int | None = None
        self.wire_threshold = float(cfg.get("dedup.wire_copy_threshold"))
        # A shared specific entity is necessary but NOT sufficient evidence that two
        # articles are the same story -- two different pieces about PVR INOX on one day
        # share the entity and are different stories. So this lowers the bar, it does not
        # bypass it. Left null until a labelled sample says where the bar should sit;
        # a time-spread proxy was tried and does not discriminate (2-4h median either way).
        assisted = cfg.get("dedup.entity_assisted_threshold", None)
        self.entity_assisted = float(assisted) if assisted is not None else None
        self._entities_of: dict[int, set[int]] = {}
        self._publisher_of: dict[int, int] = {}
        self.cross_source_only = bool(cfg.get("dedup.cross_source_only"))
        self.trust_rank = dict(cfg.get("dedup.trust_rank"))
        self.syndication_sources = {
            r[0] for r in conn.execute(
                "SELECT id FROM sources WHERE stamp_discipline='syndication'")}
        self.stopwords = frozenset(cfg.get("dedup.stopwords"))

        # in-window state, rebuilt per run
        self._vec: dict[int, object] = {}
        self._rows: dict[int, sqlite3.Row] = {}
        self._story_of: dict[int, int] = {}
        self._index: dict[str, set[int]] = {}      # term -> article ids, for candidates
        # Performance indexes over the same window; they never decide anything the dicts above
        # did not already decide. Parsed timestamps are cached (strptime dominated the run),
        # eviction pops a min-heap instead of scanning the whole window, and passes 1-2 look up
        # a hash bucket instead of scanning every row.
        self._ts: dict[int, datetime] = {}
        self._heap: list[tuple[datetime, int]] = []
        self._by_url: dict[object, set[int]] = {}
        self._by_title: dict[object, set[int]] = {}
        self._vec_memo: tuple[int, object, object] | None = None

    # ------------------------------------------------------------ similarity

    def vectorise(self, row: sqlite3.Row):
        memo = self._vec_memo
        if memo is not None and memo[0] == row["id"] and memo[2] is row:
            return memo[1]
        vec = self.metric.vectorise(*story_text(row))
        self._vec_memo = (row["id"], vec, row)
        return vec

    # ---------------------------------------------------------- canonical rule

    def _t0_trust(self, row: sqlite3.Row) -> str:
        """Trust level to record for t0, which is NOT always the article's own trust.

        A syndication-stamped source (see migration 018) sets published_at at the moment it
        pushes the item to the feed rather than when the article was published, so the value
        is sometimes later than our own first sight of it and carries almost no information
        beyond fetched_at. It is still feed-supplied and plausible to within minutes, so the
        ARTICLE keeps `trusted` -- but t0 is the reference for every future abnormal-return
        window, and it must not claim `trusted` for a timestamp that was never corroborated
        against fetch time. Demoted to `inferred`, which is what it is: a value we believe
        approximately, not a publication time we can stand behind.
        """
        trust = row["published_at_trust"]
        if trust == "trusted" and row["source_id"] in self.syndication_sources:
            return "inferred"
        return trust

    def _would_overrun_span(self, story_id: int, row: sqlite3.Row) -> bool:
        """True if admitting this article would stretch the story past its maximum span."""
        bounds = self.conn.execute(
            # v_article_published, not articles: the interpreted timestamp under the current
            # parser version, falling back to the stored column where no reinterpretation exists.
            "SELECT MIN(v.published_at) lo, MAX(v.published_at) hi FROM story_members m "
            "JOIN v_article_published v ON v.article_id = m.article_id WHERE m.story_id = ?",
            (story_id,)).fetchone()
        if bounds is None or bounds["lo"] is None:
            return False
        published = _parse(row["published_at"])
        lo, hi = _parse(bounds["lo"]), _parse(bounds["hi"])
        return (max(hi, published) - min(lo, published)) > self.max_span

    def canonical_key(self, row: sqlite3.Row) -> tuple:
        """Sort key for choosing which article supplies a story's first_seen_at.

        Trust ranks above time. An untrusted timestamp is, by definition, not evidence
        about when something was published, so letting it win on earliness would mean
        setting t0 from a value we have already decided not to believe. A confidently
        wrong t0 is worse than a slightly late one -- it corrupts every abnormal-return
        window computed against it, silently and unrecoverably, whereas lateness is a
        bounded and visible error.
        """
        return (-self.trust_rank[row["published_at_trust"]], row["published_at"], row["id"])

    # ------------------------------------------------------------------ run

    def run(self, *, rebuild: bool = False, repin: bool = False,
            label: str | None = None) -> DedupReport:
        report = DedupReport()
        if rebuild:
            # The EVENT layer is derived from stories and references them through
            # story_event_links and event_state_transitions.triggering_story_id, so it
            # must be cleared first or the story deletes violate foreign keys. Rebuilding
            # stories invalidates events anyway; `events link --rebuild` recomputes them.
            maintenance.clear_event_layer(self.conn)
            self.conn.execute("DELETE FROM story_canonical_revisions")
            self.conn.execute("DELETE FROM story_members")
            self.conn.execute("DELETE FROM stories")
            self.conn.execute("DELETE FROM dedup_near_misses WHERE dedup_version=?",
                              (self.version,))

        # Semantic identity comes from the derived tier at the active normaliser
        # version, never from the immutable article row.
        norm_version = self.cfg.version_of("normalisation")
        publishers.ensure(self.conn, self.cfg)
        if self.entity_assisted is not None:
            floor = float(self.cfg.get("linkage.entity_idf_floor"))
            for r in self.conn.execute(
                "SELECT ae.article_id, ae.entity_id FROM article_entities ae "
                "JOIN entities e ON e.id = ae.entity_id "
                "WHERE ae.match_method='specific' AND COALESCE(e.idf, 9) >= ?", (floor,)
            ):
                self._entities_of.setdefault(r["article_id"], set()).add(r["entity_id"])
        # Per ARTICLE, not per source: an aggregator's items carry their own outlet (033).
        self._publisher_of = {r["article_id"]: r["publisher_id"] for r in
                              self.conn.execute("SELECT article_id, publisher_id "
                                                "FROM v_article_publisher")}

        rows = self.conn.execute(
            # a.* first, then v.* overrides published_at / trust / flags with the interpreted
            # values. Reading articles.published_at here would mean a parser correction fixed the
            # stored interpretation and changed nothing the STORY layer actually used -- and story
            # ordering, span limits and t0 selection all come off this one query.
            "SELECT a.*, v.published_at AS published_at, "
            "v.published_at_trust AS published_at_trust, "
            "v.published_at_flags AS published_at_flags, "
            "v.t0_uncertainty_sec AS t0_uncertainty_sec, "
            "v.timestamp_parser_version AS timestamp_parser_version, "
            "s.tier, sem.url_hash, sem.title_hash, sem.content_hash, "
            "sem.language, vp.source_title FROM articles a "
            "JOIN v_article_published v ON v.article_id = a.id "
            "JOIN v_article_publisher vp ON vp.article_id = a.id "
            "JOIN sources s ON s.id=a.source_id "
            "JOIN article_semantics sem ON sem.article_id=a.id "
            "AND sem.normaliser_version=? ORDER BY v.published_at, a.id",
            (norm_version,),
        ).fetchall()
        if not rows:
            raise RuntimeError(
                f"no article_semantics rows at normaliser version {norm_version!r}; "
                "run `newsfeed reprocess --stage semantics` first"
            )

        # Corpus statistics for the metric (IDF). Fitted over non-revision articles in a
        # fixed order so a reprocess of the same corpus reproduces the same weights; the
        # fingerprint is reported so a changed corpus is visible rather than silent.
        pinned = similarity.active_snapshot(self.conn)
        if pinned is not None and not repin and similarity.load_snapshot(
                self.conn, self.metric, pinned):
            self.snapshot_id = pinned
            report.idf_reused = True
        else:
            self.metric.fit([story_text(r) for r in rows if r["revision_of"] is None])
            self.snapshot_id = similarity.save_snapshot(
                self.conn, self.metric, self.cfg,
                label or f"idf-{utcnow()[:19]}-n{sum(1 for r in rows if r['revision_of'] is None)}")
            report.idf_reused = False
        report.metric = self.metric.name
        report.idf_snapshot_id = self.snapshot_id
        report.idf_fingerprint = getattr(self.metric, "fingerprint", "-")

        for row in rows:
            report.articles_seen += 1
            if row["revision_of"] is not None:
                report.revisions_skipped += 1
                continue
            if self.conn.execute("SELECT 1 FROM story_members WHERE article_id=?",
                                 (row["id"],)).fetchone():
                self._admit(row)                    # already clustered; keep the index warm
                continue
            report.articles_clustered += 1
            self._process(row, report)
        return report

    def _evict(self, now: datetime) -> None:
        """Drop anything outside the comparison window. Dedup is an hours-scale question."""
        cutoff = now - self.window
        heap = self._heap
        while heap and heap[0][0] < cutoff:
            _, article_id = heapq.heappop(heap)
            gone = self._rows.pop(article_id, None)
            self._ts.pop(article_id, None)
            if gone is not None:
                for index, key in ((self._by_url, gone["url_hash"]),
                                   (self._by_title, gone["title_hash"])):
                    ids = index.get(key)
                    if ids is not None:
                        ids.discard(article_id)
                        if not ids:
                            del index[key]
            vec = self._vec.pop(article_id, None)
            self._story_of.pop(article_id, None)
            if vec is not None:
                for term in self.metric.index_terms(vec):
                    bucket = self._index.get(term)
                    if bucket:
                        bucket.discard(article_id)
                        if not bucket:
                            self._index.pop(term, None)

    def _admit(self, row: sqlite3.Row) -> None:
        """Add an article to the in-window index."""
        self._evict(_parse(row["published_at"]))
        if row["id"] in self._rows:
            return
        vec = self.vectorise(row)
        self._rows[row["id"]] = row
        self._vec[row["id"]] = vec
        ts = _parse(row["published_at"])
        self._ts[row["id"]] = ts
        heapq.heappush(self._heap, (ts, row["id"]))
        self._by_url.setdefault(row["url_hash"], set()).add(row["id"])
        self._by_title.setdefault(row["title_hash"], set()).add(row["id"])
        member = self.conn.execute(
            "SELECT story_id FROM story_members WHERE article_id=?", (row["id"],)).fetchone()
        if member:
            self._story_of[row["id"]] = member["story_id"]
        for term in self.metric.index_terms(vec):
            self._index.setdefault(term, set()).add(row["id"])

    def _process(self, row: sqlite3.Row, report: DedupReport) -> None:
        self._evict(_parse(row["published_at"]))
        best, near = self._match(row)

        for candidate in near:
            self.conn.execute(
                "INSERT OR IGNORE INTO dedup_near_misses(article_id,candidate_id,similarity,"
                "title_jaccard,full_jaccard,threshold,same_source,hours_apart,dedup_version,"
                "detected_at,idf_snapshot_id) VALUES (?,?,?,?,?,?,?,?,?,?,?)",
                (row["id"], candidate.article_id, candidate.similarity,
                 candidate.title_jaccard, candidate.full_jaccard, self.threshold,
                 1 if candidate.same_source else 0, candidate.hours_apart,
                 self.version, utcnow(), self.snapshot_id),
            )
            report.near_misses += 1

        if best is None:
            self._create_story(row, report)
        else:
            story_id = self._story_of.get(best.article_id)
            if story_id is None:
                self._create_story(row, report)
            elif self._would_overrun_span(story_id, row):
                # The pairwise window bounds each link, not the story's total span, and
                # single linkage chains: a daily series near-duplicates the next day's
                # edition, that one the day after, and the story walks forward indefinitely.
                # Story 522 reached 13 members spanning seven days of "Rupee falls N paise"
                # reports, which is what produced every one of the five EVENT false
                # positives in the week-38 grade -- they were dedup merges, not event links.
                #
                # A STORY is N articles reporting ONE publication event. A span of days
                # contradicts that regardless of how high each pairwise similarity was, so
                # the article seeds its own story instead. The near-miss row is still
                # written above, so the relationship stays visible and reviewable.
                report.span_capped += 1
                self._create_story(row, report)
            else:
                self._add_member(story_id, row, best, report)
        self._admit(row)

    def _match(self, row: sqlite3.Row) -> tuple[Candidate | None, list[Candidate]]:
        """Three passes. Returns the winning candidate and the near-miss list."""
        vec = self.vectorise(row)
        published = _parse(row["published_at"])

        # Pass 1 -- identical canonical URL from any source.
        hits = self._by_url.get(row["url_hash"])
        if hits:
            other_id = min(hits)
            other = self._rows[other_id]
            return Candidate(other_id, 1.0, 1.0, 1.0, "url",
                             other["source_id"] == row["source_id"],
                             abs((published - self._ts[other_id]).total_seconds()) / 3600.0), []

        # Pass 2 -- identical normalised title hash.
        hits = self._by_title.get(row["title_hash"])
        if hits:
            other_id = min(hits)
            other = self._rows[other_id]
            s = self.metric.score(vec, self._vec[other_id])
            return Candidate(other_id, 1.0, s.title_component, s.full_component, "title_hash",
                             other["source_id"] == row["source_id"],
                             abs((published - self._ts[other_id]).total_seconds()) / 3600.0), []

        # Pass 3 -- MinHash near-duplicate. LSH narrows, exact signature comparison decides.
        candidates: set[int] = set()
        for term in self.metric.index_terms(vec):
            candidates |= self._index.get(term, set())

        scored: list[Candidate] = []
        for other_id in sorted(candidates):
            if other_id == row["id"] or other_id not in self._rows:
                continue
            other = self._rows[other_id]
            # Same feed AND same outlet. For every ordinary feed the publisher is fixed by the
            # feed, so this is the old test exactly; for an aggregator (033) the Mint and BS
            # copies of one story arrive through one feed and are two outlets, not one.
            same_source = (other["source_id"] == row["source_id"]
                           and self._publisher_of.get(other_id) == self._publisher_of.get(row["id"]))
            # Pass 3 is cross-source only. Measured on this corpus, the same-source
            # near-duplicates are NOT the same story: RBI publishes near-identical
            # circulars differing in one word ("Urban" vs "Rural" co-operative banks) and
            # SEBI publishes templated recovery orders. Those score 0.96 on any
            # bag-of-words metric, above every genuine cross-source pair, so no threshold
            # can separate them. A publisher does not report the same story twice -- when
            # it edits, that arrives at the same URL and is handled as a revision -- so
            # excluding same-source pairs removes the entire false-positive class at the
            # cost of the cheap error (failing to merge), never the expensive one.
            if self.cross_source_only and same_source:
                continue
            s = self.metric.score(vec, self._vec[other_id])
            scored.append(Candidate(
                other_id, s.similarity, s.title_component, s.full_component, "near_dup",
                same_source,
                round_float(abs((published - self._ts[other_id]).total_seconds()) / 3600.0),
            ))

        scored.sort(key=lambda c: (-c.similarity, c.article_id))
        winners = [c for c in scored if c.similarity >= self.threshold]
        if not winners and self.entity_assisted is not None:
            mine = self._entities_of.get(row["id"], set())
            if mine:
                winners = [c for c in scored
                           if c.similarity >= self.entity_assisted
                           and mine & self._entities_of.get(c.article_id, set())]
        near = [c for c in scored
                if self.threshold - self.margin <= c.similarity < self.threshold]
        return (winners[0] if winners else None), near

    # -------------------------------------------------------------- writing

    def _create_story(self, row: sqlite3.Row, report: DedupReport) -> None:
        # Keyed on the seeding article id, not on (source, content_hash). Two different
        # filings from one source can share normalised text -- NSE and BSE corporate
        # announcements do it constantly ("Disclosure under Regulation 30") -- and at
        # 18,190 articles that collision finally fired. The article id is unique by
        # construction and stable across a reprocess, so the key stays deterministic.
        key = "story-" + sha256_text(
            f"{row['source_id']}|{row['content_hash']}|{row['id']}")[:16]
        story_id = self.conn.execute(
            "INSERT INTO stories(story_key,canonical_article_id,first_seen_at,"
            "first_seen_trust,first_seen_source_id,corroboration_feeds,"
            "corroboration_publishers,member_count,last_activity_at,dedup_version,"
            "created_at) VALUES (?,?,?,?,?,?,?,?,?,?,?)",
            (key, row["id"], row["published_at"], self._t0_trust(row),
             row["source_id"], 1, 1, 1, row["published_at"], self.version, utcnow()),
        ).lastrowid
        self.conn.execute(
            "INSERT INTO story_members(story_id,article_id,match_method,similarity,"
            "dedup_version,added_at) VALUES (?,?,?,?,?,?)",
            (story_id, row["id"], "seed", 1.0, self.version, utcnow()),
        )
        self._story_of[row["id"]] = story_id
        report.stories_created += 1
        report.members_added += 1
        report.by_method["seed"] = report.by_method.get("seed", 0) + 1

    def _add_member(self, story_id: int, row: sqlite3.Row,
                    match: Candidate, report: DedupReport) -> None:
        self.conn.execute(
            "INSERT INTO story_members(story_id,article_id,match_method,similarity,"
            "dedup_version,added_at,idf_snapshot_id) VALUES (?,?,?,?,?,?,?)",
            (story_id, row["id"], match.method, match.similarity, self.version, utcnow(),
             self.snapshot_id),
        )
        self.conn.execute(
            "UPDATE stories SET last_activity_at=? WHERE id=? AND last_activity_at < ?",
            (row["published_at"], story_id, row["published_at"]),
        )
        self._story_of[row["id"]] = story_id
        report.members_added += 1
        report.by_method[match.method] = report.by_method.get(match.method, 0) + 1

        # Item 2: independent reporting of one event does not produce near-identical
        # prose. A cross-PUBLISHER member this similar is one agency's copy running under
        # a second masthead -- recorded now, scoring decision deferred.
        existing_pubs = {
            r["publisher_id"] for r in self.conn.execute(
                "SELECT DISTINCT p.publisher_id FROM story_members m "
                "JOIN v_article_publisher p ON p.article_id=m.article_id "
                "WHERE m.story_id=? AND m.article_id<>?", (story_id, row["id"]))
        }
        this_pub = self._publisher_of.get(row["id"])
        if (match.similarity >= self.wire_threshold
                and existing_pubs - {this_pub}):
            self.conn.execute(
                "UPDATE stories SET wire_copy_suspected=1, "
                "wire_copy_max_similarity=MAX(COALESCE(wire_copy_max_similarity,0),?) "
                "WHERE id=?", (match.similarity, story_id))
            report.wire_copy_flagged += 1

        # Would this newcomer have won the canonical slot? first_seen_* is write-once, so
        # the correction is filed rather than applied. v_story_t0_corrected surfaces it.
        story = self.conn.execute("SELECT * FROM stories WHERE id=?", (story_id,)).fetchone()
        current = self.conn.execute(
            "SELECT * FROM articles WHERE id=?", (story["canonical_article_id"],)).fetchone()
        if self.canonical_key(row) < self.canonical_key(current):
            self.conn.execute(
                "INSERT INTO story_canonical_revisions(story_id,current_first_seen_at,"
                "current_first_seen_trust,proposed_first_seen_at,proposed_trust,"
                "proposed_article_id,reason,detected_at) VALUES (?,?,?,?,?,?,?,?)",
                (story_id, story["first_seen_at"], story["first_seen_trust"],
                 row["published_at"], row["published_at_trust"], row["id"],
                 "later arrival outranks the canonical article on (trust, then time)",
                 utcnow()),
            )
            report.canonical_revisions += 1
