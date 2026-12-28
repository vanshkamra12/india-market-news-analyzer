"""Parse feed entries into article records and write them to the raw tier.

The write order matters: the verbatim payload is stored FIRST and unconditionally, then
the article projection is attempted. If a uniqueness constraint suppresses the article,
the raw data still exists and the suppression is recorded individually in
ingest_suppressions -- so a dropped row is findable and recoverable, not merely counted.
"""

from __future__ import annotations

import json
import sqlite3
import zlib
from dataclasses import dataclass, field
from datetime import datetime, timezone
from typing import Any

import feedparser

from . import item_identity, normalize, publishers, semantics, timestamps
from .db import utcnow
from .determinism import sha256_bytes, stable_json

PAYLOAD_FORMAT = "feedparser_entry_json_v1"


@dataclass
class ParsedItem:
    guid: str | None
    url: str
    url_canonical: str
    title: str
    summary: str | None
    stamp: timestamps.ValidatedStamp
    fetched_at: datetime
    raw_entry: dict[str, Any]
    missing_fields: list[str] = field(default_factory=list)
    # Set only when published_at came from our observation rather than the publisher.
    # The poll gap is the error bar on t0; see migration 002.
    t0_uncertainty_sec: float | None = None
    # Item 1: our share of the latency -- the gap since the previous successful poll of
    # this source, which bounds how late we could have been in noticing. Always recorded,
    # unlike t0_uncertainty_sec which only applies when t0 itself is an observation.
    our_detection_sec: float | None = None
    document: Any = None            # documents.DocumentResult when one was fetched
    payload_bytes: bytes | None = None   # verbatim serialised entry
    payload_sha: str | None = None       # fetch identity: algorithm-free

    @property
    def detection_latency_sec(self) -> float:
        return (self.fetched_at - self.stamp.published_at).total_seconds()


@dataclass
class ParseReport:
    feed_title: str | None = None
    feed_version: str | None = None
    feed_build_raw: str | None = None
    bozo: bool = False
    bozo_reason: str | None = None
    items_returned: int = 0
    items_parsed: int = 0
    items_rejected: int = 0
    rejections: list[str] = field(default_factory=list)
    malformed: list[str] = field(default_factory=list)
    assessment: timestamps.FeedAssessment | None = None


@dataclass
class StoreReport:
    raw_payloads_written: int = 0
    raw_payloads_reused: int = 0
    articles_written: int = 0
    idempotent_skips: int = 0
    revisions_stored: int = 0
    revision_details: list[str] = field(default_factory=list)
    suppressions: list[str] = field(default_factory=list)
    trigger_aborts: list[str] = field(default_factory=list)
    item_attributed: int = 0
    item_unattributed: int = 0
    regenerations_skipped: int = 0
    identity_unparsed: int = 0


def item_source(entry: Any) -> tuple[str, str | None] | None:
    """(url, title) of an aggregator item's <source> element, or None if it has none."""
    src = entry.get("source") if hasattr(entry, "get") else None
    if not isinstance(src, dict):
        return None
    href = (src.get("href") or "").strip()
    if not href:
        return None
    title = (src.get("title") or "").strip() or None
    return href, title


def _first_text(entry: Any, *keys: str) -> str | None:
    for key in keys:
        value = entry.get(key)
        if isinstance(value, str) and value.strip():
            return value
        if isinstance(value, list) and value and isinstance(value[0], dict):
            candidate = value[0].get("value")
            if candidate:
                return candidate
    return None


