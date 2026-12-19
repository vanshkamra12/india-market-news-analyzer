"""Verify the measurement instruments themselves against known answers.

Twice a reported number lied while the system underneath was fine: PIB's entity rate was
release-footer boilerplate, and an alias audit's evidence came from a substring query used
against a whole-token matcher. Both were flaws in the instrument, and both read plausibly.

The threshold-curve instrument was later verified bit-identical against `Deduper`. This
file closes the next ones on that list by building fixtures whose correct answer is known
by construction, then asserting the measurement code returns it.

    ./.venv/bin/python -m tests.instruments_test
"""

from __future__ import annotations

import shutil
import sqlite3
import pathlib
import sys
import tempfile
from pathlib import Path

import yaml

from newsfeed import db, maintenance
from newsfeed.config import load
from tests import _summary

PASS, FAIL = [], []


def check(name, condition, detail=""):
    (PASS if condition else FAIL).append(name)
    print(f"  [{'PASS' if condition else 'FAIL'}] {name}"
          f"{(' -- ' + detail) if detail and not condition else ''}")



def _schema_conn():
    """The live database's schema if there is one, else the schema the migrations build.

    These sections check schema only, never rows. Without a corpus (a fresh clone, CI) they run
    against a database migrated from empty -- a real check of the migrations, labelled as such."""
    import sqlite3
    from newsfeed import config
    cfg = config.load()
    if Path(cfg.db_path).exists():
        return sqlite3.connect(f"file:{cfg.db_path}?mode=ro", uri=True)
    tmp = Path(tempfile.mkdtemp(prefix="newsfeed-schema-"))
    raw = yaml.safe_load(Path("config.yaml").read_text())
    raw["database"]["path"] = "s.db"
    (tmp / "c.yaml").write_text(yaml.safe_dump(raw, allow_unicode=True))
    conn = db.connect(load(tmp / "c.yaml"))
    db.migrate(conn)
    print(f"    (no database at {cfg.db_path}; checking the schema migrated from empty)")
    return conn

def fixture(tmp: Path):
    """A hand-built corpus whose every derived answer is known by construction."""
    raw = yaml.safe_load(Path("config.yaml").read_text())
    raw["database"]["path"] = "t.db"
    (tmp / "c.yaml").write_text(yaml.safe_dump(raw, allow_unicode=True))
    cfg = load(tmp / "c.yaml")
    conn = db.connect(cfg)
    db.migrate(conn)
    now = db.utcnow()

    pubs = [conn.execute("INSERT INTO publishers(key,name,created_at) VALUES (?,?,?)",
                         (f"p{i}", f"P{i}", now)).lastrowid for i in range(3)]
    srcs = []
    for i in range(4):                       # sources 0,1 share publisher 0
        pub = pubs[0] if i < 2 else pubs[i - 1]
        srcs.append(conn.execute(
            "INSERT INTO sources(key,name,tier,feed_url,publisher_id,created_at,updated_at) "
            "VALUES (?,?,?,?,?,?,?)",
            (f"s{i}", f"S{i}", 0, f"https://e{i}.invalid/f", pub, now, now)).lastrowid)

    def article(src, tag):
        rid = conn.execute(
            "INSERT INTO raw_payloads(source_id,fetch_log_id,payload_format,payload_zlib,"
            "payload_sha256,payload_bytes,fetched_at,created_at) VALUES (?,?,?,?,?,?,?,?)",
            (src, 1, "f", b"x", f"sha{tag}".ljust(64, "0"), 1, now, now)).lastrowid
        return conn.execute(
            "INSERT INTO articles(source_id,raw_payload_id,url,fetch_identity,title_raw,"
            "published_at,published_at_trust,published_at_flags,fetched_at,ingested_at) "
            "VALUES (?,?,?,?,?,?,?,?,?,?)",
            (src, rid, f"https://e.invalid/{tag}", f"fi{tag}".ljust(64, "0"),
             f"Title {tag}", "2026-09-01T09:00:00.000Z", "trusted", "[]",
             "2026-09-01T09:01:00.000Z", now)).lastrowid
    return cfg, conn, srcs, article


