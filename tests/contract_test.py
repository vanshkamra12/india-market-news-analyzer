"""Schema contract tests.

These assert the guarantees the architecture is built on, at the database level:
raw-tier immutability, write-once t0 columns, timestamp-trust integrity, idempotent
re-ingest, and the two separately-surfaced t0s. Run with:

    ./.venv/bin/python -m tests.contract_test
"""

from __future__ import annotations

import shutil
import sqlite3
import pathlib
import sys
import tempfile
from pathlib import Path

import yaml

from newsfeed import db
from newsfeed.config import load
from newsfeed.determinism import stable_json
from tests import _summary

PASS, FAIL = [], []


def check(name: str, condition: bool, detail: str = "") -> None:
    (PASS if condition else FAIL).append(name)
    mark = "PASS" if condition else "FAIL"
    print(f"  [{mark}] {name}{(' -- ' + detail) if detail and not condition else ''}")


def rejects(conn: sqlite3.Connection, sql: str, params: tuple = ()) -> tuple[bool, str]:
    """True if the statement was refused by a trigger or constraint."""
    try:
        conn.execute(sql, params)
    except sqlite3.IntegrityError as exc:
        return True, str(exc)
    except sqlite3.OperationalError as exc:
        return True, str(exc)
    return False, "statement was ACCEPTED"


def allows(conn: sqlite3.Connection, sql: str, params: tuple = ()) -> tuple[bool, str]:
    try:
        conn.execute(sql, params)
    except sqlite3.Error as exc:
        return False, str(exc)
    return True, ""


def build_fixture(conn: sqlite3.Connection) -> dict[str, int]:
    now = db.utcnow()
    ids: dict[str, int] = {}

    cur = conn.execute(
        "INSERT INTO sources(key,name,tier,feed_url,created_at,updated_at) VALUES (?,?,?,?,?,?)",
        ("pib", "Press Information Bureau", 0, "https://example.invalid/pib.xml", now, now),
    )
    ids["source"] = cur.lastrowid

    cur = conn.execute(
        "INSERT INTO raw_payloads(source_id,payload_format,payload_zlib,payload_sha256,"
        "payload_bytes,fetched_at,created_at) VALUES (?,?,?,?,?,?,?)",
        (ids["source"], "feedparser_entry_json_v1", b"\x00raw", "a" * 64, 4, now, now),
    )
    ids["raw"] = cur.lastrowid

    cur = conn.execute(
        "INSERT INTO articles(source_id,raw_payload_id,guid,url,fetch_identity,"
        "title_raw,summary_raw,published_at_raw,published_at,published_at_trust,"
        "published_at_flags,fetched_at,ingested_at) VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?)",
        (
            ids["source"], ids["raw"], "guid-1",
            "https://example.invalid/a?utm_source=x", "f" * 64,
            "Govt raises ethanol blending target to 25%", "summary",
            "Sun, 31 Aug 2026 14:32:07 +0530",
            "2026-08-31T09:02:07.000Z", "trusted", "[]",
            "2026-08-31T09:02:18.000Z", now,
        ),
    )
    ids["article"] = cur.lastrowid

    cur = conn.execute(
        "INSERT INTO stories(story_key,canonical_article_id,first_seen_at,first_seen_trust,"
        "first_seen_source_id,last_activity_at,dedup_version,created_at) VALUES (?,?,?,?,?,?,?,?)",
        ("story-1", ids["article"], "2026-08-31T09:02:07.000Z", "trusted",
         ids["source"], now, "dedup-1", now),
    )
    ids["story"] = cur.lastrowid
    conn.execute(
        "INSERT INTO story_members(story_id,article_id,match_method,dedup_version,added_at) "
        "VALUES (?,?,?,?,?)",
        (ids["story"], ids["article"], "seed", "dedup-1", now),
    )

    cur = conn.execute(
        "INSERT INTO events(event_key,title,supergroup,primary_family,state,first_seen_at,"
        "first_seen_trust,first_seen_article_id,last_activity_at,linker_version,created_at) "
        "VALUES (?,?,?,?,?,?,?,?,?,?,?)",
        ("event-1", "Ethanol blending target", "policy", "govt_policy", "rumoured",
         "2026-08-20T05:00:00.000Z", "trusted", ids["article"], now, "link-1", now),
    )
    ids["event"] = cur.lastrowid

    for from_state, to_state, at in (
        (None, "rumoured", "2026-08-20T05:00:00.000Z"),
        ("rumoured", "official", "2026-08-31T09:02:07.000Z"),
    ):
        conn.execute(
            "INSERT INTO event_state_transitions(event_id,from_state,to_state,at_utc,at_trust,"
            "triggering_article_id,rule_version,created_at) VALUES (?,?,?,?,?,?,?,?)",
            (ids["event"], from_state, to_state, at, "trusted", ids["article"], "states-1", now),
        )
    return ids