def parse_feed(body: bytes, fetched_at: datetime, cfg) -> tuple[ParseReport, list[ParsedItem]]:
    """feedparser + field normalisation + the two-pass timestamp validation."""
    parsed = feedparser.parse(body)
    cfg_ts = cfg["timestamps"]

    report = ParseReport(
        feed_title=parsed.feed.get("title"),
        feed_version=parsed.get("version") or None,
        bozo=bool(parsed.get("bozo")),
        bozo_reason=str(parsed.get("bozo_exception")) if parsed.get("bozo") else None,
        items_returned=len(parsed.entries),
    )

    feed_build_raw = _first_text(parsed.feed, "updated", "published", "lastbuilddate")
    report.feed_build_raw = feed_build_raw
    feed_build = timestamps.parse_raw(
        feed_build_raw,
        parsed.feed.get("updated_parsed") or parsed.feed.get("published_parsed"),
        "feed.updated",
    )

    # Pass 1: parse every stamp, so the feed-level verdict can be computed before any
    # item is assigned a trust level.
    raw_stamps: list[timestamps.ParsedStamp] = []
    for entry in parsed.entries:
        source_field = next(
            (f for f in ("published", "updated", "created", "dc_date") if entry.get(f)), None
        )
        raw_stamps.append(
            timestamps.parse_raw(
                entry.get(source_field) if source_field else None,
                entry.get("published_parsed") or entry.get("updated_parsed"),
                source_field,
            )
        )

    report.assessment = timestamps.assess_feed(
        raw_stamps, feed_build_raw, feed_build.dt_utc, cfg_ts, fetched_at
    )

    # Pass 2: build items.
    items: list[ParsedItem] = []
    for entry, stamp in zip(parsed.entries, raw_stamps):
        title = _first_text(entry, "title")
        link = entry.get("link") or _first_text(entry, "id")
        missing: list[str] = []
        if not title:
            missing.append("title")
        if not link:
            missing.append("link")
        if not stamp.raw:
            missing.append("published")

        if not title or not link:
            report.items_rejected += 1
            report.rejections.append(
                f"missing {'+'.join(missing)}: {stable_json({k: entry.get(k) for k in ('id', 'title', 'link')})[:160]}"
            )
            continue

        try:
            canonical = normalize.canonical_url(link)
        except ValueError as exc:            # urlsplit: "Invalid IPv6 URL" etc. One bad item must
            report.items_rejected += 1       # not abort the whole feed's batch.
            report.rejections.append(f"unparseable url {link!r}: {exc}")
            continue
        if not canonical:
            report.items_rejected += 1
            report.rejections.append(f"uncanonicalisable url: {link!r}")
            continue

        summary = _first_text(entry, "summary", "description", "content")
        if missing:
            report.malformed.append(f"{'+'.join(missing)}: {title[:70]!r}")

        items.append(
            ParsedItem(
                guid=entry.get("id") or None,
                url=link,
                url_canonical=canonical,
                title=title.strip(),
                summary=(summary or "").strip() or None,
                stamp=timestamps.validate(stamp, fetched_at, report.assessment, cfg_ts),
                fetched_at=fetched_at,
                raw_entry=dict(entry),
                missing_fields=missing,
            )
        )

    report.items_parsed = len(items)
    return report, items


def _store_document(conn: sqlite3.Connection, article_id: int, item, cfg) -> None:
    """Raw HTML into the immutable tier; extracted text into the derived tier.

    Correction 4: Tier 0 entries are often title-and-link only, so without this the
    actual content of our highest-value sources is unrecoverable by any reprocess. The
    raw bytes are the substrate; body_text is versioned by extractor so a better
    extractor can be re-run without refetching.
    """
    from . import documents as docs

    doc = item.document
    body = doc.body
    conn.execute(
        "INSERT OR IGNORE INTO article_documents(article_id,url_fetched,http_status,"
        "content_type,raw_body_zlib,raw_body_sha256,raw_body_bytes,error_class,"
        "fetched_at,created_at) VALUES (?,?,?,?,?,?,?,?,?,?)",
        (article_id, doc.url, doc.http_status, doc.content_type,
         zlib.compress(body, 6), sha256_bytes(body), len(body),
         doc.failure_stage, _iso(item.fetched_at), utcnow()),
    )
    text = docs.extract_text(body, cfg)
    if text:
        conn.execute(
            "INSERT OR IGNORE INTO article_body_text(article_id,extractor_version,"
            "body_text,body_chars,created_at) VALUES (?,?,?,?,?)",
            (article_id, cfg.get("documents.extractor_version"), text, len(text), utcnow()),
        )




def _iso(dt: datetime) -> str:
    return dt.astimezone(timezone.utc).strftime("%Y-%m-%dT%H:%M:%S.%f")[:-3] + "Z"


def _jsonable(value: Any) -> Any:
    if isinstance(value, dict):
        return {str(k): _jsonable(v) for k, v in value.items()}
    if isinstance(value, (list, tuple)):
        return [_jsonable(v) for v in value]
    if isinstance(value, (str, int, float, bool)) or value is None:
        return value
    return str(value)