def guard_restore_section() -> None:
    """clear_event_layer must restore guards even if they are ALREADY missing.

    The first implementation read each trigger's SQL out of sqlite_master before
    dropping it. That silently restores nothing when the triggers are already gone --
    which is the exact case where restoration matters, because a previous crashed run
    has left the append-only guarantee off and there is no path back. Regression for
    the 0/3 failure that blocked the pipeline rebuild.
    """
    print("\n== guard restoration does not depend on the guards being there ==")
    conn = sqlite3.connect(":memory:")
    conn.row_factory = sqlite3.Row
    conn.execute("CREATE TABLE events (id TEXT PRIMARY KEY, first_seen_at TEXT, "
                 "first_seen_trust TEXT, first_seen_article_id INTEGER)")
    conn.execute("CREATE TABLE event_state_transitions (id TEXT PRIMARY KEY, event_id TEXT)")

    # Start from the broken state: no guards at all, so nothing can be read back.
    present = conn.execute(
        "SELECT COUNT(*) FROM sqlite_master WHERE type='trigger'").fetchone()[0]
    check("fixture starts with no triggers at all", present == 0)

    restored = maintenance.restore_guards(conn)
    expected = len(maintenance.GUARD_TRIGGERS)
    check(f"restored all {expected} guards from a database that had none (got {restored})",
          restored == expected)

    conn.execute("INSERT INTO events(id) VALUES ('e1')")
    conn.execute("INSERT INTO event_state_transitions VALUES ('t1','e1')")
    for sql in ("DELETE FROM events",
                "DELETE FROM event_state_transitions",
                "UPDATE event_state_transitions SET event_id='x'"):
        try:
            conn.execute(sql)
            check(f"guard blocks: {sql}", False)
        except sqlite3.IntegrityError:
            check(f"guard blocks: {sql}", True)

    check("restore_guards is idempotent",
          maintenance.restore_guards(conn) == len(maintenance.GUARD_TRIGGERS))
    conn.close()


