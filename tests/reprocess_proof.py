"""Prove the derived tier is fully rebuildable from raw, with the network disabled.

The architecture's central claim is that ARTICLE is immutable raw truth and everything
else is derived, versioned, and reproducible. This script tests that claim rather than
asserting it: snapshot every derived table, destroy the derived tier, rebuild it from
stored content with sockets disabled, and compare byte for byte.

Network is blocked by replacing socket.socket with one that raises, before any newsfeed
module is imported. That is process-level rather than OS-level, and it is stated as such:
it guarantees any accidental fetch fails loudly inside this process, which is what the
proof needs.

    ./.venv/bin/python -m tests.reprocess_proof
"""

from __future__ import annotations

import socket
import sys

# ---- network off, before anything else is imported ---------------------------------
class _Blocked(socket.socket):
    def __init__(self, *a, **k):
        raise OSError("network disabled for the reprocess proof: an accidental fetch "
                      "would invalidate the result")


_real_socket = socket.socket
socket.socket = _Blocked
try:
    socket.create_connection = lambda *a, **k: (_ for _ in ()).throw(
        OSError("network disabled for the reprocess proof"))
    socket.getaddrinfo = lambda *a, **k: (_ for _ in ()).throw(
        OSError("DNS disabled for the reprocess proof"))
except Exception:
    pass

import sqlite3  # noqa: E402

from newsfeed import anchors, db, entities, scoring, semantics, tagging  # noqa: E402
from newsfeed.config import load  # noqa: E402
from newsfeed.dedup import Deduper  # noqa: E402
from newsfeed.determinism import stable_hash  # noqa: E402
from newsfeed.eventlink import EventLinker  # noqa: E402
from newsfeed import maintenance  # noqa: E402

PASS, FAIL = [], []


def check(name, condition, detail=""):
    (PASS if condition else FAIL).append(name)
    print(f"  [{'PASS' if condition else 'FAIL'}] {name}"
          f"{(' -- ' + detail) if detail and not condition else ''}")


# Derived tables and the columns that must reproduce. Autoincrement ids and wall-clock
# stamps are excluded: they are not derived FROM anything and would never reproduce.
DERIVED = {
    "article_semantics": "article_id, normaliser_version, url_canonical, url_hash, "
                         "content_hash, title_hash, language",
    "article_tags": "article_id, tag, tag_type, score, matched_terms, tagger_version, derivation",
    "article_entities": "article_id, entity_id, match_method, match_text, confidence, tagger_version",
    "article_anchors": "article_id, anchor_type, anchor_norm, anchor_raw, extractor_version",
    "stories": "story_key, first_seen_at, first_seen_trust, first_seen_source_id, "
               "corroboration_feeds, corroboration_publishers, member_count, "
               "wire_copy_suspected, dedup_version",
    "story_members": "story_id, article_id, match_method, similarity, dedup_version",
    "events": "event_key, title, supergroup, primary_family, state, first_seen_at, "
              "first_seen_trust, first_seen_article_id, linker_version",
    "story_event_links": "story_id, event_id, confidence, method, components, anchors_present",
    "candidate_links": "story_id, event_id, confidence, components, surfaced_reason, status",
    "event_state_transitions": "event_id, from_state, to_state, at_utc, at_trust, rule_id",
    "scores": "subject_type, subject_id, score_name, value, components, scorer_version",
}


def snapshot(conn) -> dict[str, str]:
    """Content hash per derived table, ordered so row order cannot affect the result."""
    out = {}
    for table, cols in DERIVED.items():
        rows = conn.execute(
            f"SELECT {cols} FROM {table} ORDER BY {cols}").fetchall()
        out[table] = stable_hash([[*r] for r in rows])
        out[f"{table}#rows"] = str(len(rows))
    return out


def raw_fingerprint(conn) -> dict[str, str]:
    """The raw tier and every t0 must be untouched by a reprocess."""
    return {
        "articles": str(conn.execute("SELECT COUNT(*) FROM articles").fetchone()[0]),
        "raw_payloads": str(conn.execute("SELECT COUNT(*) FROM raw_payloads").fetchone()[0]),
        "articles_hash": stable_hash([[*r] for r in conn.execute(
            "SELECT id, fetch_identity, published_at, published_at_trust, "
            "t0_uncertainty_sec FROM articles ORDER BY id")]),
        "story_t0": stable_hash([[*r] for r in conn.execute(
            "SELECT story_key, first_seen_at, first_seen_trust FROM stories "
            "ORDER BY story_key")]),
        "event_t0": stable_hash([[*r] for r in conn.execute(
            "SELECT event_key, first_seen_at, first_seen_trust FROM events "
            "ORDER BY event_key")]),
    }


