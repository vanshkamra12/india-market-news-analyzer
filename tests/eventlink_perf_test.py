"""The fast event linker must produce exactly what the slow one did.

`events link --rebuild` was made faster in four ways, none of which may change a byte of output:

  1. writes are grouped into transactions (the connection is autocommit, so every INSERT was
     its own commit),
  2. the candidate-event window is kept in memory instead of re-queried with a full scan of
     `events` for every story,
  3. state detection scans states from the most advanced down, one alternation per state,
  4. timestamp parsing is memoised.

The reference here is the ORIGINAL implementation of each (autocommit, the SQL window query,
the forward detect_state loop). Both linkers run over the same deterministic synthetic corpus and
every table the linker writes is compared as sorted rows, wall-clock columns excluded.

The comparison is itself shown to fail (falsifiability section): deliberately broken variants of
each optimisation must be caught. A comparison that cannot go red proves nothing.

    ./.venv/bin/python -m tests.eventlink_perf_test
"""
from __future__ import annotations

import hashlib
import json
import random
import shutil
import sqlite3
import sys
import tempfile
from datetime import datetime, timedelta, timezone
from pathlib import Path

import yaml

from newsfeed import db
from newsfeed.config import load
from newsfeed.eventlink import EventLinker
from tests import _summary

PASS: list[str] = []
FAIL: list[str] = []

# Tables the linker writes (maintenance.EVENT_LAYER_TABLES, plus what a run adds), and the
# wall-clock columns excluded from comparison. Everything else is compared.
TABLES = ("events", "story_event_links", "candidate_links", "event_state_transitions",
          "event_schedule_links", "gate_rejections", "df_share_snapshots", "df_share_values",
          "candidate_decision_conflicts", "event_merges", "event_t0_revisions")
WALL = {"created_at", "detected_at"}


def check(name: str, ok: bool, detail: str = "") -> None:
    (PASS if ok else FAIL).append(name)
    print(f"  [{'PASS' if ok else 'FAIL'}] {name}{(' -- ' + detail) if detail and not ok else ''}")


# ----------------------------------------------------------------------------- references

class LegacyLinker(EventLinker):
    """The pre-optimisation behaviour, kept verbatim as the oracle."""

    def _candidate_events(self, supergroup, first_seen_at):
        return self.conn.execute(
            "SELECT * FROM events WHERE supergroup=? AND superseded_by IS NULL "
            "AND julianday(?) - julianday(last_activity_at) <= ? ORDER BY id",
            (supergroup, first_seen_at, self.max_gap)).fetchall()

    def _run_stories(self, stories, report, cache_ent, cache_anc):
        # autocommit: no explicit transaction at all
        self._link_stories(stories, report, cache_ent, cache_anc, own_txn=False)
        self._flush_rejections()
        if self._must_link:
            self.apply_must_links(report)
        return report

    def detect_state(self, text):
        best = self.initial_state
        for state in list(self.cfg.get("event_states.states")):
            if any(v.search(text) for v in self.state_vetoes.get(state, ())):
                continue
            for pattern in self.state_rules.get(state, ()):
                if pattern.search(text):
                    best = state
                    break
        return best


# ----------------------------------------------------------------------------- corpus

TEMPLATES = (
    "{co} announced a new expansion plan",
    "{co} may consider a stake sale, sources said",
    "{co} analysts revised target price after results",           # vetoed `amended`
    "{co} notification issued vide circular, comes into force",    # official
    "{co} norms revised vide order, amended with effect from",     # amended
    "{co} scheme withdrawn and rolled back",                       # reversed
    "{co} policy implemented, now in effect",                      # implemented
    "{co} shares ahead of the decision, what to expect",           # anticipated
    "{co} quarterly update",                                       # initial
    "{co} Revised Estimate partially revised, hereby extends the deadline",  # veto + rule
)