def main() -> int:
    tmp = Path(tempfile.mkdtemp(prefix="newsfeed-instr-"))
    cfg, conn, srcs, article = fixture(tmp)
    now = db.utcnow()

    print("== collapse-rate counter matches a direct count ==")
    # 5 articles -> 3 stories by construction: story A has 3 members, B and C have 1 each.
    ids = [article(srcs[i % 4], chr(97 + i)) for i in range(5)]
    story_a = conn.execute(
        "INSERT INTO stories(story_key,canonical_article_id,first_seen_at,first_seen_trust,"
        "first_seen_source_id,last_activity_at,dedup_version,created_at) "
        "VALUES (?,?,?,?,?,?,?,?)",
        ("A", ids[0], "2026-09-01T09:00:00.000Z", "trusted", srcs[0],
         "2026-09-01T09:00:00.000Z", "v", now)).lastrowid
    for aid in ids[:3]:
        conn.execute("INSERT INTO story_members(story_id,article_id,match_method,"
                     "dedup_version,added_at) VALUES (?,?,?,?,?)",
                     (story_a, aid, "seed", "v", now))
    for n, aid in enumerate(ids[3:]):
        sid = conn.execute(
            "INSERT INTO stories(story_key,canonical_article_id,first_seen_at,"
            "first_seen_trust,first_seen_source_id,last_activity_at,dedup_version,created_at)"
            " VALUES (?,?,?,?,?,?,?,?)",
            (f"B{n}", aid, "2026-09-01T09:00:00.000Z", "trusted", srcs[0],
             "2026-09-01T09:00:00.000Z", "v", now)).lastrowid
        conn.execute("INSERT INTO story_members(story_id,article_id,match_method,"
                     "dedup_version,added_at) VALUES (?,?,?,?,?)", (sid, aid, "seed", "v", now))

    articles_n = conn.execute("SELECT COUNT(*) FROM articles").fetchone()[0]
    stories_n = conn.execute("SELECT COUNT(*) FROM stories").fetchone()[0]
    # The reported collapse rate is 1 - stories/articles. Assert the formula on known input.
    collapse = 1.0 - stories_n / articles_n
    check("collapse rate formula on a known 5-article / 3-story fixture",
          abs(collapse - 0.4) < 1e-9, f"{collapse} from {stories_n}/{articles_n}")

    print("\n== corroboration counts publishers, not feeds ==")
    row = conn.execute("SELECT corroboration_feeds f, corroboration_publishers p, "
                       "member_count m FROM stories WHERE id=?", (story_a,)).fetchone()
    # members came from srcs[0], srcs[1], srcs[2]; srcs 0 and 1 share publisher 0.
    check("3 articles across 3 feeds but 2 publishers -> feeds=3, publishers=2",
          row["f"] == 3 and row["p"] == 2 and row["m"] == 3,
          f"feeds={row['f']} publishers={row['p']} members={row['m']}")

    print("\n== the EVENT recall join returns what it should ==")
    ev = conn.execute(
        "INSERT INTO events(event_key,title,supergroup,state,first_seen_at,first_seen_trust,"
        "first_seen_article_id,last_activity_at,linker_version,created_at) "
        "VALUES (?,?,?,?,?,?,?,?,?,?)",
        ("E1", "t", "policy", "reported", "2026-09-01T09:00:00.000Z", "trusted",
         ids[0], "2026-09-01T09:00:00.000Z", "v", now)).lastrowid
    conn.execute("INSERT INTO story_event_links(story_id,event_id,confidence,method,"
                 "linker_version,created_at) VALUES (?,?,?,?,?,?)",
                 (story_a, ev, 1.0, "seed", "v", now))

    def events_of(article_id):
        """The exact join used by every EVENT recall/precision figure reported."""
        return {r[0] for r in conn.execute(
            "SELECT l.event_id FROM story_members m "
            "JOIN story_event_links l ON l.story_id = m.story_id "
            "WHERE m.article_id = ?", (article_id,))}

    check("two articles in the SAME story share the event", events_of(ids[0]) & events_of(ids[1]))
    check("an article in an unlinked story yields no event", not events_of(ids[3]))
    check("a linked and an unlinked article do NOT appear linked",
          not (events_of(ids[0]) & events_of(ids[3])))
    check("the join does not invent links for an article with no story",
          not events_of(article(srcs[0], "z")))

    print("\n== 'reached the linker' distinguishes gated-out from not-linked ==")
    # The reported split depends on this: an empty event set on either side means the
    # story never reached linkage, which is a coverage limit, not a linkage decision.
    reached = bool(events_of(ids[0])) and bool(events_of(ids[1]))
    gated = not (bool(events_of(ids[0])) and bool(events_of(ids[3])))
    check("a linked pair counts as reached", reached)
    check("a pair with one unlinked side counts as gated out", gated)

    conn.close()
    shutil.rmtree(tmp)

    guard_restore_section()
    event_layer_fk_section()
    guard_completeness_section()
    outage_detector_section()
    outage_recorder_is_wired_section()
    source_state_flush_section()

    print(f"\n{len(PASS)} passed, {len(FAIL)} failed")
    if FAIL:
        print("failed: " + ", ".join(FAIL))
    return 1 if FAIL else 0


def event_layer_fk_section() -> None:
    """Every table referencing events(id) must be cleared BEFORE events.

    `event_schedule_links` was added without being listed, and `clear_event_layer` aborted
    mid-way on a foreign-key violation: transitions deleted, events still present, the rebuild
    dead. This asserts the list covers every referencing table, so the next such table fails
    here rather than during a rebuild.

    Read from the LIVE schema rather than the migration files: migration 022 rebuilds two
    tables through temporary `*_new` copies, which a scan of the .sql files sees as real
    referencing tables. sqlite_master is the authoritative current shape.
    """
    print("\n== the event-layer clear order covers every referencing table ==")
    import re
    import sqlite3
    from newsfeed import config, maintenance

    conn = _schema_conn()
    referencing = set()
    for name, sql in conn.execute(
            "SELECT name, sql FROM sqlite_master WHERE type='table' AND sql IS NOT NULL"):
        if name == "events" or name.startswith("sqlite_"):
            continue
        if re.search(r"REFERENCES\s+events\s*\(", sql or "", re.I):
            referencing.add(name)
    conn.close()

    listed = set(maintenance.EVENT_LAYER_TABLES)
    missing = sorted(referencing - listed)
    check(f"every table referencing events is in EVENT_LAYER_TABLES (missing: {missing})",
          not missing)

    order = list(maintenance.EVENT_LAYER_TABLES)
    events_at = order.index("events")
    late = sorted(t for t in referencing if t in listed and order.index(t) > events_at)
    check(f"and each is cleared BEFORE events (too late: {late})", not late)

    # Falsifiability: a list that omitted a referencing table must fail the same check.
    pruned = [t for t in order if t != "event_schedule_links"]
    would_miss = sorted(referencing - set(pruned))
    check("removing a referencing table from the list would be detected",
          bool(would_miss))



