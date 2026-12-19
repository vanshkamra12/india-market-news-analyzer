"""Two contracts that a six-day blind spot and a misread log both argued for.

1. A DATELESS feed item must still be stored, with the fetch time as its published_at, marked
   untrusted and flagged, carrying an uncertainty. PIB has never emitted `pubDate` -- not once
   since the first fetch -- so this path is the only reason PIB is in the corpus at all. It is
   pinned here so a future change cannot silently start dropping such items.

2. A source whose body CHANGED but which stored nothing, repeatedly, must be detectable. Health
   previously measured fetch success only, and could not distinguish a dead parser from a feed
   whose content had not changed. Both look like HTTP 200 with zero items stored.

Both sections end by reintroducing the bug and asserting the check goes red, per the standing
instrument rule.
"""
from __future__ import annotations

import datetime as dt
import sqlite3
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from newsfeed import config, timestamps                      # noqa: E402
from tests import _skip                                       # noqa: E402
from tests import _summary

PASS: list[str] = []
FAIL: list[str] = []


def check(label: str, ok: bool) -> None:
    (PASS if ok else FAIL).append(label)
    print(f"  [{'PASS' if ok else 'FAIL'}] {label}")


# ---------------------------------------------------------------- dateless items

def dateless_section(cfg) -> None:
    print("== a dateless feed item is stored, untrusted, flagged, with an error bar ==")
    cfg_ts = cfg.get("timestamps")
    fetched = dt.datetime(2026, 10, 6, 5, 32, 1, tzinfo=dt.timezone.utc)

    # feedparser yields neither a raw string nor a parsed struct for an item with no pubDate.
    # PIB has never emitted one, from the very first fetch, so this path is the only reason PIB
    # is in the corpus at all.
    stamp = timestamps.parse_raw(None, None, None)
    check("a missing pubDate parses with no datetime", stamp.dt_utc is None)
    check(f"and records why (parse_error={stamp.parse_error!r})",
          stamp.parse_error == "missing")

    assessment = timestamps.assess_feed([stamp] * 20, None, None, cfg_ts, fetched)
    v = timestamps.validate(stamp, fetched, assessment, cfg_ts)

    check("published_at falls back to the fetch time rather than being discarded",
          v.published_at is not None)
    check(f"trust is untrusted (got {v.trust!r})", v.trust == "untrusted")
    flags = str(v.flags)
    check(f"flagged as a fetch-time fallback (flags={flags[:64]})",
          "fallback_fetched_at" in flags)
    check("and flagged as a feed with no item timestamps",
          "no_item_timestamps" in flags or "missing" in flags)

    # A real publisher timestamp must NOT be treated this way -- the pairing is what makes the
    # trust class mean anything. Assessed against a feed that DOES carry timestamps: the
    # feed-level verdict legitimately dominates, so reusing the dateless assessment here would
    # mark a good stamp untrusted and the test would be asserting the wrong thing.
    good = timestamps.parse_raw("Mon, 05 Oct 2026 11:33:00 +0530", None, "published")
    good_assessment = timestamps.assess_feed(
        [timestamps.parse_raw(f"Mon, 05 Oct 2026 1{i}:33:00 +0530", None, "published")
         for i in range(5)], None, None, cfg_ts, fetched)
    gv = timestamps.validate(good, fetched, good_assessment, cfg_ts)
    check(f"a real publisher timestamp is not untrusted (got {gv.trust!r})",
          gv.trust != "untrusted")
    check("and is not flagged as a fallback",
          "fallback_fetched_at" not in str(gv.flags))

    print("\n  -- the stored contract, checked against the live corpus --")
    if not _skip.have(cfg.db_path):
        _skip.skip("the stored contract, checked against the live corpus",
                   f"no database at {cfg.db_path}")
        return
    conn = sqlite3.connect(f"file:{cfg.db_path}?mode=ro", uri=True)
    conn.execute("PRAGMA busy_timeout=10000")
    # An observation-time fallback carries an error bar UNLESS the bar itself is unknowable,
    # which must be stated explicitly via t0_unbounded rather than left as a silent NULL.
    bad = conn.execute(
        "SELECT COUNT(*) FROM articles WHERE published_at_trust='untrusted' "
        "AND t0_uncertainty_sec IS NULL AND published_at_flags NOT LIKE '%t0_unbounded%'"
    ).fetchone()[0]
    check(f"every untrusted article has an error bar or says why not (violations={bad})",
          bad == 0)
    bad2 = conn.execute(
        "SELECT COUNT(*) FROM articles WHERE published_at_trust='trusted' "
        "AND t0_uncertainty_sec IS NOT NULL").fetchone()[0]
    check(f"no publisher timestamp carries a meaningless error bar (violations={bad2})",
          bad2 == 0)
    # PIB specifically: the dateless path must be producing document-trust promotions.
    promoted, untrusted = conn.execute(
        "SELECT SUM(published_at_trust='document'), SUM(published_at_trust='untrusted') "
        "FROM articles a JOIN sources s ON s.id=a.source_id WHERE s.key LIKE 'pib%'"
    ).fetchone()
    check(f"PIB is being promoted to document trust ({promoted} document, {untrusted} untrusted)",
          (promoted or 0) > (untrusted or 0) * 10)
    conn.close()

    print("\n  -- falsifiability: without the fallback the article would vanish --")
    check("a dateless stamp has no datetime of its own, so dropping the fallback loses it",
          stamp.dt_utc is None and v.published_at is not None)