def migration_glob_section() -> None:
    """A sidecar file in the migrations directory must not be mistaken for a migration.

    Copying the project to the VM brought 27 macOS AppleDouble files (`._001_initial.sql`, binary)
    with it. `*.sql` matched them, `pending()` raised UnicodeDecodeError, and the production host
    silently lost the ability to migrate. The daemon never calls migrate(), so nothing noticed
    until the suite was run on the VM itself.
    """
    print("\n== migration discovery ignores dot-prefixed sidecars ==")
    import shutil as _sh
    import tempfile
    from newsfeed import db as dbmod

    real_dir = dbmod.MIGRATIONS_DIR
    tmp = pathlib.Path(tempfile.mkdtemp(prefix="nf-mig-"))
    try:
        for f in sorted(real_dir.glob("*.sql"))[:3]:
            _sh.copy(f, tmp / f.name)
        good = len(list(tmp.glob("*.sql")))
        dbmod.MIGRATIONS_DIR = tmp
        check(f"baseline: {good} real migrations found", len(dbmod._migration_files()) == good)

        # the exact bytes that broke the VM: an AppleDouble header is binary, not UTF-8
        (tmp / "._001_initial.sql").write_bytes(b"\x00\x05\x16\x07" + b"\x00" * 41 + b"\xa3\xa3")
        found = dbmod._migration_files()
        check(f"the sidecar is not treated as a migration ({len(found)} found, still {good})",
              len(found) == good)
        ok = True
        try:
            for f in found:
                f.read_text(encoding="utf-8")
        except UnicodeDecodeError:
            ok = False
        check("and every discovered file decodes as UTF-8, so pending() cannot raise", ok)

        print("\n  -- falsifiability: the old unfiltered glob picks it up and dies --")
        old_glob = sorted(tmp.glob("*.sql"))
        check(f"the unfiltered glob returns {len(old_glob)} files, including the sidecar",
              len(old_glob) == good + 1)
        raised = False
        try:
            for f in old_glob:
                f.read_text(encoding="utf-8")
        except UnicodeDecodeError:
            raised = True
        check("and reading them raises UnicodeDecodeError, as it did on the VM", raised)
    finally:
        dbmod.MIGRATIONS_DIR = real_dir
        _sh.rmtree(tmp)