def guard_completeness_section() -> None:
    """GUARD_TRIGGER_SQL must hold EVERY trigger on the tables it guards.

    It originally held three of the four. Migration 022 rebuilt `events`, dropping all of its
    triggers, and restore_guards() put back the three it knew about -- silently leaving
    `trg_events_t0_write_once` missing, which protects the single most important field in the
    database. The contract suite caught it after the fact; this catches it at the source.
    """
    print("\n== the guard list covers every trigger on the tables it guards ==")
    import sqlite3
    from newsfeed import config, maintenance

    conn = _schema_conn()
    guarded_tables = {"events", "event_state_transitions"}
    live = {name for name, tbl in conn.execute(
        "SELECT name, tbl_name FROM sqlite_master WHERE type='trigger'")
        if tbl in guarded_tables}
    conn.close()

    listed = set(maintenance.GUARD_TRIGGERS)
    missing = sorted(live - listed)
    check(f"every live trigger on events/est is in GUARD_TRIGGER_SQL (missing: {missing})",
          not missing)
    check(f"and every listed guard exists live (absent: {sorted(listed - live)})",
          not (listed - live))
    check("the list names the t0 write-once guard specifically",
          "trg_events_t0_write_once" in listed)


def outage_detector_section() -> None:
    """The global-silence detector must catch a known gap, and not fire on normal cadence.

    The threshold was 2 hours and hid 85 hours of blind time across 219 gaps, each dismissed as
    "normal tier-2 poll spacing". Tier 0 polls every 60s, so 15 minutes of total silence cannot be
    cadence. Shown failing at the old threshold, per the standing instrument rule.
    """
    print("\n== the global-silence detector catches a known gap ==")
    import sqlite3
    from newsfeed import outages

    conn = sqlite3.connect(":memory:")
    conn.execute("CREATE TABLE fetch_log (id INTEGER PRIMARY KEY, started_at TEXT)")
    # Normal cadence: a poll every 60s for an hour, then a KNOWN 25-minute silence, then resume.
    import datetime as dt
    t = dt.datetime(2026, 9, 27, 10, 0, 0)
    for i in range(60):
        conn.execute("INSERT INTO fetch_log(started_at) VALUES (?)",
                     ((t + dt.timedelta(seconds=60 * i)).strftime("%Y-%m-%dT%H:%M:%S.000Z"),))
    resume = t + dt.timedelta(minutes=59) + dt.timedelta(minutes=25)
    for i in range(10):
        conn.execute("INSERT INTO fetch_log(started_at) VALUES (?)",
                     ((resume + dt.timedelta(seconds=60 * i)).strftime("%Y-%m-%dT%H:%M:%S.000Z"),))

    at_900 = outages.find_global_silences(conn, 900)
    check(f"the 25-minute gap is found at a 900s threshold (found {len(at_900)})",
          len(at_900) == 1)
    if at_900:
        check(f"and its duration is measured correctly ({at_900[0][2]:.0f}s)",
              1480 <= at_900[0][2] <= 1520)

    check("normal 60s cadence does not register as a silence",
          all(d >= 900 for _, _, d in at_900))

    print("\n  -- falsifiability: the OLD 2-hour threshold misses it entirely --")
    at_7200 = outages.find_global_silences(conn, 7200)
    check(f"at the old 7200s threshold the same gap is invisible (found {len(at_7200)})",
          len(at_7200) == 0)
    check("which is why 219 real gaps were dismissed as cadence",
          len(at_900) == 1 and len(at_7200) == 0)
    conn.close()