def prepare(items: list[ParsedItem]) -> None:
    """Serialise each entry verbatim and take its fetch identity.

    Deliberately a plain SHA-256 over the stored bytes: no normalisation, no Unicode
    handling, nothing that could ever be revised. This is what restart idempotency rests
    on, and it is the reason a normaliser change is now a reprocess rather than a
    duplicate explosion.
    """
    for item in items:
        if item.payload_bytes is not None:
            continue
        payload = json.dumps(_jsonable(item.raw_entry), sort_keys=True, ensure_ascii=False)
        item.payload_bytes = payload.encode("utf-8")
        item.payload_sha = sha256_bytes(item.payload_bytes)


def _attribute(conn: sqlite3.Connection, article_id: int, item: ParsedItem, cfg,
               report: StoreReport) -> None:
    """Record the item-level publisher. An item without <source> keeps the feed's publisher,
    which for an aggregator is the aggregator itself: unknown origin, counted once, never
    guessed."""
    found = item_source(item.raw_entry)
    publisher_id = publishers.item_publisher(conn, cfg, *found) if found else None
    if publisher_id is None:
        report.item_unattributed += 1
        return
    conn.execute(
        "INSERT INTO article_publishers(article_id,publisher_id,basis,source_title,source_url,"
        "attributed_at) VALUES (?,?,'item_source',?,?,?)",
        (article_id, publisher_id, found[1], found[0], utcnow()),
    )
    report.item_attributed += 1


def partition(conn: sqlite3.Connection, source_id: int,
              items: list[ParsedItem]) -> tuple[list[ParsedItem], int]:
    """Split into (not seen before, already stored) on fetch identity alone."""
    prepare(items)
    known = {
        row["fetch_identity"] for row in conn.execute(
            "SELECT fetch_identity FROM articles WHERE source_id=?", (source_id,))
    }
    fresh = [i for i in items if i.payload_sha not in known]
    return fresh, len(items) - len(fresh)


def backfill_attribution(conn: sqlite3.Connection, cfg, source_ids: list[int]) -> dict:
    """Attribute stored articles of item_source feeds that have no attribution row.

    Reads only the immutable stored payload, so the result is what ingest would have written.
    Articles already in a story are refused by trigger and reported, never forced.
    """
    out = {"attributed": 0, "no_source": 0, "in_story": 0}
    if not source_ids:
        return out
    marks = ",".join("?" * len(source_ids))
    rows = conn.execute(
        f"SELECT a.id, r.payload_zlib FROM articles a JOIN raw_payloads r ON r.id=a.raw_payload_id "
        f"LEFT JOIN article_publishers ap ON ap.article_id=a.id "
        f"WHERE a.source_id IN ({marks}) AND ap.id IS NULL ORDER BY a.id", source_ids).fetchall()
    for article_id, blob in rows:
        if conn.execute("SELECT 1 FROM story_members WHERE article_id=?", (article_id,)).fetchone():
            out["in_story"] += 1
            continue
        found = item_source(json.loads(zlib.decompress(blob)))
        publisher_id = publishers.item_publisher(conn, cfg, *found) if found else None
        if publisher_id is None:
            out["no_source"] += 1
            continue
        conn.execute(
            "INSERT INTO article_publishers(article_id,publisher_id,basis,source_title,source_url,"
            "attributed_at) VALUES (?,?,'item_source',?,?,?)",
            (article_id, publisher_id, found[1], found[0], utcnow()))
        out["attributed"] += 1
    return out


def backfill_item_keys(conn: sqlite3.Connection, source_id: int, rule: str) -> dict:
    """Key the stored articles of a feed that predates its identity rule, from stored bytes.

    Without this, re-enabling the feed would store every currently listed item once more, because
    nothing would know it was already held. Rows are keyed in id order; links between them are not
    rewritten (articles are immutable), so a legacy row's revision_of stays as it was filed.
    """
    out = {"keyed": 0, "unparsed": 0, "already": 0}
    for article_id, blob in conn.execute(
            "SELECT a.id, r.payload_zlib FROM articles a JOIN raw_payloads r ON r.id=a.raw_payload_id "
            "WHERE a.source_id=? ORDER BY a.id", (source_id,)).fetchall():
        if conn.execute("SELECT 1 FROM article_item_keys WHERE article_id=?", (article_id,)).fetchone():
            out["already"] += 1
            continue
        identity = item_identity.identify(rule, json.loads(zlib.decompress(blob)))
        if identity is None:
            out["unparsed"] += 1
            continue
        conn.execute(
            "INSERT INTO article_item_keys(article_id,source_id,rule_version,item_key,content_sig,"
            "created_at) VALUES (?,?,?,?,?,?)", (article_id, source_id, *identity, utcnow()))
        out["keyed"] += 1
    return out


