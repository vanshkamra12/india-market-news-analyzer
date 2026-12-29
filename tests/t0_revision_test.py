"""events.first_seen_at (t0) is write-once; a later, earlier-timed member must not move it.

    ./.venv/bin/python -m tests.t0_revision_test

CLAUDE.md: "t0 is write-once ... Never overwrite it; file a revision audit row instead." The audit
table `event_t0_revisions` has 0 rows after every rebuild, and this suite establishes why with a
deterministic synthetic corpus on a freshly migrated scratch database:

  * the SCHEMA half works: a direct UPDATE of any first_seen_* column is rejected by trigger;
  * the linker never moves t0 when a later-arriving story carries an earlier trusted time;
  * but NO code path files an `event_t0_revisions` row for it. Migration 029 states it outright
    ("no code ever writes one") and chose point-in-time t0 from articles.fetched_at instead, because
    EVENT_LAYER_TABLES wipes the table on every rebuild. Inside a rebuild the case cannot arise (the
    earlier story seeds the event); an incremental `events link` (rebuild=False) does reach it --
    that path crashed until the linker learned to resume a stored layer -- and t0 is kept, with no
    row filed. The STORY-level analogue, story_canonical_revisions, IS filed by dedup and is
    asserted here as the contrast.

Checks that pin the current (designed) behaviour are labelled PIN; they will go red, deliberately,
the day someone implements event-level revision filing, and should then be replaced by the
row-field assertions the original brief called for.
"""
from __future__ import annotations

import sqlite3
import sys
import tempfile
from pathlib import Path

import yaml

from newsfeed import db, maintenance
from newsfeed.config import load
from newsfeed.eventlink import EventLinker
from tests import _summary

PASS, FAIL = [], []


def check(name: str, condition: bool, detail: str = "") -> None:
    (PASS if condition else FAIL).append(name)
    print(f"  [{'PASS' if condition else 'FAIL'}] {name}"
          f"{(' -- ' + detail) if detail and not condition else ''}")


def rejects(conn, sql, params=()):
    try:
        conn.execute(sql, params)
    except sqlite3.Error as exc:
        return True, str(exc)
    return False, "statement was ACCEPTED"


T_A = "2026-11-02T10:00:00.000Z"     # article A: the event's seed, published 10:00
T_B = "2026-11-02T09:30:00.000Z"     # article B: published EARLIER, but fetched after A
FETCH_A = "2026-11-02T10:05:00.000Z"
FETCH_B = "2026-11-02T11:00:00.000Z"


def scratch(tmp: Path):
    raw = yaml.safe_load(Path("config.yaml").read_text())
    raw["database"]["path"] = str(tmp / "t.db")
    p = tmp / "config.yaml"
    p.write_text(yaml.safe_dump(raw, allow_unicode=True))
    cfg = load(p)
    conn = db.connect(cfg)
    db.migrate(conn)
    return cfg, conn


def seed_world(conn, cfg):
    """One source, two entities, and a family->supergroup mapping the linker can gate on."""
    now = "2026-11-02T00:00:00Z"
    conn.execute(
        "INSERT INTO sources(id,key,name,tier,feed_url,created_at,updated_at) "
        "VALUES (1,'s1','S1',1,'http://s1/feed',?,?)", (now, now))
    conn.execute(
        "INSERT INTO raw_payloads(id,source_id,payload_format,payload_zlib,payload_sha256,"
        "payload_bytes,fetched_at,created_at) VALUES (1,1,'x',x'00','h',1,?,?)", (now, now))
    for i, (sym, name) in enumerate((("ACMEBK", "Acme Bank Ltd"), ("ZETAIN", "Zeta Industries")), 1):
        conn.execute(
            "INSERT INTO entities(id,kind,symbol,name,idf,active,source,updated_at) "
            "VALUES (?,?,?,?,8.0,1,'config',?)", (i, "listed_company", sym, name, now))


def add_fillers(conn, n=200):
    """Unlinked articles so df_share of the two entities is ~1%: with a 2-article corpus every
    entity has df_share 1.0, which the scorer discounts to 0.55 confidence and nothing links."""
    for i in range(n):
        conn.execute(
            "INSERT INTO articles(id,source_id,raw_payload_id,url,fetch_identity,title_raw,"
            "published_at,published_at_trust,fetched_at,ingested_at) VALUES (?,?,?,?,?,?,?,?,?,?)",
            (1000 + i, 1, 1, f"http://s1/f{i}", f"fill{i}", "filler", "2026-10-01T00:00:00.000Z",
             "trusted", "2026-10-01T00:00:00.000Z", "2026-10-01T00:00:00.000Z"))


