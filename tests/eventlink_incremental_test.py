"""An incremental `events link` must continue the stored event layer, not crash on it.

`EventLinker.run(rebuild=False)` used to re-score every story from the start with empty
entity/anchor caches: the first story that already had an event failed `_create_event` on UNIQUE
events.event_key and the run aborted. Had it not crashed, no new story could have linked to an
older event, because the caches it gates and scores against started empty.

The reference here is a FULL REBUILD over all stories. The incremental side rebuilds over a prefix
of the stories (the rest hidden), puts the hidden stories back, and runs `run(rebuild=False)` --
once, and again in several smaller batches. Articles are never hidden, so the df_share snapshot is
the same on both sides; that isolates the resume logic from snapshot drift, which is a separate,
measured effect (NOTES L117 s6). Every table the linker writes is compared as sorted rows, wall
clock excluded, using the event-perf suite's corpus and digest.

The comparison is shown to fail: the old no-resume behaviour must crash, and resumes that skip the
cache seeding, or seed every linked event rather than the primary one, must turn it red.

    ./.venv/bin/python -m tests.eventlink_incremental_test
"""
from __future__ import annotations

import json
import shutil
import sqlite3
import sys
import tempfile
from pathlib import Path

from newsfeed import db
from newsfeed.eventlink import EventLinker
from tests import _summary
from tests.eventlink_perf_test import TABLES, WALL, _cfg, build_corpus, diff, digest

PASS: list[str] = []
FAIL: list[str] = []


def check(name: str, ok: bool, detail: str = "") -> None:
    (PASS if ok else FAIL).append(name)
    print(f"  [{'PASS' if ok else 'FAIL'}] {name}{(' -- ' + detail) if detail and not ok else ''}")


def rows(path: Path, table: str) -> list[str]:
    c = sqlite3.connect(path)
    try:
        return sorted(json.dumps(r) for r in c.execute(f'SELECT * FROM "{table}"'))
    finally:
        c.close()


def digest_ml(path: Path) -> dict:
    """`digest`, but story_event_links compared without its surrogate row id.

    With must-links, an incremental run writes the human links at the end of its FIRST phase and a
    full rebuild at the end of the whole run, so the later rows' autoincrement ids differ while
    every column of every row agrees. Nothing references story_event_links.id.
    """
    out = digest(path)
    c = sqlite3.connect(path)
    cols = [r[1] for r in c.execute('PRAGMA table_info("story_event_links")')
            if r[1] not in WALL | {"id"}]
    out["story_event_links"] = sorted(c.execute(
        f'SELECT {",".join(cols)} FROM story_event_links'))
    c.close()
    return out


def hide_after(path: Path, last_id: int) -> None:
    c = sqlite3.connect(path)
    c.execute("DELETE FROM story_members WHERE story_id > ?", (last_id,))
    c.execute("DELETE FROM stories WHERE id > ?", (last_id,))
    c.commit()
    c.close()


def restore_upto(path: Path, template: Path, after_id: int, upto_id: int) -> None:
    c = sqlite3.connect(path)
    c.execute("ATTACH ? AS t", (str(template),))
    c.execute("INSERT INTO stories SELECT * FROM t.stories WHERE id > ? AND id <= ?",
              (after_id, upto_id))
    c.execute("INSERT INTO story_members SELECT * FROM t.story_members "
              "WHERE story_id > ? AND story_id <= ?", (after_id, upto_id))
    c.commit()
    c.execute("DETACH t")
    c.close()


def link(cls, tmp: Path, name: str, *, rebuild: bool):
    cfg = _cfg(tmp, name)
    conn = db.connect(cfg)
    try:
        rep = cls(cfg, conn).run(rebuild=rebuild)
        left_open = conn.in_transaction
    finally:
        conn.close()
    return rep, left_open


def incremental(cls, tmp: Path, name: str, template: Path, cuts: list[int], top: int):
    """Rebuild over stories <= cuts[0], then add each later slice and link incrementally."""
    shutil.copy(template, tmp / f"{name}.db")
    hide_after(tmp / f"{name}.db", cuts[0])
    link(EventLinker, tmp, name, rebuild=True)
    reports = []
    for lo, hi in zip(cuts, cuts[1:] + [top]):
        restore_upto(tmp / f"{name}.db", template, lo, hi)
        reports.append(link(cls, tmp, name, rebuild=False))
    return reports


# ----------------------------------------------------------------------------- broken variants

class NoResumeLinker(EventLinker):
    """The old behaviour: re-score every story from the start, caches empty."""

    def _resume_from_stored(self, stories, cache_ent, cache_anc):
        return stories