def store_atomic(conn: sqlite3.Connection, source_id: int, items: list[ParsedItem], cfg,
                 fetch_log_id: int | None = None, item_attribution: bool = False,
                 identity_rule: str | None = None) -> StoreReport:
    """store(), all or nothing.

    The daemon's connection autocommits, so an error part-way through a batch used to leave every
    row before it committed. On 2026-11-01 five Google News articles were stored and their
    attribution then failed, crediting them to Google (L107). A savepoint undoes only this batch.
    """
    conn.execute("SAVEPOINT store_batch")
    try:
        report = store(conn, source_id, items, cfg, fetch_log_id, item_attribution, identity_rule)
    except Exception:
        conn.execute("ROLLBACK TO store_batch")
        conn.execute("RELEASE store_batch")
        raise
    conn.execute("RELEASE store_batch")
    return report


def store(
    conn: sqlite3.Connection,
    source_id: int,
    items: list[ParsedItem],
    cfg,
    fetch_log_id: int | None = None,
    item_attribution: bool = False,
    identity_rule: str | None = None,
) -> StoreReport:
    """Write raw payloads, article projections, and derived semantic identity.

    item_attribution: the source is an aggregator (`attribution: item_source`). Each article is
    credited to the outlet its <source> names, not to the feed's publisher.

    identity_rule: the feed's items have no identity of their own (`identity: <rule>`, 034). An
    item whose content key and signature are already stored is a regeneration and is skipped; a
    changed item is a revision of THAT item, never of whatever shares its URL.
    """
    report = StoreReport()
    prepare(items)

    for item in items:
        cur = conn.execute(
            "INSERT INTO raw_payloads(source_id,fetch_log_id,payload_format,payload_zlib,"
            "payload_sha256,payload_bytes,http_headers,fetched_at,created_at) "
            "VALUES (?,?,?,?,?,?,?,?,?) ON CONFLICT(source_id,payload_sha256) DO NOTHING",
            (
                source_id, fetch_log_id, PAYLOAD_FORMAT,
                zlib.compress(item.payload_bytes, 6), item.payload_sha,
                len(item.payload_bytes), None, _iso(item.fetched_at), utcnow(),
            ),
        )
        if cur.rowcount:
            raw_id = cur.lastrowid
            report.raw_payloads_written += 1
        else:
            raw_id = conn.execute(
                "SELECT id FROM raw_payloads WHERE source_id=? AND payload_sha256=?",
                (source_id, item.payload_sha),
            ).fetchone()["id"]
            report.raw_payloads_reused += 1

        # Fetch identity: exact bytes from this source, already seen?
        if conn.execute(
            "SELECT 1 FROM articles WHERE source_id=? AND fetch_identity=?",
            (source_id, item.payload_sha),
        ).fetchone():
            report.idempotent_skips += 1
            continue

        identity = None
        supersedes = None
        if identity_rule is not None:
            identity = item_identity.identify(identity_rule, json.loads(item.payload_bytes))
            if identity is None:
                report.identity_unparsed += 1
            elif conn.execute(
                "SELECT 1 FROM article_item_keys WHERE source_id=? AND rule_version=? "
                "AND item_key=? AND content_sig=?", (source_id, *identity),
            ).fetchone():
                report.regenerations_skipped += 1
                continue

        if identity_rule is not None:
            # The shared URL says nothing about which item this is. Revise the item's own
            # earliest original; if its earliest row is a legacy mis-filed revision, record the
            # link in article_item_keys instead of forcing a wrong revision_of.
            revision_of = None
            if identity is not None:
                first = conn.execute(
                    "SELECT k.article_id, a.revision_of FROM article_item_keys k "
                    "JOIN articles a ON a.id=k.article_id WHERE k.source_id=? AND "
                    "k.rule_version=? AND k.item_key=? ORDER BY k.article_id LIMIT 1",
                    (source_id, identity[0], identity[1])).fetchone()
                if first is not None and first["revision_of"] is None:
                    revision_of = first["article_id"]
                elif first is not None:
                    supersedes = first["article_id"]
        else:
            # Same source, same RAW url, different bytes: one outlet editing its own article.
            # Compared on the raw URL string so revision detection stays algorithm-free too.
            original = conn.execute(
                "SELECT id FROM articles WHERE source_id=? AND url=? AND revision_of IS NULL",
                (source_id, item.url),
            ).fetchone()
            revision_of = original["id"] if original else None
        revision_seq = 0
        if revision_of is not None:
            revision_seq = (conn.execute(
                "SELECT COALESCE(MAX(revision_seq),0) FROM articles WHERE revision_of=?",
                (revision_of,),
            ).fetchone()[0] or 0) + 1

        # One item, all or nothing: the articles row is autocommitted on the daemon's connection,
        # so without its own savepoint a later IntegrityError (semantics, item keys, document)
        # left a half-written article that was counted written AND aborted. The raw payload above
        # stays: it is immutable evidence and the suppression row points at it.
        counters = (report.articles_written, report.item_attributed, report.item_unattributed,
                    report.revisions_stored, len(report.revision_details))
        conn.execute("SAVEPOINT store_item")
        try:
            conn.execute(
                "INSERT INTO articles(source_id,raw_payload_id,guid,url,fetch_identity,"
                "title_raw,summary_raw,published_at_raw,published_at,published_at_trust,"
                "published_at_flags,fetched_at,ingested_at,t0_uncertainty_sec,"
                "our_detection_sec,revision_of,revision_seq) "
                "VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)",
                (
                    source_id, raw_id, item.guid, item.url, item.payload_sha,
                    item.title, item.summary, item.stamp.published_at_raw,
                    _iso(item.stamp.published_at), item.stamp.trust,
                    stable_json(item.stamp.flags), _iso(item.fetched_at), utcnow(),
                    item.t0_uncertainty_sec, item.our_detection_sec,
                    revision_of, revision_seq,
                ),
            )
            article_id = conn.execute("SELECT last_insert_rowid()").fetchone()[0]
            report.articles_written += 1
            if item_attribution:
                _attribute(conn, article_id, item, cfg, report)
            if identity is not None:
                conn.execute(
                    "INSERT INTO article_item_keys(article_id,source_id,rule_version,item_key,"
                    "content_sig,supersedes_article_id,created_at) VALUES (?,?,?,?,?,?,?)",
                    (article_id, source_id, *identity, supersedes, utcnow()))
            # Semantic identity is derived and versioned; it never gates the insert.
            semantics.store(conn, article_id, item.title, item.summary, item.url, cfg)
            if revision_of is not None:
                report.revisions_stored += 1
                report.revision_details.append(
                    f"rev{revision_seq} of article {revision_of}: {item.title[:70]!r}")
            if item.document is not None and item.document.body:
                _store_document(conn, article_id, item, cfg)
            conn.execute("RELEASE store_item")
        except sqlite3.IntegrityError as exc:
            conn.execute("ROLLBACK TO store_item")
            conn.execute("RELEASE store_item")
            (report.articles_written, report.item_attributed, report.item_unattributed,
             report.revisions_stored) = counters[:4]
            del report.revision_details[counters[4]:]
            message = str(exc)
            conn.execute(
                "INSERT INTO ingest_suppressions(source_id,raw_payload_id,reason,"
                "existing_article_id,url_canonical,content_hash,existing_content_hash,"
                "detail,detected_at) VALUES (?,?,?,?,?,?,?,?,?)",
                (source_id, raw_id, "constraint_other", None, item.url_canonical,
                 item.payload_sha, None, message, utcnow()),
            )
            report.trigger_aborts.append(f"{item.title[:70]!r}: {message}")
        except BaseException:
            # Anything else propagates, but never with the item savepoint still open: on an
            # autocommit connection with no outer savepoint that would leave every later write
            # in a transaction nothing commits. (The daemon goes through store_atomic, whose
            # batch rollback would also close it; a direct caller of store() would not.)
            conn.execute("ROLLBACK TO store_item")
            conn.execute("RELEASE store_item")
            raise
    return report