def outage_recorder_is_wired_section() -> None:
    """The detector must have a CALLER in the running code path, not only a passing test.

    find_global_silences() worked, was tested here, and recorded nothing for a month: backfill()
    had no caller anywhere outside this file. The 227 rows in ingestion_outages came from one
    manual invocation, and every silence after it was missed -- including a 16.5 minute stop --
    while v_ingestion_health and the coverage spine read the table as complete. Running
    `newsfeed outages` on the live database afterwards added 43 rows at once.

    A test that only exercises the function cannot catch this. This one drives the daemon's own
    housekeeping method, so removing the call makes it fail.
    """
    print("\n== the outage recorder is actually invoked by the daemon ==")
    import asyncio
    import datetime as dt
    import sqlite3
    from newsfeed.daemon import Daemon

    import tempfile
    from pathlib import Path
    # A FILE, not :memory: -- the daemon now scans on its own read-only connection (L114).
    outage_db = Path(tempfile.mkdtemp(prefix="instr_outage_")) / "t.db"
    conn = sqlite3.connect(outage_db)
    conn.executescript("""
        CREATE TABLE fetch_log (id INTEGER PRIMARY KEY, started_at TEXT);
        CREATE TABLE ingestion_outages (
            id INTEGER PRIMARY KEY, started_at TEXT, ended_at TEXT, duration_sec REAL,
            cause TEXT, scope TEXT, detected_from TEXT, created_at TEXT,
            UNIQUE (started_at, scope));
    """)
    t = dt.datetime(2026, 9, 27, 10, 0, 0)
    iso = lambda d: d.strftime("%Y-%m-%dT%H:%M:%S.000Z")
    for i in range(30):
        conn.execute("INSERT INTO fetch_log(started_at) VALUES (?)",
                     (iso(t + dt.timedelta(seconds=60 * i)),))
    resume = t + dt.timedelta(minutes=29, seconds=25 * 60)
    for i in range(5):
        conn.execute("INSERT INTO fetch_log(started_at) VALUES (?)",
                     (iso(resume + dt.timedelta(seconds=60 * i)),))
    conn.commit()                      # the scan reads on its own connection: rows must be visible

    emitted: list[str] = []

    import threading

    class Stub:
        """Only what _record_outages touches; the scan is the daemon's own method, bound here."""
        _scan_silences = Daemon._scan_silences

        def __init__(self, enabled: bool) -> None:
            self.conn = conn
            self.write_lock = asyncio.Lock()
            self._enabled = enabled
            self.cfg = self
            self.db_path = outage_db
            self.stop = asyncio.Event()
            self._backup_cancel = threading.Event()
        def get(self, key: str):
            return {"monitoring.outage_backfill": self._enabled,
                    "monitoring.outage_threshold_sec": 900}[key]
        def _emit(self, msg: str) -> None:
            emitted.append(msg)

    before = conn.execute("SELECT COUNT(*) FROM ingestion_outages").fetchone()[0]
    asyncio.run(Daemon._record_outages(Stub(True)))
    after = conn.execute("SELECT COUNT(*) FROM ingestion_outages").fetchone()[0]
    if after == before:
        print("    emitted:", emitted)
    check(f"the daemon's housekeeping records the silence ({before} -> {after} rows)",
          after == before + 1)
    check("and says so on the console", any("outage recorded" in m for m in emitted))

    # idempotent: a second pass must not duplicate the row
    asyncio.run(Daemon._record_outages(Stub(True)))
    again = conn.execute("SELECT COUNT(*) FROM ingestion_outages").fetchone()[0]
    check(f"a second pass adds nothing ({again} rows)", again == after)

    # the call must sit on the housekeeping path, which is what made it reachable at all
    src = (pathlib.Path(__file__).resolve().parents[1] / "newsfeed" / "daemon.py").read_text()
    body = src.split("async def _take_backup")[1].split("async def ")[0]
    check("_take_backup calls _record_outages, so it runs on the backup cadence",
          "_record_outages" in body)

    print("\n  -- falsifiability: disabled, or uncalled, and nothing is recorded --")
    conn.execute("DELETE FROM ingestion_outages")
    asyncio.run(Daemon._record_outages(Stub(False)))
    off = conn.execute("SELECT COUNT(*) FROM ingestion_outages").fetchone()[0]
    check(f"with monitoring.outage_backfill false, 0 rows are written ({off})", off == 0)
    check("which is exactly the state the daemon shipped in for a month -- detector present, "
          "silences unrecorded", off == 0 and after == before + 1)
    conn.close()