def build_corpus(path: Path, cfg, n_stories: int = 700) -> None:
    rng = random.Random(20261229)
    conn = db.connect(cfg)
    db.migrate(conn)
    now = db.utcnow()
    src = conn.execute(
        "INSERT INTO sources(key,name,tier,feed_url,created_at,updated_at) VALUES (?,?,?,?,?,?)",
        ("s1", "S1", 0, "https://e.invalid/f", now, now)).lastrowid
    raw = conn.execute(
        "INSERT INTO raw_payloads(source_id,payload_format,payload_zlib,payload_sha256,"
        "payload_bytes,fetched_at,created_at) VALUES (?,?,?,?,?,?,?)",
        (src, "f", b"x", "a" * 64, 1, now, now)).lastrowid
    ent = [conn.execute(
        "INSERT INTO entities(kind,symbol,name,idf,active,source,updated_at) "
        "VALUES (?,?,?,?,1,'t',?)",
        ("listed_company", f"SYM{i}", f"Company{i}", 5.0 + (i % 3), now)).lastrowid
        for i in range(110)]
    geo = conn.execute(
        "INSERT INTO entities(kind,symbol,name,idf,active,source,updated_at) "
        "VALUES ('geography','GEO','Atlantis',6.0,1,'t',?)", (now,)).lastrowid
    families = sorted({f for fs in cfg.get("linkage.supergroups").values() for f in fs})
    tagv = cfg.version_of("taxonomy")
    exv = cfg.get("documents.extractor_version")
    base = datetime(2026, 1, 1, tzinfo=timezone.utc)
    t = base
    for i in range(n_stories):
        # Irregular spacing, with some stories exactly N whole days after an earlier one so the
        # max_gap_days boundary is exercised, and some sharing the same instant.
        step = rng.choice((0, 0, 1800, 3600, 3 * 3600, 6 * 3600, 86400))
        t = t + timedelta(seconds=step)
        ts = t.strftime("%Y-%m-%dT%H:%M:%S.000Z")
        co = 0 if rng.random() < 0.25 else rng.randrange(1, 14)   # entity 0 is common: df too high
        title = rng.choice(TEMPLATES).format(co=f"Company{co}")
        aid = conn.execute(
            "INSERT INTO articles(source_id,raw_payload_id,url,fetch_identity,title_raw,"
            "summary_raw,published_at,published_at_trust,published_at_flags,fetched_at,"
            "ingested_at) VALUES (?,?,?,?,?,?,?,?,?,?,?)",
            (src, raw, f"https://e.invalid/{i}", hashlib.sha256(str(i).encode()).hexdigest(),
             title, rng.choice((None, "summary text")), ts, "trusted", "[]", ts, now)).lastrowid
        if i % 7 == 0:
            conn.execute(
                "INSERT INTO article_body_text(article_id,extractor_version,body_text,"
                "body_chars,created_at) VALUES (?,?,?,?,?)",
                (aid, exv, "the board announced it, effective immediately, hereby directs", 55,
                 now))
        fam = families[co % len(families)] if rng.random() < 0.85 else rng.choice(families)
        if rng.random() > 0.03:          # the rest have no family: refused as no_supergroup
            conn.execute(
                "INSERT INTO article_tags(article_id,tag,tag_type,score,tagger_version) "
                "VALUES (?,?,?,?,?)", (aid, fam, "event_family", 2.0, tagv))
        picks = {ent[co]}
        if rng.random() < 0.3:
            picks.add(ent[14 + rng.randrange(0, 96)])
        if rng.random() < 0.02:
            picks = {geo}              # a topical kind alone: refused as non_gating_kinds_only
        if rng.random() < 0.04:
            picks = set()              # no specific entity at all
        for e in picks:
            conn.execute(
                "INSERT OR IGNORE INTO article_entities(article_id,entity_id,match_method,"
                "match_text,confidence,tagger_version) VALUES (?,?,?,?,?,?)",
                (aid, e, "specific", "x", 1.0, "t"))
        if i % 5 == 0:
            conn.execute(
                "INSERT INTO article_anchors(article_id,anchor_type,anchor_norm,anchor_raw,"
                "extractor_version) VALUES (?,?,?,?,?)",
                (aid, "other", f"anchor{co % 9}", "x", "t"))
        conn.execute(
            "INSERT INTO article_subjects(article_id,multi_subject,reason,entity_count,"
            "tagger_version,created_at) VALUES (?,?,?,?,?,?)",
            (aid, 1 if i % 13 == 0 else 0, "r" if i % 13 == 0 else None, 2, "t", now))
        sid = conn.execute(
            "INSERT INTO stories(story_key,canonical_article_id,first_seen_at,first_seen_trust,"
            "first_seen_source_id,last_activity_at,dedup_version,created_at) "
            "VALUES (?,?,?,?,?,?,?,?)",
            (f"k{i}", aid, ts, "trusted", src, ts, "v", now)).lastrowid
        conn.execute(
            "INSERT INTO story_members(story_id,article_id,match_method,dedup_version,added_at) "
            "VALUES (?,?,?,?,?)", (sid, aid, "seed", "v", now))
    # Padding articles with no entities, so entity df shares fall under the gate threshold for
    # most entities and above it for a few: both verdict paths get exercised.
    for j in range(5000):
        conn.execute(
            "INSERT INTO articles(source_id,raw_payload_id,url,fetch_identity,title_raw,"
            "published_at,published_at_trust,published_at_flags,fetched_at,ingested_at) "
            "VALUES (?,?,?,?,?,?,?,?,?,?)",
            (src, raw, f"https://pad.invalid/{j}", hashlib.sha256(f"p{j}".encode()).hexdigest(),
             "padding", "2026-01-01T00:00:00.000Z", "trusted", "[]",
             "2026-01-01T00:00:00.000Z", now))
    conn.close()