def add_article(conn, cfg, aid, published, fetched, trust="trusted"):
    conn.execute(
        "INSERT INTO articles(id,source_id,raw_payload_id,url,fetch_identity,title_raw,"
        "published_at,published_at_trust,fetched_at,ingested_at) VALUES (?,?,?,?,?,?,?,?,?,?)",
        (aid, 1, 1, f"http://s1/{aid}", f"fid{aid}",
         "Acme Bank and Zeta Industries merger", published, trust, fetched, fetched))
    conn.execute(
        "INSERT INTO article_tags(article_id,tag,tag_type,score,tagger_version) "
        "VALUES (?,?,?,?,?)", (aid, "ma", "event_family", 1.0, cfg.version_of("taxonomy")))
    for ent in (1, 2):
        conn.execute(
            "INSERT INTO article_entities(article_id,entity_id,match_method,confidence,"
            "tagger_version) VALUES (?,?,?,?,?)",
            (aid, ent, "specific", 1.0, cfg.version_of("taxonomy")))


def add_story(conn, cfg, sid, article_id, published, trust="trusted"):
    conn.execute(
        "INSERT INTO stories(id,story_key,canonical_article_id,first_seen_at,first_seen_trust,"
        "first_seen_source_id,corroboration_feeds,corroboration_publishers,member_count,"
        "last_activity_at,dedup_version,created_at) VALUES (?,?,?,?,?,1,1,1,1,?,?,?)",
        (sid, f"story-{sid}", article_id, published, trust, published,
         cfg.version_of("dedup"), published))
    conn.execute(
        "INSERT INTO story_members(story_id,article_id,match_method,similarity,dedup_version,"
        "added_at) VALUES (?,?,'seed',1.0,?,?)",
        (sid, article_id, cfg.version_of("dedup"), published))


def event_row(conn):
    return conn.execute("SELECT * FROM events ORDER BY id").fetchall()