class UnseededLinker(EventLinker):
    """Skips the done stories but never seeds the caches."""

    def _resume_from_stored(self, stories, cache_ent, cache_anc):
        done = {r[0] for r in self.conn.execute(
            "SELECT story_id FROM story_event_links UNION "
            "SELECT story_id FROM gate_rejections WHERE event_id IS NULL")}
        return [s for s in stories if s["id"] not in done]


class SeedAllLinksLinker(EventLinker):
    """Feeds a story's entities to EVERY event it links to, not only its primary event."""

    def _resume_from_stored(self, stories, cache_ent, cache_anc):
        todo = super()._resume_from_stored(stories, cache_ent, cache_anc)
        by_id = {s["id"]: s for s in stories}
        for sid, eid in self.conn.execute(
                "SELECT story_id, event_id FROM story_event_links ORDER BY story_id, event_id"):
            f = self.features(by_id[sid])
            cache_ent[eid].update(f.entities)
            cache_anc[eid] |= f.anchors
        return todo


class SeedAnyMethodLinker(EventLinker):
    """Lets a human must-link link compete for the primary event (the scoring pass never did)."""

    def _resume_from_stored(self, stories, cache_ent, cache_anc):
        done = {r[0] for r in self.conn.execute(
            "SELECT story_id FROM story_event_links UNION "
            "SELECT story_id FROM gate_rejections WHERE event_id IS NULL")}
        primary = {}
        for r in self.conn.execute("SELECT story_id, event_id, confidence FROM story_event_links"):
            key = (-r["confidence"], r["event_id"])
            if r["story_id"] not in primary or key < primary[r["story_id"]]:
                primary[r["story_id"]] = key
        for story in stories:
            if story["id"] in primary:
                f = self.features(story)
                cache_ent[primary[story["id"]][1]].update(f.entities)
                cache_anc[primary[story["id"]][1]] |= f.anchors
        return [s for s in stories if s["id"] not in done]


def add_must_links(template: Path, linked: Path, out: Path, cut: int, n: int = 40) -> int:
    """Copy the template with SAME_EVENT decisions joining stories that the linker filed apart.

    Each pair is (an earlier story, a later story whose only link is `scored`), both inside the
    prefix, on different events: `apply_must_links` then gives the later story a confidence-1.0
    human link that outranks its scored one -- the case a resume must not feed to the caches.
    """
    shutil.copy(template, out)
    src = sqlite3.connect(linked)
    scored_only = [r[0] for r in src.execute(
        "SELECT story_id FROM story_event_links GROUP BY story_id "
        "HAVING COUNT(*) = 1 AND MAX(method) = 'scored' AND MAX(confidence) < 1.0 "
        "AND story_id <= ? ORDER BY story_id", (cut,))]
    event_of = dict(src.execute(
        "SELECT story_id, MIN(event_id) FROM story_event_links GROUP BY story_id"))
    art_of = dict(src.execute("SELECT id, canonical_article_id FROM stories"))
    src.close()
    pairs = []
    for y in scored_only:
        x = next((s for s in range(y - 1, 0, -1)
                  if s in event_of and event_of[s] != event_of[y]), None)
        if x is not None and art_of[x] < art_of[y]:
            pairs.append((art_of[x], art_of[y]))
        if len(pairs) == n:
            break
    c = sqlite3.connect(out)
    c.executemany("INSERT OR IGNORE INTO candidate_decisions(article_a,article_b,verdict,"
                  "decided_by,decided_at) VALUES (?,?,'SAME_EVENT','test','2026-01-01T00:00:00Z')",
                  pairs)
    c.commit()
    c.close()
    return len(pairs)