def _cfg(tmp: Path, name: str):
    raw = yaml.safe_load(Path("config.yaml").read_text())
    raw["database"]["path"] = str(tmp / f"{name}.db")
    p = tmp / f"{name}.yaml"
    p.write_text(yaml.safe_dump(raw))
    return load(p)


def digest(path: Path) -> dict:
    c = sqlite3.connect(path)
    out = {}
    for t in TABLES:
        cols = [r[1] for r in c.execute(f'PRAGMA table_info("{t}")') if r[1] not in WALL]
        rows = sorted(json.dumps(r, default=str) for r in c.execute(
            f'SELECT {",".join(cols)} FROM "{t}"'))
        h = hashlib.sha256("\n".join(rows).encode()).hexdigest()
        out[t] = (len(rows), h)
    c.close()
    return out


def run_linker(cls, tmp: Path, name: str, template: Path, *, rebuild=True, setup=None,
               patch=None) -> dict:
    shutil.copy(template, tmp / f"{name}.db")
    cfg = _cfg(tmp, name)
    conn = db.connect(cfg)
    try:
        if setup:
            setup(conn)
        linker = cls(cfg, conn)
        if patch:
            patch(linker)
        linker.run(rebuild=rebuild)
        left_open = conn.in_transaction
    finally:
        conn.close()
    d = digest(tmp / f"{name}.db")
    d["_in_transaction"] = left_open
    return d


def diff(a: dict, b: dict) -> list[str]:
    return [t for t in TABLES if a[t] != b[t]]


# ----------------------------------------------------------------------------- broken variants

class StaleWindowLinker(EventLinker):
    """Falsifiability: the in-memory window never learns that an event was just active."""

    def _link(self, f, s, report):
        saved = self._event_entry_by_id[s.event_id]["last_activity_at"]
        saved_jd = self._event_entry_by_id[s.event_id]["_jd"]
        super()._link(f, s, report)
        self._event_entry_by_id[s.event_id]["last_activity_at"] = saved
        self._event_entry_by_id[s.event_id]["_jd"] = saved_jd


class NoNewEventsLinker(EventLinker):
    """Falsifiability: events created during the run never enter the window."""

    def _create_event(self, f, report):
        eid = super()._create_event(f, report)
        self._events_by_sg[f.supergroup].pop()
        return eid


class OffByOneWindowLinker(EventLinker):
    """Falsifiability: window boundary `<` instead of `<=`."""

    def _candidate_events(self, supergroup, first_seen_at):
        jd_now = self._jd(first_seen_at)
        return [e for e in self._events_by_sg.get(supergroup, ())
                if e["_jd"] is not None and jd_now - e["_jd"] < self.max_gap]


class VetoIgnoredLinker(EventLinker):
    """Falsifiability: the veto is applied to the wrong direction (never vetoes)."""

    def detect_state(self, text):
        if "_state_rule_any" not in self.__dict__:
            self._build_state_tables()
        self._state_veto_any = {}
        return super().detect_state(text)


