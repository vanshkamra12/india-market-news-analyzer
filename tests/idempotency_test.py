"""Reprocessing must be IDEMPOTENT, not merely deterministic.

Step 11 proved determinism: rebuilt from empty with the network off, byte-identical output.
It never proved idempotency -- that reprocessing OVER an already-populated derived tier
reaches the same state as reprocessing from empty over the same raw corpus. That property
was FALSE. `tagging.reprocess` and `scoring.reprocess` both wrote with INSERT OR REPLACE and
never deleted, so any row a re-run no longer produces survived indefinitely: every
`exclude`, every `veto` and every suppression was additive in effect on an accumulated
corpus. The build conflated the two properties and only tested the first.

This closes it permanently. For each derived stage: take a populated tier, reprocess over
it, and assert the result equals a reprocess from empty -- ROW FOR ROW, not just by count,
because equal counts is exactly what a stale-row bug can produce.

The comparison runs on a copy of the live database so the real one is never touched.
"""
from __future__ import annotations

import hashlib
import shutil
import sqlite3
import sys
import tempfile
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from newsfeed import config, db                                # noqa: E402
from tests import _skip                                        # noqa: E402
from tests import _summary

PASS: list[str] = []
FAIL: list[str] = []


def check(label: str, ok: bool) -> None:
    (PASS if ok else FAIL).append(label)
    print(f"  [{'PASS' if ok else 'FAIL'}] {label}")


# Each stage: the module, and the derived tables it owns. `entity` is excluded from the
# clear-and-compare because it also rewrites entity dictionary state from an external NSE
# list; semantics/subjects/tag/score are the pure raw->derived stages.
STAGES: tuple[tuple[str, str, tuple[str, ...]], ...] = (
    ("semantics", "newsfeed.semantics", ("article_semantics",)),
    ("subjects", "newsfeed.subjects", ("article_subjects",)),
    ("tag", "newsfeed.tagging", ("article_tags",)),
    ("score", "newsfeed.scoring", ("scores",)),
)

# Perturbations: a row the recompute would NOT produce, injected into the populated tier
# before reprocessing over it.
#
# Without this the test is worthless, and it took a deliberate attempt to break it to notice.
# Disabling the DELETE in tagging.reprocess left the test green, because both sides started
# from a tier that was already exactly what the tagger produces -- there was nothing stale to
# survive, so "no delete" and "delete" were indistinguishable. An instrument that cannot fail
# on the bug it was written for proves nothing; the same mistake invalidated the first PIB
# PRID null calibration.
#
# Each perturbation stands in for what actually happens in practice: a rule changes, and a
# row that used to be produced no longer is. Reprocessing must remove it.
PERTURBATIONS: dict[str, tuple[str, tuple]] = {
    # Corrupt rows AT THE CURRENT normaliser version. Injecting a row under a DIFFERENT
    # version would not be a valid perturbation: article_semantics is keyed by
    # (article_id, normaliser_version) and retaining superseded versions is the deliberate
    # identity-split design -- changing the normaliser is a reprocess, not a rebuild, and the
    # old rows are meant to survive. What must be corrected on a re-run is a wrong value at
    # the version currently being computed.
    "semantics": (
        "UPDATE article_semantics SET content_hash = 'deadbeef' || substr(content_hash, 9), "
        "language = 'zz' WHERE article_id IN (SELECT article_id FROM article_semantics "
        "WHERE normaliser_version = (SELECT normaliser_version FROM article_semantics "
        "ORDER BY created_at DESC LIMIT 1) LIMIT 25)", ()),
    "subjects": (
        "UPDATE article_subjects SET multi_subject=1, reason='entity_count' "
        "WHERE article_id IN (SELECT article_id FROM article_subjects "
        "WHERE multi_subject=0 LIMIT 25)", ()),
    "tag": (
        "INSERT OR REPLACE INTO article_tags(article_id,tag,tag_type,score,matched_terms,"
        "tagger_version,derivation) SELECT id,'sugar','sector',0.99,'[]',"
        "(SELECT tagger_version FROM article_tags LIMIT 1),'keyword' "
        "FROM articles WHERE revision_of IS NULL LIMIT 25", ()),
    "score": (
        "UPDATE scores SET value = value + 41.0 "
        "WHERE subject_id IN (SELECT subject_id FROM scores "
        "WHERE subject_type='story' LIMIT 25)", ()),
}