def main() -> int:
    tmp = Path(tempfile.mkdtemp(prefix="newsfeed-eventincr-"))
    try:
        template = tmp / "template.db"
        build_corpus(template, _cfg(tmp, "template"))
        top = sqlite3.connect(template).execute("SELECT MAX(id) FROM stories").fetchone()[0]

        print("== reference: one full rebuild over every story ==")
        shutil.copy(template, tmp / "full.db")
        link(EventLinker, tmp, "full", rebuild=True)
        ref = digest(tmp / "full.db")
        multi = sqlite3.connect(tmp / "full.db").execute(
            "SELECT COUNT(*) FROM (SELECT story_id FROM story_event_links "
            "GROUP BY story_id HAVING COUNT(*) > 1)").fetchone()[0]
        print(f"     {ref['events'][0]} events, {ref['story_event_links'][0]} links, "
              f"{ref['candidate_links'][0]} candidates over {top} stories; "
              f"{multi} stories link to more than one event")

        print("\n== the hide/restore harness reproduces the template's story layer ==")
        shutil.copy(template, tmp / "probe.db")
        hide_after(tmp / "probe.db", top * 6 // 10)
        hidden = sqlite3.connect(tmp / "probe.db").execute(
            "SELECT COUNT(*) FROM stories").fetchone()[0]
        check("hiding leaves only the prefix", hidden == top * 6 // 10, str(hidden))
        restore_upto(tmp / "probe.db", template, top * 6 // 10, top)
        for t in ("stories", "story_members"):
            check(f"restored {t} is row-for-row the template's",
                  rows(tmp / "probe.db", t) == rows(template, t))

        print("\n== the old behaviour crashes on a stored event layer ==")
        try:
            incremental(NoResumeLinker, tmp, "old", template, [top * 6 // 10], top)
            crashed = None
        except sqlite3.IntegrityError as exc:
            crashed = exc
        check("re-scoring from the start fails on UNIQUE events.event_key",
              crashed is not None and "event_key" in str(crashed), repr(crashed))

        print("\n== incremental == full rebuild ==")
        for label, cuts in (("one batch after 60%", [top * 6 // 10]),
                            ("one batch after 30%", [top * 3 // 10]),
                            ("six batches from 40%", [top * k // 10 for k in (4, 5, 6, 7, 8, 9)])):
            name = "inc_" + label.replace(" ", "_").replace("%", "")
            reports = incremental(EventLinker, tmp, name, template, cuts, top)
            got = digest(tmp / f"{name}.db")
            check(f"{label}: every linker-written table is identical", diff(ref, got) == [],
                  str(diff(ref, got)))
            seen = sum(r.stories_seen for r, _ in reports)
            check(f"{label}: each run saw only the new stories ({seen} = {top} - {cuts[0]})",
                  seen == top - cuts[0])
            check(f"{label}: no run left a transaction open",
                  not any(open_ for _, open_ in reports))

        print("\n== an incremental run with nothing new is a no-op ==")
        before = digest(tmp / "full.db")
        (rep, left_open), = [link(EventLinker, tmp, "full", rebuild=False)]
        check("it sees no stories", rep.stories_seen == 0, str(rep.stories_seen))
        check("it writes nothing", digest(tmp / "full.db") == before)

        print("\n== human must-links stored by an earlier run do not feed the caches ==")
        cut = top * 6 // 10
        n_ml = add_must_links(template, tmp / "full.db", tmp / "tmpl_ml.db", cut)
        shutil.copy(tmp / "tmpl_ml.db", tmp / "full_ml.db")
        link(EventLinker, tmp, "full_ml", rebuild=True)
        ref_ml = digest_ml(tmp / "full_ml.db")
        human = sqlite3.connect(tmp / "full_ml.db").execute(
            "SELECT COUNT(*) FROM story_event_links WHERE method='human_must_link'").fetchone()[0]
        check(f"the fixture forces must-links ({n_ml} decisions, {human} human links)",
              n_ml >= 20 and human >= 20, f"{n_ml}/{human}")
        incremental(EventLinker, tmp, "inc_ml", tmp / "tmpl_ml.db", [cut], top)
        got = digest_ml(tmp / "inc_ml.db")
        check("with must-links: incremental == full rebuild (link row ids aside)",
              diff(ref_ml, got) == [], str(diff(ref_ml, got)))
        check("...and the row-id difference is the only one the plain digest sees",
              diff(digest(tmp / "full_ml.db"), digest(tmp / "inc_ml.db")) in ([], ["story_event_links"]))

        print("\n== FALSIFIABILITY: a wrong resume is caught by this comparison ==")
        incremental(SeedAnyMethodLinker, tmp, "bad_ml", tmp / "tmpl_ml.db", [cut], top)
        check("SeedAnyMethodLinker (a human link can become the primary event) is detected",
              diff(ref_ml, digest_ml(tmp / "bad_ml.db")) != [],
              "comparison stayed green on a broken resume")
        for cls, why in ((UnseededLinker, "done stories skipped, caches left empty"),
                         (SeedAllLinksLinker, "every linked event seeded, not the primary")):
            name = f"bad_{cls.__name__}"
            incremental(cls, tmp, name, template, [top * 6 // 10], top)
            check(f"{cls.__name__} ({why}) is detected", diff(ref, digest(tmp / f"{name}.db")) != [],
                  "comparison stayed green on a broken resume")
        check("the comparison covers every table the linker writes",
              set(ref) - {"_in_transaction"} >= set(TABLES))
    finally:
        shutil.rmtree(tmp, ignore_errors=True)

    print(f"\n{len(PASS)} passed, {len(FAIL)} failed")
    return 1 if FAIL else 0


if __name__ == "__main__":
    sys.exit(_summary.run(main, PASS, FAIL))