class ForwardFirstLinker(EventLinker):
    """Falsifiability: scans least-advanced first and stops at the first hit."""

    def detect_state(self, text):
        if "_state_rule_any" not in self.__dict__:
            self._build_state_tables()
        for state in self._state_order:
            rule = self._state_rule_any.get(state)
            if rule is not None and rule.search(text):
                veto = self._state_veto_any.get(state)
                if not (veto is not None and veto.search(text)):
                    return state
        return self.initial_state


def main() -> int:
    tmp = Path(tempfile.mkdtemp(prefix="newsfeed-eventperf-"))
    try:
        template = tmp / "template.db"
        cfg0 = _cfg(tmp, "template")
        build_corpus(template, cfg0)

        print("== optimised == original, from empty (rebuild) ==")
        ref = run_linker(LegacyLinker, tmp, "legacy", template)
        new = run_linker(EventLinker, tmp, "new", template)
        events, links, cands, rej = (ref[t][0] for t in
                                     ("events", "story_event_links", "candidate_links",
                                      "gate_rejections"))
        print(f"     corpus yields {events} events, {links} links, {cands} candidates, "
              f"{rej} gate rejections")
        # The corpus has to be rich enough for the comparison to mean something.
        check("the synthetic corpus exercises every branch (events, links, candidates, rejections)",
              events > 30 and links > events and cands > 20 and rej > 100,
              f"{events}/{links}/{cands}/{rej}")
        states = {r[0] for r in sqlite3.connect(tmp / "legacy.db").execute(
            "SELECT DISTINCT to_state FROM event_state_transitions")}
        check("the corpus drives at least five distinct states", len(states) >= 5, str(states))
        check("every linker-written table is identical (sorted rows, wall clock excluded)",
              diff(ref, new) == [], str(diff(ref, new)))
        check("the optimised run leaves no transaction open", new["_in_transaction"] is False)

        print("\n== chunk size does not matter ==")
        def small_chunks(linker):
            linker.COMMIT_EVERY = 1
        tiny = run_linker(EventLinker, tmp, "tiny", template, patch=small_chunks)
        check("committing after every story gives the same tables",
              diff(ref, tiny) == [], str(diff(ref, tiny)))

        print("\n== the window agrees with the SQL it replaced, on a real event layer ==")
        shutil.copy(tmp / "new.db", tmp / "probe.db")
        pcfg = _cfg(tmp, "probe")
        pconn = db.connect(pcfg)
        victim = pconn.execute("SELECT id FROM events ORDER BY id LIMIT 1 OFFSET 3").fetchone()[0]
        pconn.execute("UPDATE events SET superseded_by=(SELECT MIN(id) FROM events WHERE id<>?) "
                      "WHERE id=?", (victim, victim))
        probe = EventLinker(pcfg, pconn)
        probe._load_event_window()
        oracle = LegacyLinker(pcfg, pconn)
        stamps = [r[0] for r in pconn.execute("SELECT DISTINCT last_activity_at FROM events")]
        stamps += [r[0] for r in pconn.execute("SELECT first_seen_at FROM stories "
                                               "ORDER BY id LIMIT 80")]
        # the exact max_gap boundary: every event's last activity plus the gap, +/- a second
        gap = int(probe.max_gap)
        for ts in stamps[:60]:
            dt = datetime.strptime(ts.rstrip("Z"), "%Y-%m-%dT%H:%M:%S.%f")
            for delta in (-1, 0, 1):
                stamps.append((dt + timedelta(days=gap, seconds=delta)
                               ).strftime("%Y-%m-%dT%H:%M:%S.000Z"))
        sgs = [r[0] for r in pconn.execute("SELECT DISTINCT supergroup FROM events")] + ["nope"]
        bad, nonempty = 0, 0
        for sg in sgs:
            for ts in stamps:
                want = [r["id"] for r in oracle._candidate_events(sg, ts)]
                got = [e["id"] for e in probe._candidate_events(sg, ts)]
                bad += want != got
                nonempty += bool(want)
        check(f"{len(sgs) * len(stamps)} (supergroup, time) probes return the same event ids, "
              f"in the same order", bad == 0, f"{bad} differ")
        check("the probes include non-empty windows and a superseded event",
              nonempty > 100 and victim not in {e["id"] for v in probe._events_by_sg.values()
                                                for e in v})
        broken = OffByOneWindowLinker(pcfg, pconn)
        broken._load_event_window()
        off = sum([e["id"] for e in broken._candidate_events(sg, ts)]
                  != [r["id"] for r in oracle._candidate_events(sg, ts)]
                  for sg in sgs for ts in stamps)
        check("FALSIFIABILITY: a `<` instead of `<=` window is caught by the boundary probes",
              off > 0, "no probe sits exactly on the boundary")
        pconn.close()

        print("\n== a failure mid-run rolls the open chunk back, and leaves no transaction ==")
        shutil.copy(template, tmp / "boom.db")
        bcfg = _cfg(tmp, "boom")
        conn = db.connect(bcfg)

        class Boom(EventLinker):
            n = 0

            def features(self, story):
                Boom.n += 1
                if Boom.n == 250:
                    raise RuntimeError("injected")
                return super().features(story)
        try:
            Boom(bcfg, conn).run(rebuild=True)
            raised = False
        except RuntimeError:
            raised = True
        check("the injected failure propagates", raised)
        check("the failed run leaves no transaction open", conn.in_transaction is False)
        done = conn.execute("SELECT COUNT(DISTINCT story_id) FROM story_event_links").fetchone()[0]
        check("only whole committed chunks survive (500-story chunks: none before story 250)",
              done == 0, f"{done} stories linked")
        conn.close()

        print("\n== a concurrent writer during a chunk does not crash the linker ==")
        # Review of 1d6ec10: with a deferred BEGIN the chunk's first read takes a snapshot; if another
        # connection commits before the chunk's first write, that write fails at once with
        # SQLITE_BUSY_SNAPSHOT (busy_timeout does not apply). BEGIN IMMEDIATE holds the write lock,
        # so the OTHER writer waits instead and the linker completes.
        shutil.copy(template, tmp / "concurrent.db")
        ccfg = _cfg(tmp, "concurrent")
        conn = db.connect(ccfg)
        other = sqlite3.connect(str(tmp / "concurrent.db"), timeout=0.2, isolation_level=None)
        seen = {"blocked": 0, "committed": 0}

        class Interleaved(EventLinker):
            n = 0

            def features(self, story):
                Interleaved.n += 1
                result = super().features(story)   # the chunk has READ: its snapshot is taken
                if Interleaved.n == 1:              # ...and has not yet written anything
                    try:
                        other.execute("UPDATE sources SET updated_at=updated_at WHERE id=(SELECT MIN(id) FROM sources)")
                        seen["committed"] += 1
                    except sqlite3.OperationalError:
                        seen["blocked"] += 1
                return result
        try:
            Interleaved(ccfg, conn).run(rebuild=True)
            crashed = None
        except sqlite3.OperationalError as exc:
            crashed = exc
        other.close()
        check(f"the linker completes with another connection writing mid-chunk ({crashed!r}, {seen})",
              crashed is None)
        check("the other writer was made to wait (the linker held the write lock)",
              seen["blocked"] == 1 and seen["committed"] == 0)
        conn.close()

        print("\n== FALSIFIABILITY: each optimisation, broken, is caught by this comparison ==")
        for cls, why in ((StaleWindowLinker, "window never sees last_activity_at advance"),
                         (NoNewEventsLinker, "events created mid-run are invisible"),
                         (VetoIgnoredLinker, "state vetoes ignored"),
                         (ForwardFirstLinker, "states scanned in the wrong order")):
            bad = run_linker(cls, tmp, f"bad_{cls.__name__}", template)
            check(f"{cls.__name__} ({why}) is detected", diff(ref, bad) != [],
                  "comparison stayed green on a broken linker")
        # And the comparison is not blind to a single changed value.
        shutil.copy(tmp / "new.db", tmp / "perturbed.db")
        c = sqlite3.connect(tmp / "perturbed.db")
        c.execute("UPDATE candidate_links SET confidence = confidence + 1e-9 WHERE id = "
                  "(SELECT MIN(id) FROM candidate_links)")
        c.commit()
        c.close()
        check("a one-row, 1e-9 perturbation turns the comparison red",
              diff(ref, digest(tmp / "perturbed.db")) == ["candidate_links"])
    finally:
        shutil.rmtree(tmp, ignore_errors=True)

    print(f"\n{len(PASS)} passed, {len(FAIL)} failed")
    return 1 if FAIL else 0


if __name__ == "__main__":
    sys.exit(_summary.run(main, PASS, FAIL))