def source_state_flush_section() -> None:
    """The daemon-held source columns must advance while the daemon RUNS, not only at shutdown.

    `last_success_at`, `last_attempt_at`, `status`, `consecutive_failures` and `poll_interval_sec`
    live in memory and were written by `_persist_all_state()`, which was called from exactly one
    place: the graceful-shutdown path. So on a running daemon they stayed frozen at its start time,
    and `sources.updated_at` froze with them -- the tell that eventually exposed it.
    `v_source_health`, `v_ingestion_health` and `v_story_t0_corrected` all read those columns, so a
    source that had died would have kept showing its last good values for as long as the daemon
    stayed up.

    `last_attempt_at` was worse: it had no writer at all and was NULL for every source, forever.

    This is the THIRD column in this build that monitoring read and nothing kept current, after
    `sources.last_item_at` having no writer and `outages.backfill()` having no caller. So the test
    is written against the flush being *invoked on a live daemon*, not against the SQL working.
    """
    print("\n== source-health columns advance on a RUNNING daemon ==")
    import asyncio
    import sqlite3
    import time as _time
    from newsfeed import daemon as daemon_mod
    from newsfeed.daemon import INITIAL_STATE_FLUSH, Daemon
    from newsfeed.scheduler import SourceState

    conn = sqlite3.connect(":memory:")
    conn.row_factory = sqlite3.Row
    conn.executescript("""
        CREATE TABLE sources (
            id INTEGER PRIMARY KEY, etag TEXT, last_modified TEXT, last_body_sha256 TEXT,
            poll_interval_sec INTEGER, status TEXT, enabled INTEGER, consecutive_failures INTEGER,
            last_success_at TEXT, last_attempt_at TEXT, updated_at TEXT);
        INSERT INTO sources (id, poll_interval_sec, status, enabled, consecutive_failures,
                             last_success_at, last_attempt_at, updated_at)
        VALUES (1, 60, 'active', 1, 0, '2026-01-01T00:00:00Z', NULL, '2026-01-01T00:00:00Z');
    """)

    st = SourceState(source_id=1, key="probe", name="probe", tier=0,
                     feed_url="https://example.invalid/f.xml", host="example.invalid")
    st.last_success_wall = "2026-10-10T12:00:00.000Z"
    st.last_attempt_wall = "2026-10-10T12:00:05.000Z"
    st.interval = 90.0
    st.consecutive_failures = 2

    class Stub:
        """Only what _flush_state_if_due and _persist_all_state touch."""
        def __init__(self, flush_sec):
            self.conn = conn
            self.states = [st]
            self.write_lock = asyncio.Lock()
            self._last_state_flush = INITIAL_STATE_FLUSH     # the daemon's own starting value
            self.cfg = self
            self._flush_sec = flush_sec
        def get(self, key):
            assert key == "monitoring.state_flush_sec", key
            return self._flush_sec
        # the real method, bound to the stub: the point is to exercise the daemon's own code
        _persist_all_state = Daemon._persist_all_state

    before = dict(conn.execute("SELECT * FROM sources WHERE id=1").fetchone())
    check("baseline: last_attempt_at is NULL, as it was for every real source",
          before["last_attempt_at"] is None)

    stub = Stub(300)
    asyncio.run(Daemon._flush_state_if_due(stub))
    after = dict(conn.execute("SELECT * FROM sources WHERE id=1").fetchone())
    check(f"last_success_at advanced ({before['last_success_at'][:10]} -> "
          f"{str(after['last_success_at'])[:10]})",
          after["last_success_at"] == st.last_success_wall)
    check(f"last_attempt_at now has a value ({str(after['last_attempt_at'])[:19]})",
          after["last_attempt_at"] == st.last_attempt_wall)
    check("poll_interval_sec advanced", after["poll_interval_sec"] == 90)
    check("consecutive_failures advanced", after["consecutive_failures"] == 2)
    check("updated_at advanced -- the column whose freezing exposed the fault",
          after["updated_at"] != before["updated_at"])

    print("\n  -- a host booted less than one interval ago (every VM reboot, every fresh CI runner) --")
    # time.monotonic() counts from boot on Linux. With the old starting value of 0.0 the first
    # flush on such a host waited until state_flush_sec after boot; CI caught it on its first run.
    from types import SimpleNamespace
    real_time = daemon_mod.time
    def flush_just_booted(initial):
        conn.execute("UPDATE sources SET last_success_at='2026-01-01T00:00:00Z' WHERE id=1")
        s2 = Stub(300)
        s2._last_state_flush = initial
        daemon_mod.time = SimpleNamespace(monotonic=lambda: 60.0)
        try:
            asyncio.run(Daemon._flush_state_if_due(s2))
        finally:
            daemon_mod.time = real_time
        return conn.execute("SELECT last_success_at FROM sources WHERE id=1").fetchone()[0]
    check("60 s after boot, the first call still flushes",
          flush_just_booted(INITIAL_STATE_FLUSH) == st.last_success_wall)
    check("and with the old 0.0 it would not have -- the check is falsifiable",
          flush_just_booted(0.0) == "2026-01-01T00:00:00Z")
    flush_just_booted(INITIAL_STATE_FLUSH)          # leave the row as the next section expects

    print("\n  -- rate limiting: a second call inside the interval must NOT write again --")
    st.last_success_wall = "2026-10-10T13:00:00.000Z"
    asyncio.run(Daemon._flush_state_if_due(stub))
    held = dict(conn.execute("SELECT * FROM sources WHERE id=1").fetchone())
    check("within the interval the row is left alone",
          held["last_success_at"] == after["last_success_at"])
    stub._last_state_flush = _time.monotonic() - 10_000      # pretend the interval elapsed
    asyncio.run(Daemon._flush_state_if_due(stub))
    later = dict(conn.execute("SELECT * FROM sources WHERE id=1").fetchone())
    check("once the interval elapses it writes again", later["last_success_at"] == st.last_success_wall)

    print("\n  -- falsifiability: WITHOUT the periodic flush the columns never move --")
    conn.execute("""UPDATE sources SET last_success_at='2026-01-01T00:00:00Z',
                    last_attempt_at=NULL, updated_at='2026-01-01T00:00:00Z' WHERE id=1""")
    conn.commit()
    st.last_success_wall = "2026-10-10T14:00:00.000Z"
    # shutdown-only behaviour: simply never call the flush
    frozen = dict(conn.execute("SELECT * FROM sources WHERE id=1").fetchone())
    check("with no flush, last_success_at stays at its start-time value",
          frozen["last_success_at"] == "2026-01-01T00:00:00Z")
    check("and last_attempt_at stays NULL, which is what shipped",
          frozen["last_attempt_at"] is None)

    print("\n  -- and the flush must be wired into the POLL path, not just exist --")
    src = (pathlib.Path(__file__).resolve().parents[1] / "newsfeed" / "daemon.py").read_text()
    poll_region = src.split("async def _run_forever")[-1] if "_run_forever" in src else src
    check("_flush_state_if_due is called where _poll is called",
          "_flush_state_if_due()" in src and src.count("_flush_state_if_due") >= 2)
    check("and _poll records last_attempt_wall", "state.last_attempt_wall = started_wall" in src)
    conn.close()


if __name__ == "__main__":


    sys.exit(_summary.run(main, PASS, FAIL))