def rebuild(conn, cfg) -> None:
    """Every derived stage, in dependency order, from stored content only."""
    maintenance.clear_event_layer(conn)
    for table in ("story_canonical_revisions", "story_members", "stories",
                  "article_tags", "article_entities", "article_anchors",
                  "article_semantics", "scores", "dedup_near_misses"):
        conn.execute(f"DELETE FROM {table}")

    semantics.reprocess(conn, cfg)
    anchors.reprocess(conn, cfg)
    tagging.reprocess(conn, cfg)
    entities.seed(conn, cfg)
    entities.reprocess(conn, cfg)
    # repin=False so the PINNED IDF snapshot is reused. Refitting would produce different
    # weights and is exactly what snapshot pinning exists to prevent.
    Deduper(cfg, conn).run(rebuild=False, repin=False)
    EventLinker(cfg, conn).run(rebuild=False)
    scoring.reprocess(conn, cfg)


def main() -> int:
    cfg = load("config.yaml")
    conn = db.connect(cfg)

    print("== network is off ==")
    try:
        socket.getaddrinfo("nsearchives.nseindia.com", 443)
        check("sockets refuse to resolve", False, "DNS still worked")
    except OSError:
        check("sockets refuse to resolve", True)
    try:
        socket.socket()
        check("socket creation raises", False, "a socket was created")
    except OSError:
        check("socket creation raises", True)

    # The derived tier currently in the database may have been built against a smaller
    # corpus -- the daemon keeps ingesting. Comparing it against a rebuild would measure
    # corpus drift, not determinism. So: build once to establish a baseline on THIS
    # corpus, snapshot, then rebuild again and compare. Two consecutive rebuilds over
    # identical input is the actual reproducibility question.
    print("\n== baseline build on the current corpus ==")
    try:
        rebuild(conn, cfg)
        conn.commit()
        check("baseline build completed with the network off", True)
    except OSError as exc:
        check("baseline build completed with the network off", False, str(exc))
        conn.close()
        return 1

    print("\n== before ==")
    before_derived = snapshot(conn)
    before_raw = raw_fingerprint(conn)
    for key in ("articles", "raw_payloads"):
        print(f"  {key}: {before_raw[key]}")
    total = sum(int(v) for k, v in before_derived.items() if k.endswith("#rows"))
    print(f"  derived rows across {len(DERIVED)} tables: {total}")

    print("\n== second rebuild from stored content, network off ==")
    try:
        rebuild(conn, cfg)
        conn.commit()
        check("rebuild completed without touching the network", True)
    except OSError as exc:
        check("rebuild completed without touching the network", False, str(exc))
        conn.close()
        return 1

    print("\n== after ==")
    after_derived = snapshot(conn)
    after_raw = raw_fingerprint(conn)

    check("article count unchanged",
          before_raw["articles"] == after_raw["articles"],
          f"{before_raw['articles']} -> {after_raw['articles']}")
    check("raw_payload count unchanged",
          before_raw["raw_payloads"] == after_raw["raw_payloads"],
          f"{before_raw['raw_payloads']} -> {after_raw['raw_payloads']}")
    check("no article row changed (identity, t0, trust, error bar)",
          before_raw["articles_hash"] == after_raw["articles_hash"])
    check("no story first_seen_at changed", before_raw["story_t0"] == after_raw["story_t0"])
    check("no event first_seen_at changed", before_raw["event_t0"] == after_raw["event_t0"])

    print("\n== derived tables, byte for byte ==")
    for table in DERIVED:
        same = before_derived[table] == after_derived[table]
        detail = (f"rows {before_derived[table + '#rows']} -> "
                  f"{after_derived[table + '#rows']}, hash "
                  f"{before_derived[table][:10]} -> {after_derived[table][:10]}")
        check(f"{table} reproduces exactly", same, detail)

    conn.close()
    print(f"\n{len(PASS)} passed, {len(FAIL)} failed")
    if FAIL:
        print("NOT FULLY REPRODUCIBLE: " + ", ".join(FAIL))
    return 1 if FAIL else 0


if __name__ == "__main__":
    sys.exit(main())