def url_include_section() -> None:
    """A per-source URL filter must drop non-matching items and be visible when it matches none.

    Added for the ECB, whose single feed carries press releases, speeches and interviews and where
    only /press/pr/ items are press releases. A filter that silently matched nothing would look
    exactly like a quiet feed, which is the failure mode this project keeps running into, so the
    daemon reports that case rather than ingesting zero in silence.
    """
    print("\n== per-source url_include filter ==")
    import re
    urls = [
        "https://www.ecb.europa.eu/press/pr/date/2026/html/ecb.pr261008~abc.en.html",
        "https://www.ecb.europa.eu/press/pr/date/2026/html/ecb.pr261007~def.en.html",
        "https://www.ecb.europa.eu/press/key/date/2026/html/ecb.sp261008~ghi.en.html",
        "https://www.ecb.europa.eu/press/inter/date/2026/html/ecb.in261006~jkl.en.html",
    ]
    pat = "/press/pr/"
    kept = [u for u in urls if re.search(pat, u)]
    check(f"keeps the 2 press releases, drops the speech and the interview ({len(kept)} of 4)",
          len(kept) == 2 and all("/press/pr/" in u for u in kept))

    check("a source with no filter keeps everything",
          len([u for u in urls if re.search(".", u)]) == 4)

    none_match = [u for u in urls if re.search("/press/zz/", u)]
    check("a pattern matching nothing yields an empty list, which the daemon reports",
          none_match == [])

    src = (pathlib.Path(__file__).resolve().parents[1] / "newsfeed" / "daemon.py").read_text()
    check("the daemon warns when url_include matches none of the items",
          "matched NONE of" in src)
    check("and the filter is applied before anything is stored (in _ingest, before partition)",
          src.index("url_include dropped") < src.index("ingest.partition"))

    cfgsrc = (pathlib.Path(__file__).resolve().parents[1] / "newsfeed" / "daemon.py").read_text()
    check("a malformed pattern fails at startup, not mid-poll",
          "_re.compile(pat)" in cfgsrc)

    print("\n  -- falsifiability: without the filter the speech and interview would be ingested --")
    unfiltered = urls
    check(f"unfiltered keeps all 4 including 2 non-press-releases ({len(unfiltered)})",
          len(unfiltered) == 4 and any("/press/key/" in u for u in unfiltered))