# Wall-clock provenance columns: "when did we compute this", which is legitimately not
# reproducible across two runs and is not derived CONTENT. They are excluded from the
# content digest and compared separately, so that excluding them can never hide a real
# difference. (`scores.computed_at` is absent from this list on purpose -- scoring derives
# its reference instant from MAX(fetched_at) rather than the clock, which is why the scores
# table is byte-identical across runs. The other stages could adopt the same.)
AUDIT_COLUMNS = frozenset({"created_at", "detected_at", "added_at", "updated_at"})


def fingerprint(conn: sqlite3.Connection, table: str,
                skip: frozenset[str] = AUDIT_COLUMNS) -> tuple[int, str]:
    """Order-independent row-for-row digest of a whole table, excluding audit columns.

    Each row is hashed individually and the digests are sorted before combining, so the
    result is invariant to insertion order (which differs between a from-empty rebuild and
    a reprocess over existing rows) but sensitive to a single differing, extra or missing
    row -- which a count alone is not. Equal counts with differing rows is precisely what a
    stale-row bug produces, so the digest is the assertion that matters.
    """
    cols = [r[1] for r in conn.execute(f"PRAGMA table_info({table})") if r[1] not in skip]
    rows = conn.execute(f"SELECT {','.join(cols)} FROM {table}").fetchall()
    digests = sorted(
        hashlib.sha256("\x1f".join("\x00" if v is None else str(v) for v in row)
                       .encode("utf-8")).hexdigest()
        for row in rows)
    combined = hashlib.sha256("".join(digests).encode("ascii")).hexdigest()
    return len(rows), combined


def run_stage(conn: sqlite3.Connection, cfg, module: str) -> None:
    import importlib
    importlib.import_module(module).reprocess(conn, cfg)
    conn.commit()


def main() -> int:
    cfg = config.load()
    live = Path(cfg.db_path)
    if not live.exists():
        # This used to return 0 -- a pass for a suite that checked nothing.
        _skip.skip("idempotency over a populated corpus", f"no database at {live}")
        return _skip.exit_code(FAIL)

    tmp = Path(tempfile.mkdtemp(prefix="newsfeed-idem-"))
    try:
        print("== reprocess over a populated tier == reprocess from empty ==")
        for name, module, tables in STAGES:
            over = tmp / f"{name}-over.db"
            empty = tmp / f"{name}-empty.db"
            for dest in (over, empty):
                shutil.copy2(live, dest)

            # A: perturb the populated tier, then reprocess OVER it. The perturbation is
            # what a rule change looks like from the database's point of view: rows present
            # that the recompute will not produce.
            pert_sql, pert_args = PERTURBATIONS[name]
            ca = _open(over)
            before = ca.execute(f"SELECT COUNT(*) FROM {tables[0]}").fetchone()[0]
            ca.execute(pert_sql, pert_args)
            ca.commit()
            perturbed = ca.execute(f"SELECT COUNT(*) FROM {tables[0]}").fetchone()[0]
            print(f"    ({name}: perturbed {tables[0]} -- {before} rows -> {perturbed})")
            run_stage(ca, cfg, module)
            got = {t: fingerprint(ca, t) for t in tables}
            ca.close()

            # B: clear the stage's tables first, then reprocess from empty.
            cb = _open(empty)
            for t in tables:
                cb.execute(f"DELETE FROM {t}")
            cb.commit()
            run_stage(cb, cfg, module)
            want = {t: fingerprint(cb, t) for t in tables}
            cb.close()

            for t in tables:
                excluded = sorted(AUDIT_COLUMNS.intersection(
                    r[1] for r in _open(live).execute(f"PRAGMA table_info({t})")))
                if excluded:
                    print(f"    ({name}: {t} audit columns excluded from the digest: "
                          f"{', '.join(excluded)})")
                n_got, h_got = got[t]
                n_want, h_want = want[t]
                check(f"{name}: {t} row count matches ({n_got} vs {n_want})",
                      n_got == n_want)
                check(f"{name}: {t} matches ROW FOR ROW (audit columns excluded)",
                      h_got == h_want)
                if h_got != h_want:
                    print(f"         over-populated digest {h_got[:16]}")
                    print(f"         from-empty     digest {h_want[:16]}")
    finally:
        shutil.rmtree(tmp, ignore_errors=True)

    print(f"\n{len(PASS)} passed, {len(FAIL)} failed")
    if FAIL:
        print("failed: " + ", ".join(FAIL))
    return 1 if FAIL else 0


def _open(path: Path) -> sqlite3.Connection:
    conn = sqlite3.connect(str(path), isolation_level=None)
    conn.row_factory = sqlite3.Row
    conn.execute("PRAGMA foreign_keys=ON")
    conn.execute("PRAGMA busy_timeout=30000")
    return conn


if __name__ == "__main__":
    sys.exit(_summary.run(main, PASS, FAIL))