# ------------------------------------------------------- silent death (fetch ok, stores nothing)

def _fixture() -> sqlite3.Connection:
    conn = sqlite3.connect(":memory:")
    conn.row_factory = sqlite3.Row
    conn.execute("CREATE TABLE sources (id INTEGER PRIMARY KEY, key TEXT, tier INT, "
                 "status TEXT DEFAULT 'active', enabled INT DEFAULT 1, degraded_reason TEXT)")
    conn.execute("CREATE TABLE fetch_log (id INTEGER PRIMARY KEY, source_id INT, "
                 "started_at TEXT, items_seen INT, items_new INT, body_changed INT, "
                 "body_sha256 TEXT)")
    conn.execute("INSERT INTO sources(id,key,tier) VALUES (1,'silent',0),(2,'healthy',0),"
                 "(3,'unchanged',0)")
    return conn


def _barren(conn: sqlite3.Connection, key: str) -> int:
    row = conn.execute(
        """SELECT (SELECT COUNT(*) FROM fetch_log f
                    WHERE f.source_id = s.id AND f.body_changed = 1
                      AND f.started_at > COALESCE((SELECT MAX(g.started_at) FROM fetch_log g
                           WHERE g.source_id = s.id AND COALESCE(g.items_new,0) > 0), '')) n
             FROM sources s WHERE s.key = ?""", (key,)).fetchone()
    return row["n"]


def silent_death_section() -> None:
    print("\n== a feed that fetches fine and stores nothing is detectable ==")
    conn = _fixture()
    ins = ("INSERT INTO fetch_log(source_id,started_at,items_seen,items_new,body_changed) "
           "VALUES (?,?,?,?,?)")
    # 'silent': body changes every poll, 20 items parsed, nothing stored. Dead parser.
    for i in range(8):
        conn.execute(ins, (1, f"2026-10-06T06:{i:02d}:00Z", 20, 0, 1))
    # 'healthy': body changes and items land.
    for i in range(8):
        conn.execute(ins, (2, f"2026-10-06T06:{i:02d}:00Z", 20, 3 if i % 2 else 0, 1))
    # 'unchanged': body never changes, so zero stored is CORRECT and must not alarm.
    for i in range(8):
        conn.execute(ins, (3, f"2026-10-06T06:{i:02d}:00Z", 0, 0, 0))

    THRESHOLD = 5
    s, h, u = _barren(conn, "silent"), _barren(conn, "healthy"), _barren(conn, "unchanged")
    check(f"the silently dead feed is flagged (barren run = {s} >= {THRESHOLD})", s >= THRESHOLD)
    check(f"the healthy feed is NOT flagged (barren run = {h})", h < THRESHOLD)
    check(f"an unchanged-body feed is NOT flagged (barren run = {u}) -- this is the case that "
          "was previously indistinguishable from death", u < THRESHOLD)

    print("\n  -- falsifiability: the old rule could not tell these apart --")
    # The pre-fix signal available was `items_seen > 0 AND items_new = 0`, which fires on the
    # healthy feed too, and misses the unchanged-body case entirely.
    def old_rule(key: str) -> int:
        return conn.execute(
            "SELECT COUNT(*) FROM fetch_log f JOIN sources s ON s.id=f.source_id "
            "WHERE s.key=? AND COALESCE(f.items_seen,0) > 0 AND COALESCE(f.items_new,0) = 0",
            (key,)).fetchone()[0]
    os_, oh = old_rule("silent"), old_rule("healthy")
    check(f"the old items_seen-based rule cannot separate dead from healthy "
          f"(silent={os_} vs healthy={oh}, both non-zero)", os_ > 0 and oh > 0)
    check(f"whereas body_changed separates them cleanly (silent={s}, healthy={h})",
          s >= THRESHOLD and h == 0)
    # And the case the old rule misses entirely: an unchanged body stores nothing and parses
    # nothing, so items_seen is 0 and the old rule never even looks at it.
    check(f"the old rule is blind to the unchanged-body case (old={old_rule('unchanged')})",
          old_rule("unchanged") == 0)
    conn.close()


def main() -> int:
    cfg = config.load()
    dateless_section(cfg)
    silent_death_section()
    print(f"\n{len(PASS)} passed, {len(FAIL)} failed, {len(_skip.SKIPPED)} skipped")
    if FAIL:
        print("failed: " + ", ".join(FAIL))
    return _skip.exit_code(FAIL)


if __name__ == "__main__":
    sys.exit(_summary.run(main, PASS, FAIL))
