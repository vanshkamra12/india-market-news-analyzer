"""An IntegrityError after the article INSERT must roll the whole item back.

store() used to catch IntegrityError around [articles INSERT, attribution, item keys, semantics,
document]. The articles row was already inserted and autocommitted, so a later failure left a
half-written article (no semantics row) counted in articles_written AND listed in trigger_aborts,
with an ingest_suppressions row claiming it was dropped. Each item now runs in its own SAVEPOINT.
"""
from __future__ import annotations

import shutil
import sys
import tempfile
from pathlib import Path

from tests import _summary
from tests.item_identity_test import fresh_db, feed

PASS, FAIL = [], []


def check(name: str, condition: bool, detail: str = "") -> None:
    (PASS if condition else FAIL).append(name)
    print(f"  [{'PASS' if condition else 'FAIL'}] {name}"
          f"{(' -- ' + detail) if detail and not condition else ''}")


def item(n: int, title: str) -> dict:
    return {"title": title, "link": f"https://example.com/a/{n}", "summary": f"summary {n}",
            "published": "Mon, 07 Dec 2026 10:00:00 +0000"}


def main() -> int:
    tmp = Path(tempfile.mkdtemp(prefix="halfwrite_"))
    try:
        cfg, conn, sid = fresh_db(tmp, "a")
        # A later insert in the item's write fails: semantics for the poisoned title is refused.
        conn.execute(
            "CREATE TEMP TRIGGER poison BEFORE INSERT ON article_semantics "
            "WHEN (SELECT title_raw FROM articles WHERE id=NEW.article_id) LIKE 'POISON%' "
            "BEGIN SELECT RAISE(ABORT, 'poisoned semantics'); END")
        rep = feed(conn, cfg, sid,
                   [item(1, "good one"), item(2, "POISON item"), item(3, "good two")],
                   "2026-12-07T10:05:00Z", None)
        q = lambda s: conn.execute(s).fetchone()[0]
        check("the failing item left no articles row",
              q("SELECT COUNT(*) FROM articles WHERE title_raw LIKE 'POISON%'") == 0)
        check("the good items before and after it are stored",
              q("SELECT COUNT(*) FROM articles") == 2)
        check("articles_written counts only what survived", rep.articles_written == 2,
              str(rep.articles_written))
        check("the failure is reported once as an abort", len(rep.trigger_aborts) == 1)
        check("every stored article has its semantics row",
              q("SELECT COUNT(*) FROM articles a WHERE NOT EXISTS "
                "(SELECT 1 FROM article_semantics s WHERE s.article_id=a.id)") == 0)
        check("the suppression row is still recorded",
              q("SELECT COUNT(*) FROM ingest_suppressions") == 1)

        # Retry with the fault gone: the item is not blocked by a ghost row.
        conn.execute("DROP TRIGGER poison")
        rep2 = feed(conn, cfg, sid, [item(2, "POISON item")], "2026-12-07T10:10:00Z", None)
        check("after the fault clears, the item is stored on the next poll",
              rep2.articles_written == 1 and q("SELECT COUNT(*) FROM articles") == 3)
        # A NON-integrity error inside the item write, through store() directly (no outer batch
        # savepoint) on the daemon's autocommit connection: it must propagate, and must not leave
        # the item savepoint open, or every later write would sit in a transaction nothing commits.
        from datetime import datetime
        from newsfeed import ingest
        from tests.item_identity_test import rss
        _, parsed = ingest.parse_feed(rss([item(9, "boom item")]),
                                      datetime.fromisoformat("2026-12-07T10:15:00+00:00"), cfg)
        for it in parsed:
            if "fallback_fetched_at" in it.stamp.flags:
                it.t0_uncertainty_sec = 300.0
        real_store = ingest.semantics.store
        ingest.semantics.store = lambda *a, **k: (_ for _ in ()).throw(RuntimeError("boom"))
        try:
            ingest.store(conn, sid, parsed, cfg)
            raised = False
        except RuntimeError:
            raised = True
        finally:
            ingest.semantics.store = real_store
        check("a non-integrity error propagates out of store()", raised)
        check("...and leaves no transaction open on the autocommit connection",
              not conn.in_transaction)
        check("...and the item it interrupted left no articles row",
              q("SELECT COUNT(*) FROM articles WHERE title_raw = 'boom item'") == 0)
    finally:
        shutil.rmtree(tmp, ignore_errors=True)
    print(f"\n{len(PASS)} passed, {len(FAIL)} failed")
    return 1 if FAIL else 0


if __name__ == "__main__":
    sys.exit(_summary.run(main, PASS, FAIL))