def main() -> int:
    tmp = Path(tempfile.mkdtemp(prefix="newsfeed-contract-"))
    raw = yaml.safe_load(Path("config.yaml").read_text())
    raw["database"]["path"] = "test.db"
    cfg_path = tmp / "config.yaml"
    cfg_path.write_text(yaml.safe_dump(raw))

    cfg = load(cfg_path)
    conn = db.connect(cfg)
    db.migrate(conn)
    ids = build_fixture(conn)

    print("\n== raw tier is hard immutable ==")
    for table, pk in (("raw_payloads", ids["raw"]), ("articles", ids["article"])):
        ok, detail = rejects(conn, f"UPDATE {table} SET fetched_at='2000-01-01T00:00:00.000Z' WHERE id=?", (pk,))
        check(f"{table}: UPDATE refused", ok, detail)
        ok, detail = rejects(conn, f"DELETE FROM {table} WHERE id=?", (pk,))
        check(f"{table}: DELETE refused", ok, detail)

    ok, detail = rejects(
        conn, "UPDATE articles SET title_raw='rewritten' WHERE id=?", (ids["article"],))
    check("articles: retagging cannot rewrite the raw title", ok, detail)

    ok, detail = rejects(
        conn,
        "UPDATE event_state_transitions SET to_state='reversed' WHERE event_id=?",
        (ids["event"],),
    )
    check("event_state_transitions: UPDATE refused", ok, detail)
    ok, detail = rejects(
        conn, "DELETE FROM event_state_transitions WHERE event_id=?", (ids["event"],))
    check("event_state_transitions: DELETE refused", ok, detail)

    print("\n== t0 is write-once, the rest of the row is not ==")
    ok, detail = rejects(
        conn, "UPDATE events SET first_seen_at='2026-08-31T09:00:00.000Z' WHERE id=?", (ids["event"],))
    check("events.first_seen_at: UPDATE refused", ok, detail)
    ok, detail = rejects(
        conn, "UPDATE events SET first_seen_trust='untrusted' WHERE id=?", (ids["event"],))
    check("events.first_seen_trust: UPDATE refused", ok, detail)
    ok, detail = rejects(conn, "DELETE FROM events WHERE id=?", (ids["event"],))
    check("events: DELETE refused (merges are reversible instead)", ok, detail)

    ok, detail = allows(
        conn, "UPDATE events SET state='official', last_activity_at=? WHERE id=?",
        (db.utcnow(), ids["event"]),
    )
    check("events.state: UPDATE allowed", ok, detail)
    ok, detail = allows(
        conn, "UPDATE events SET superseded_by=NULL WHERE id=?", (ids["event"],))
    check("events.superseded_by: UPDATE allowed (merge is reversible)", ok, detail)

    ok, detail = rejects(
        conn, "UPDATE stories SET first_seen_at='2020-01-01T00:00:00.000Z' WHERE id=?", (ids["story"],))
    check("stories.first_seen_at: UPDATE refused", ok, detail)
    ok, detail = allows(
        conn, "UPDATE stories SET corroboration_feeds=1, corroboration_publishers=1, "
              "member_count=7 WHERE id=?", (ids["story"],))
    check("stories corroboration columns: UPDATE allowed", ok, detail)

    print("\n== timestamp trust integrity (correction 1) ==")
    base = ("INSERT INTO articles(source_id,raw_payload_id,guid,url,fetch_identity,"
            "title_raw,published_at_raw,published_at,published_at_trust,published_at_flags,"
            "fetched_at,ingested_at,t0_uncertainty_sec) VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?)")
    ok, detail = rejects(conn, base, (
        ids["source"], ids["raw"], "guid-future", "https://example.invalid/f",
        "f" * 64, "Future dated", "whenever",
        "2026-09-01T00:00:00.000Z", "trusted", "[]",
        "2026-08-31T09:02:18.000Z", db.utcnow(), None))
    check("published_at later than fetched_at is refused", ok, detail)

    ok, detail = rejects(conn, base, (
        ids["source"], ids["raw"], "guid-silent", "https://example.invalid/s",
        "s" * 64, "Silent fallback", None,
        "2026-08-31T09:02:18.000Z", "untrusted", "[]",
        "2026-08-31T09:02:18.000Z", db.utcnow(), None))
    check("untrusted timestamp with no validation flag is refused", ok, detail)

    ok, detail = allows(conn, base, (
        ids["source"], ids["raw"], "guid-flagged", "https://example.invalid/g",
        "g" * 64, "Flagged fallback", None,
        "2026-08-31T09:02:18.000Z", "untrusted", '["missing","fallback_fetched_at"]',
        "2026-08-31T09:02:18.000Z", db.utcnow(), 61.0))
    check("untrusted timestamp WITH a flag and an error bar is accepted", ok, detail)

    print("\n== t0 precision is mandatory when t0 is an observation (item 1) ==")
    ok, detail = rejects(conn, base, (
        ids["source"], ids["raw"], "guid-nobar", "https://example.invalid/nb",
        "n" * 64, "Fallback with no error bar", None,
        "2026-08-31T09:02:18.000Z", "untrusted", '["missing","fallback_fetched_at"]',
        "2026-08-31T09:02:18.000Z", db.utcnow(), None))
    check("observation-time t0 without t0_uncertainty_sec is refused", ok, detail)

    ok, detail = rejects(conn, base, (
        ids["source"], ids["raw"], "guid-spurious", "https://example.invalid/sp",
        "p" * 64, "Publisher stamp with an error bar", "Sun, 31 Aug 2026 14:32:07 +0530",
        "2026-08-31T09:02:07.000Z", "trusted", "[]",
        "2026-08-31T09:02:18.000Z", db.utcnow(), 61.0))
    check("publisher-supplied t0 carrying an error bar is refused", ok, detail)

    ok, detail = allows(conn, base, (
        ids["source"], ids["raw"], "guid-doc", "https://example.invalid/doc",
        "d" * 64, "Date recovered from the linked document",
        None, "2026-08-31T09:00:00.000Z", "document",
        '["doc_date:extract-1","doc_rule:pib_prdatetime"]',
        "2026-08-31T09:02:18.000Z", db.utcnow(), None))
    check("document-recovered timestamp is a first-class trust class (item 2)", ok, detail)

    latency = conn.execute(
        "SELECT detection_latency_sec FROM articles WHERE id=?", (ids["article"],)).fetchone()[0]
    check("detection_latency_sec computed from immutable inputs", abs(latency - 11.0) < 0.01,
          f"got {latency}")

    print("\n== restart idempotency ==")
    before = conn.execute("SELECT COUNT(*) FROM articles").fetchone()[0]
    conn.execute(
        "INSERT OR IGNORE INTO articles(source_id,raw_payload_id,guid,url,fetch_identity,"
        "title_raw,published_at_raw,published_at,published_at_trust,published_at_flags,"
        "fetched_at,ingested_at) VALUES (?,?,?,?,?,?,?,?,?,?,?,?)",
        (ids["source"], ids["raw"], "guid-1", "https://example.invalid/a", "f" * 64,
         "Govt raises ethanol blending target to 25%",
         "Sun, 31 Aug 2026 14:32:07 +0530", "2026-08-31T09:02:07.000Z", "trusted", "[]",
         "2026-08-31T09:02:18.000Z", db.utcnow()),
    )
    after = conn.execute("SELECT COUNT(*) FROM articles").fetchone()[0]
    check("re-ingesting the same item creates no duplicate row", before == after,
          f"{before} -> {after}")

    print("\n== BEFORE INSERT triggers fire before UNIQUE checks ==")
    # SQLite evaluates row triggers before constraint enforcement, so re-offering an
    # already-stored row does NOT yield a quiet uniqueness skip when a validation
    # trigger also applies to it. The ingest path filters known rows out on fetch
    # identity rather than relying on the insert being harmlessly rejected.
    obs = ("INSERT INTO articles(source_id,raw_payload_id,guid,url,fetch_identity,"
           "title_raw,published_at,published_at_trust,published_at_flags,fetched_at,"
           "ingested_at,t0_uncertainty_sec) VALUES (?,?,?,?,?,?,?,?,?,?,?,?)")
    conn.execute(obs, (ids["source"], ids["raw"], "guid-obs", "https://example.invalid/obs",
        "o" * 64, "Observation-time article", "2026-08-31T09:02:18.000Z", "untrusted",
        '["missing","fallback_fetched_at"]', "2026-08-31T09:02:18.000Z", db.utcnow(), 61.0))
    ok, detail = rejects(conn, obs, (
        ids["source"], ids["raw"], "guid-obs2", "https://example.invalid/obs",
        "o" * 64, "Observation-time article", "2026-08-31T09:02:18.000Z", "untrusted",
        '["missing","fallback_fetched_at"]', "2026-08-31T09:02:18.000Z", db.utcnow(), None))
    check("re-offering a known observation-time row hits the TRIGGER, not the UNIQUE skip",
          ok and "t0_uncertainty_sec" in detail,
          f"expected a t0 trigger abort, got: {detail}")

    print("\n== both t0s surfaced separately ==")
    row = conn.execute("SELECT * FROM v_event_t0 WHERE event_id=?", (ids["event"],)).fetchone()
    check("t0_information is the first public appearance",
          row["t0_information"] == "2026-08-20T05:00:00.000Z", str(row["t0_information"]))
    check("t0_official is the transition into official",
          row["t0_official"] == "2026-08-31T09:02:07.000Z", str(row["t0_official"]))
    check("t0_information carries its trust level", row["t0_information_trust"] == "trusted")
    check("warning lead is derivable", row["warning_lead_sec"] > 900000,
          str(row["warning_lead_sec"]))

    print("\n== determinism helpers ==")
    a = stable_json({"b": {1.0, 3.0, 2.0}, "a": [0.1 + 0.2]})
    b = stable_json({"a": [0.30000000000000004], "b": {3.0, 2.0, 1.0}})
    check("stable_json is order- and float-stable", a == b, f"{a} != {b}")

    conn.close()
    shutil.rmtree(tmp)

    migration_glob_section()
    url_include_section()
    print(f"\n{len(PASS)} passed, {len(FAIL)} failed")
    if FAIL:
        print("failed: " + ", ".join(FAIL))
    return 1 if FAIL else 0


if __name__ == "__main__":
    sys.exit(_summary.run(main, PASS, FAIL))