def main() -> int:
    with tempfile.TemporaryDirectory() as td:
        cfg, conn = scratch(Path(td))
        seed_world(conn, cfg)
        add_fillers(conn)

        print("== an event exists with t0 from article A ==")
        add_article(conn, cfg, 1, T_A, FETCH_A)
        add_story(conn, cfg, 1, 1, T_A)
        rep = EventLinker(cfg, conn).run(rebuild=True)
        evs = event_row(conn)
        check("exactly one event is created from story A", len(evs) == 1, f"{len(evs)} events")
        ev = evs[0]
        check("t0 is A's trusted published time",
              ev["first_seen_at"] == T_A and ev["first_seen_trust"] == "trusted"
              and ev["first_seen_article_id"] == 1,
              f"{ev['first_seen_at']} {ev['first_seen_trust']} {ev['first_seen_article_id']}")

        print("\n== a direct UPDATE of any t0 column is rejected by the schema ==")
        for col, val in (("first_seen_at", T_B), ("first_seen_trust", "inferred"),
                         ("first_seen_article_id", 1000)):
            bad, msg = rejects(conn, f"UPDATE events SET {col}=? WHERE id=?", (val, ev["id"]))
            check(f"UPDATE events.{col} is rejected", bad and "write-once" in msg, msg)
        check("the guard is the named trigger",
              conn.execute("SELECT 1 FROM sqlite_master WHERE type='trigger' "
                           "AND name='trg_events_t0_write_once'").fetchone() is not None)
        check("t0 survived the attempted overwrites",
              event_row(conn)[0]["first_seen_at"] == T_A)
        ok, _ = rejects(conn, "UPDATE events SET last_activity_at=? WHERE id=?", (T_A, ev["id"]))
        check("the trigger is narrow: mutable columns are still writable", not ok)

        print("\n== story B (same event) arrives later carrying an EARLIER trusted time ==")
        add_article(conn, cfg, 2, T_B, FETCH_B)
        add_story(conn, cfg, 2, 2, T_B)
        EventLinker(cfg, conn).run(rebuild=True)
        evs = event_row(conn)
        links = conn.execute(
            "SELECT story_id, event_id FROM story_event_links ORDER BY story_id").fetchall()
        check("A and B land in ONE event (B is linkable, same event)",
              len(evs) == 1 and {r["story_id"] for r in links} == {1, 2}
              and len({r["event_id"] for r in links}) == 1,
              f"links={[tuple(r) for r in links]} events={len(evs)}")
        # Stories are processed in first_seen_at order, so the earlier B seeds the event and A is
        # the later member: 'the earlier member arrives second' cannot occur inside a rebuild. t0
        # is B's, derived at creation and never moved afterwards.
        check("t0 = the earliest member's time (B seeds the event; no revision is ever needed)",
              evs[0]["first_seen_at"] == T_B and evs[0]["first_seen_article_id"] == 2
              and evs[0]["first_seen_trust"] == "trusted",
              f"{evs[0]['first_seen_at']} article {evs[0]['first_seen_article_id']}")
        ev = evs[0]

        print("\n== the same B arriving AFTER A's event exists: an incremental run ==")
        # Inside a rebuild the earlier member always seeds (above). An incremental run
        # (rebuild=False) is the path on which an earlier-timed member reaches an EXISTING event.
        # It used to crash on events.event_key; it now resumes the stored layer.
        maintenance.clear_event_layer(conn)               # links/transitions reference story 2
        conn.execute("DELETE FROM story_members WHERE story_id=2")
        conn.execute("DELETE FROM stories WHERE id=2")
        EventLinker(cfg, conn).run(rebuild=True)          # the layer as it was before B arrived
        before = event_row(conn)
        check("before B: one event, seeded by A at T_A",
              len(before) == 1 and before[0]["first_seen_at"] == T_A
              and before[0]["first_seen_article_id"] == 1)
        add_story(conn, cfg, 2, 2, T_B)
        rep = EventLinker(cfg, conn).run(rebuild=False)
        evs = event_row(conn)
        links = conn.execute(
            "SELECT story_id, event_id FROM story_event_links ORDER BY story_id").fetchall()
        check("the incremental run sees only B", rep.stories_seen == 1, str(rep.stories_seen))
        check("B links to A's existing event (no second event)",
              len(evs) == 1 and [tuple(r) for r in links] == [(1, evs[0]["id"]), (2, evs[0]["id"])],
              f"links={[tuple(r) for r in links]} events={len(evs)}")
        check("t0 stays A's: the linker never tries to move it (and the trigger would refuse)",
              evs[0]["first_seen_at"] == T_A and evs[0]["first_seen_article_id"] == 1
              and evs[0]["first_seen_trust"] == "trusted",
              f"{evs[0]['first_seen_at']} article {evs[0]['first_seen_article_id']}")
        ev = evs[0]

        print("\n== the audit row: PIN of designed behaviour (see module docstring) ==")
        n_rev = conn.execute("SELECT COUNT(*) FROM event_t0_revisions").fetchone()[0]
        check("PIN: no event_t0_revisions row is filed for the earlier member (designed, migration "
              "029; the path IS reached now, by the incremental run above)",
              n_rev == 0, f"{n_rev} rows -- someone implemented the path; replace this PIN with "
              "field assertions: current=T_A proposed=T_B trust=trusted article=2 status=open")
        check("event_t0_revisions is wiped by every event rebuild (why none is filed)",
              "event_t0_revisions" in maintenance.EVENT_LAYER_TABLES)
        pit = conn.execute(
            "SELECT a.published_at FROM story_event_links l JOIN story_members m "
            "ON m.story_id=l.story_id JOIN articles a ON a.id=m.article_id "
            "WHERE l.event_id=? AND a.fetched_at<=? ORDER BY a.published_at LIMIT 1",
            (ev["id"], FETCH_A)).fetchone()
        pit_late = conn.execute(
            "SELECT MIN(a.published_at) FROM story_event_links l JOIN story_members m "
            "ON m.story_id=l.story_id JOIN articles a ON a.id=m.article_id "
            "WHERE l.event_id=? AND a.fetched_at<=?", (ev["id"], FETCH_B)).fetchone()[0]
        check("the earlier time is recoverable point-in-time: t0 as of A's fetch is A, "
              "as of B's fetch is B",
              pit and pit[0] == T_A and pit_late == T_B, f"{pit and pit[0]} / {pit_late}")

        print("\n== contrast: the STORY level does file its revision row ==")
        from newsfeed.dedup import Deduper, DedupReport
        add_article(conn, cfg, 3, T_A, FETCH_A)
        add_story(conn, cfg, 3, 3, T_A)            # story 3 seeded by article 3 at T_A
        add_article(conn, cfg, 4, T_B, FETCH_B)    # article 4: earlier, trusted, joins story 3
        d = Deduper(cfg, conn)
        d._publisher_of = {}
        m = type("M", (), {"method": "near_dup", "similarity": 0.9})()
        d._add_member(3, conn.execute("SELECT * FROM articles WHERE id=4").fetchone(), m,
                      DedupReport())
        rev = conn.execute("SELECT * FROM story_canonical_revisions").fetchall()
        check("story_canonical_revisions gets exactly one row",
              len(rev) == 1, f"{len(rev)}")
        if rev:
            r = rev[0]
            check("revision row: current=A time, proposed=B time, trusted, article 4",
                  (r["current_first_seen_at"], r["proposed_first_seen_at"],
                   r["proposed_trust"], r["proposed_article_id"]) == (T_A, T_B, "trusted", 4),
                  str(dict(r)))
        check("story t0 itself is still A's", conn.execute(
            "SELECT first_seen_at FROM stories WHERE id=3").fetchone()[0] == T_A)
        bad, msg = rejects(conn, "UPDATE stories SET first_seen_at=? WHERE id=3", (T_B,))
        check("stories.first_seen_at is write-once too", bad, msg)
        conn.close()

    print(f"\n{len(PASS)} passed, {len(FAIL)} failed")
    if FAIL:
        print("failed: " + ", ".join(FAIL))
    return 1 if FAIL else 0


if __name__ == "__main__":
    sys.exit(_summary.run(main, PASS, FAIL))
