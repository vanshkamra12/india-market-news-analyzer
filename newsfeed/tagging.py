"""Rule-based, deterministic multi-label tagging.

Every rule lives in config.yaml, so the taxonomy can be edited without touching code, and
the stored tag records which tagger version produced it. No model, no inference, nothing
that could return a different answer on a second run over the same text.

There are two distinct kinds of negative rule, and conflating them was a real bug.

`exclude` is a MASK. The excluded phrase contains the keyword that would misfire, so the
phrase is blanked out of the text before matching: "bank" inside "west bank" is simply not
present at that position. Subtracting a penalty instead would let a long article about the
West Bank still cross the threshold on repetition.

`veto` is a DOCUMENT-LEVEL SUPPRESSOR. The phrase says what kind of document this is, and
the keyword that misfires appears somewhere else entirely. A SEBI enforcement notice
containing "certificate of completion" names "Sadhna Broadcast Limited" as the security
involved; masking that phrase does nothing, because the word driving the media tag is
elsewhere in the title. Grading showed every mask-based fix of this shape failing while
every keyword addition worked, which is what surfaced the distinction.
"""

from __future__ import annotations

import re
import sqlite3
from dataclasses import dataclass

from . import normalize
from .db import utcnow
from .determinism import round_float, sorted_json

TAG_TYPES = ("sector", "macro", "event_family")


@dataclass(frozen=True)
class Tag:
    tag: str
    tag_type: str
    score: float
    matched: tuple[str, ...]


class Tagger:
    def __init__(self, cfg) -> None:
        self.cfg = cfg
        self.version = cfg.version_of("taxonomy")
        weights = cfg.get("taxonomy.match_weights")
        self.w_title = float(weights["title"])
        self.w_summary = float(weights["summary"])
        self.w_body = float(weights["body"])
        self.min_score = float(cfg.get("taxonomy.min_tag_score"))
        by_type = cfg.get("taxonomy.min_tag_score_by_type", {}) or {}
        self.min_score_by_type = {k: float(v) for k, v in by_type.items()}

        self.rules: list[tuple[str, str, list[str], list[re.Pattern], list[str], list[str]]] = []
        for tag_type, section in (("sector", "sectors"), ("macro", "macro"),
                                  ("event_family", "event_families")):
            for tag, spec in sorted(cfg.get(f"taxonomy.{section}").items()):
                self.rules.append((
                    tag, tag_type,
                    sorted({k.lower() for k in (spec.get("keywords") or [])}),
                    [re.compile(p, re.I) for p in (spec.get("regex") or [])],
                    sorted({e.lower() for e in (spec.get("exclude") or [])}, key=len, reverse=True),
                    sorted({v.lower() for v in (spec.get("veto") or [])}),
                ))

    @staticmethod
    def _mask(text: str, exclusions: list[str]) -> str:
        """Blank out every excluded phrase so its words cannot be matched at all."""
        for phrase in exclusions:
            if phrase in text:
                text = text.replace(phrase, " " * len(phrase))
        return text

    def _field_hits(self, text: str, raw: str, keywords, patterns, exclusions):
        """Weighted hit count for one field. Keywords match normalised text; regex
        matches the raw text, because company patterns rely on original casing."""
        if not text and not raw:
            return 0, ()
        masked = self._mask(text, exclusions)
        # Regex matches the raw text to keep original casing and characters that
        # normalisation removes ("L&T", "USD/INR"), but markup must go first: RBI embeds
        # raw HTML in its <description>, and matching against it made attribute names
        # like border="0" look like content.
        raw_masked = self._mask(normalize.strip_html(raw).lower(), exclusions)
        found: set[str] = set()
        hits = 0
        for keyword in keywords:
            if keyword in masked:
                hits += 1
                found.add(keyword)
        for pattern in patterns:
            match = pattern.search(raw_masked)
            if match:
                hits += 1
                found.add(match.group(0).strip().lower())
        return hits, tuple(sorted(found))

    def tag(self, title: str, summary: str | None = None, body: str | None = None) -> list[Tag]:
        n_title = normalize.normalize_text(title or "")
        n_summary = normalize.normalize_text(summary or "")
        n_body = normalize.normalize_text(body or "")

        out: list[Tag] = []
        for tag, tag_type, keywords, patterns, exclusions, vetoes in self.rules:
            # A veto phrase anywhere in the document suppresses the tag outright.
            if vetoes and any(v in n_title or v in n_summary or v in n_body for v in vetoes):
                continue
            score = 0.0
            matched: set[str] = set()
            for text, raw, weight in ((n_title, title or "", self.w_title),
                                      (n_summary, summary or "", self.w_summary),
                                      (n_body, body or "", self.w_body)):
                hits, found = self._field_hits(text, raw, keywords, patterns, exclusions)
                if hits:
                    score += hits * weight
                    matched.update(found)
            if score >= self.min_score_by_type.get(tag_type, self.min_score):
                out.append(Tag(tag, tag_type, round_float(score), tuple(sorted(matched))))
        # Deterministic order: strongest first, then alphabetical.
        return sorted(out, key=lambda t: (-t.score, t.tag_type, t.tag))

    def store(self, conn: sqlite3.Connection, article_id: int, tags: list[Tag],
              derivation: str = "keyword") -> None:
        conn.executemany(
            "INSERT OR REPLACE INTO article_tags(article_id,tag,tag_type,score,"
            "matched_terms,tagger_version,derivation) VALUES (?,?,?,?,?,?,?)",
            [(article_id, t.tag, t.tag_type, t.score, sorted_json(t.matched),
              self.version, derivation) for t in tags],
        )


def company_sector_tags(matcher, sector_of: dict[int, str], title: str,
                        summary: str | None, body: str | None, cfg,
                        multi_subject: bool = False) -> list[Tag]:
    """Sector tags derived from which companies an article actually names.

    An entity match is NOT a sector claim. A story mentioning HDFC Bank in passing is not
    a banking story, so each match is weighted by where it appears -- title counts for
    more than summary, summary more than body -- exactly as keyword matches are. A company
    named only once deep in a document contributes far less than one in the headline.
    """
    weights = cfg.get("taxonomy.match_weights")
    scale = float(cfg.get("entities.company_sector_weight"))
    floor = float(cfg.get("taxonomy.min_tag_score_by_type", {}).get(
        "sector", cfg.get("taxonomy.min_tag_score")))

    # A roundup naming many companies ("Stocks to Watch", "Top gainers and losers") is not
    # a story about any one of their sectors. Prominence weighting cannot help here -- the
    # tickers ARE the headline -- so the whole company-derived path is suppressed.
    #
    # The company-count ceiling below is kept but is no longer the primary test. Grading
    # showed it never fired on the articles it was written for: the round-ups in the sample
    # resolved only two or three entities each, because most of the tickers they name are
    # absent from the entity table. `multi_subject` catches them by headline shape instead
    # (see newsfeed/subjects.py) and accounts for 14 of the 34 measured failures.
    if multi_subject:
        return []
    distinct = {h.entity_id for h in matcher.match(f"{title} {summary or ''}")}
    if len(distinct) > int(cfg.get("entities.roundup_company_ceiling")):
        return []

    totals: dict[str, float] = {}
    evidence: dict[str, set[str]] = {}
    for text, weight in ((title, float(weights["title"])),
                         (summary or "", float(weights["summary"])),
                         (body or "", float(weights["body"]))):
        if not text:
            continue
        for hit in matcher.match(text):
            sector = sector_of.get(hit.entity_id)
            if not sector:
                continue
            totals[sector] = totals.get(sector, 0.0) + weight * scale
            evidence.setdefault(sector, set()).add(hit.alias)

    return [Tag(sector, "sector", round_float(score), tuple(sorted(evidence[sector])))
            for sector, score in sorted(totals.items()) if score >= floor]


def reprocess(conn: sqlite3.Connection, cfg, *, limit: int | None = None) -> dict:
    """Tag every article from stored text. No network. Body text is used where we have
    it, which matters for PIB: its feed entries are headline-only."""
    tagger = Tagger(cfg)
    extractor = cfg.get("documents.extractor_version")
    run_id = conn.execute(
        "INSERT INTO processing_runs(kind,version,config_hash,started_at) VALUES (?,?,?,?)",
        ("tag", tagger.version, cfg.section_hashes.get("taxonomy", ""), utcnow()),
    ).lastrowid

    sql = ("SELECT a.id, a.title_raw, a.summary_raw, b.body_text, "
           "COALESCE(sj.multi_subject, 0) AS multi_subject FROM articles a "
           "LEFT JOIN article_body_text b ON b.article_id = a.id "
           "AND b.extractor_version = ? "
           "LEFT JOIN article_subjects sj ON sj.article_id = a.id "
           "WHERE a.revision_of IS NULL ORDER BY a.id")
    params: tuple = (extractor,)
    if limit:
        sql += " LIMIT ?"
        params = (extractor, limit)

    from .entities import EntityMatcher
    matcher = EntityMatcher(cfg, conn)
    sector_of = {r["id"]: r["sector"] for r in conn.execute(
        "SELECT id, sector FROM entities WHERE sector IS NOT NULL")}

    tagged = untagged = total_tags = company_tags = 0
    rows = conn.execute(sql, params).fetchall()

    # Reprocessing must be able to REMOVE a tag, not only add or overwrite one.
    #
    # store() is INSERT OR REPLACE, so until now a tag that a re-run no longer produces
    # survived indefinitely: every exclusion, every veto and every suppression was additive
    # in effect, and the only way a wrong tag ever left the database was a full rebuild.
    # The multi-subject suppression exposed it -- 160 company-derived tags stayed on flagged
    # articles that now correctly generate none. The same silence would have muted any
    # precision fix measured against an existing corpus.
    #
    # Deleting exactly the rows about to be recomputed keeps the operation idempotent and
    # scoped: an article the query did not select keeps its tags untouched.
    ids = [r["id"] for r in rows]
    for start in range(0, len(ids), 500):
        chunk = ids[start:start + 500]
        conn.execute(
            f"DELETE FROM article_tags WHERE article_id IN ({','.join('?' * len(chunk))})",
            chunk)

    for row in rows:
        tags = tagger.tag(row["title_raw"], row["summary_raw"], row["body_text"])
        if tags:
            tagger.store(conn, row["id"], tags, "keyword")
            total_tags += len(tags)
        derived = company_sector_tags(matcher, sector_of, row["title_raw"],
                                      row["summary_raw"], row["body_text"], cfg,
                                      multi_subject=bool(row["multi_subject"]))
        # Only add a company-derived tag where the keyword path produced nothing for that
        # sector, so the two mechanisms stay separable in the stored data.
        existing = {t.tag for t in tags if t.tag_type == "sector"}
        derived = [d for d in derived if d.tag not in existing]
        if derived:
            tagger.store(conn, row["id"], derived, "company")
            company_tags += len(derived)
        if tags or derived:
            tagged += 1
        else:
            untagged += 1
    conn.execute("UPDATE processing_runs SET finished_at=?, subject_count=? WHERE run_id=?",
                 (utcnow(), tagged + untagged, run_id))
    return {"tagger_version": tagger.version, "articles": tagged + untagged,
            "tagged": tagged, "untagged": untagged, "tags_written": total_tags,
            "company_derived_tags": company_tags,
            "tags_per_tagged": round_float(total_tags / tagged) if tagged else 0.0}
