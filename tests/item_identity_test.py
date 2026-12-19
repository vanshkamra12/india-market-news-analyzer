"""Content identity for NSE corporate actions (migration 034).

    ./.venv/bin/python -m tests.item_identity_test

The feed gives every item one shared <link>, no <guid>, and rewrites every <pubDate> on each
regeneration. With fetch identity alone that stored 475 rows for 55 real items. The fixture is a
SYNTHETIC feed with exactly that shape -- 61 regenerations, 55 items, 475 rows, 3 face-value
updates -- and invented content (tests/fixtures/make_nse_ca_synthetic.py generates it; no exchange
data is redistributed). Each batch is replayed through the real parse_feed -> store path.

  1. REPLAY      -- with the rule: 55 items + 3 genuine updates stored; without it: 475 (production).
  2. RE-ENABLE   -- the legacy 475 keyed from stored bytes, then the feed re-polled and regenerated:
                    zero new rows.
  3. CASES       -- pubDate ignored; purpose distinguishes; face value is an update; a legacy
                    mis-filed first row is linked, never used as a revision target; unparsed falls back.
  4. CONFIG      -- an unknown rule is refused.
"""
from __future__ import annotations

import json
import shutil
import sqlite3
import sys
import tempfile
from collections import OrderedDict
from datetime import datetime, timedelta
from pathlib import Path
from xml.sax.saxutils import escape

import yaml

from newsfeed import db, ingest, item_identity
from newsfeed.config import ConfigError, load
from tests import _summary

PASS, FAIL = [], []
FEED = "https://nsearchives.nseindia.com/content/RSS/Corporate_action.xml"
FIXTURE = Path(__file__).parent / "fixtures" / "nse_corporate_action_synthetic.json"
RULE = "nse_corporate_action"


def check(name: str, condition: bool, detail: str = "") -> None:
    (PASS if condition else FAIL).append(name)
    print(f"  [{'PASS' if condition else 'FAIL'}] {name}"
          f"{(' -- ' + detail) if detail and not condition else ''}")


def rows() -> list[dict]:
    return json.loads(FIXTURE.read_text(encoding="utf-8"))


def batches(data: list[dict]) -> "OrderedDict[str, list[dict]]":
    out: OrderedDict[str, list[dict]] = OrderedDict()
    for r in sorted(data, key=lambda r: r["article_id"]):
        out.setdefault(r["fetched_at"], []).append(r)
    return out


def rss(items: list[dict]) -> bytes:
    body = "".join(
        f"<item><title>{escape(i['title'])}</title><link>{escape(i['link'])}</link>"
        f"<description>{escape(i['summary'])}</description><pubDate>{escape(i['published'])}</pubDate>"
        f"</item>" for i in items)
    return f"<?xml version='1.0'?><rss version='2.0'><channel><title>NSE</title>{body}</channel></rss>".encode()


def fresh_db(tmp: Path, name: str):
    d = tmp / name
    d.mkdir()
    raw = yaml.safe_load(Path("config.yaml").read_text())
    raw["database"]["path"] = "t.db"
    (d / "config.yaml").write_text(yaml.safe_dump(raw))
    cfg = load(d / "config.yaml")
    conn = db.connect(cfg)
    db.migrate(conn)
    conn.row_factory = sqlite3.Row
    sid = conn.execute(
        "INSERT INTO sources(key,name,tier,feed_url,created_at,updated_at) VALUES (?,?,?,?,?,?)",
        ("nse_ca", "NSE CA", 2, FEED, db.utcnow(), db.utcnow())).lastrowid
    return cfg, conn, sid


def feed(conn, cfg, sid, items, fetched_at: str, rule):
    when = datetime.fromisoformat(fetched_at.replace("Z", "+00:00"))
    _, parsed = ingest.parse_feed(rss(items), when, cfg)
    # The daemon's _resolve_t0 gives an observation-time fallback its error bar before store; the
    # schema refuses one without it. Not what this test is about, so a fixed bar stands in.
    for item in parsed:
        if "fallback_fetched_at" in item.stamp.flags:
            item.t0_uncertainty_sec = 300.0
    fresh, _ = ingest.partition(conn, sid, parsed)
    return ingest.store_atomic(conn, sid, fresh, cfg, identity_rule=rule)


def count(conn, sql, *a):
    return conn.execute(sql, a).fetchone()[0]


def main() -> int:
    data = rows()
    tmp = Path(tempfile.mkdtemp(prefix="item_identity_test_"))
    try:
        print("\n== 0. the fixture has the production shape ==")
        check("475 stored rows, 61 fetch batches, one shared link",
              len(data) == 475 and len(batches(data)) == 61 and len({r["link"] for r in data}) == 1,
              f"{len(data)} rows {len(batches(data))} batches {len({r['link'] for r in data})} links")
        keys = {item_identity.nse_corporate_action(r) for r in data}
        check("every stored row fits the rule", None not in keys)
        check("the rule collapses the 475 rows to 55 distinct items", len(keys) == 55, str(len(keys)))
        pairs = {(r["title"], r["summary"]) for r in data}
        check("second method: 58 distinct (title, summary), the 3 extra being face-value updates",
              len(pairs) == 58 and len(pairs) - len(keys) == 3)

        print("\n== 1. replaying every stored batch through ingest ==")
        cfg, conn, sid = fresh_db(tmp, "rule")
        skipped = 0
        for fetched_at, items in batches(data).items():
            skipped += feed(conn, cfg, sid, items, fetched_at, RULE).regenerations_skipped
        n = count(conn, "SELECT COUNT(*) FROM articles")
        originals = count(conn, "SELECT COUNT(*) FROM articles WHERE revision_of IS NULL")
        revs = count(conn, "SELECT COUNT(*) FROM articles WHERE revision_of IS NOT NULL")
        check("with the rule: 58 rows stored (55 items + 3 updates)", n == 58, str(n))
        check("55 originals, one per real item", originals == 55, str(originals))
        check("the 3 updates are revisions of their OWN item", revs == 3 and count(conn,
              "SELECT COUNT(*) FROM articles r JOIN articles o ON o.id=r.revision_of "
              "JOIN article_item_keys kr ON kr.article_id=r.id JOIN article_item_keys ko "
              "ON ko.article_id=o.id WHERE kr.item_key=ko.item_key") == 3, str(revs))
        check("and they are the three stock splits", count(conn,
              "SELECT COUNT(*) FROM articles WHERE revision_of IS NOT NULL AND summary_raw LIKE "
              "'%FACE VALUE SPLIT%'") == 3)
        check(f"417 regenerations were recognised and skipped ({skipped})", skipped == 417)
        conn.close()

        cfg, conn, sid = fresh_db(tmp, "norule")
        for fetched_at, items in batches(data).items():
            feed(conn, cfg, sid, items, fetched_at, None)
        n = count(conn, "SELECT COUNT(*) FROM articles")
        revs = count(conn, "SELECT COUNT(*) FROM articles WHERE revision_of IS NOT NULL")
        check(f"WITHOUT the rule the replay reproduces production: {n} rows, {revs} filed as revisions "
              "of the first (the test can fail)", n == 475 and revs == 474)

        print("\n== 2. re-enabling over the legacy rows stores nothing already held ==")
        res = ingest.backfill_item_keys(conn, sid, RULE)
        check("all 475 legacy rows keyed from their stored bytes", res == {"keyed": 475, "unparsed": 0,
              "already": 0}, str(res))
        check("a second backfill is a no-op", ingest.backfill_item_keys(conn, sid, RULE)["keyed"] == 0)
        last_at, last = list(batches(data).items())[-1]
        rep = feed(conn, cfg, sid, last, last_at, RULE)
        check("re-polling the last batch stores 0", rep.articles_written == 0, str(rep.articles_written))
        regen = [dict(i, published=(datetime.strptime(i["published"], "%d-%b-%Y %H:%M:%S")
                                    + timedelta(hours=1)).strftime("%d-%b-%Y %H:%M:%S")) for i in last]
        later = (datetime.fromisoformat(last_at.replace("Z", "+00:00")) + timedelta(hours=2)
                 ).isoformat().replace("+00:00", "Z")
        rep = feed(conn, cfg, sid, regen, later, RULE)
        check("a regeneration with new pubDates stores 0 and says so",
              rep.articles_written == 0 and rep.regenerations_skipped == len(last),
              f"written={rep.articles_written} skipped={rep.regenerations_skipped}")
        conn.close()
        cfg, conn, sid = fresh_db(tmp, "regen_norule")
        feed(conn, cfg, sid, last, last_at, None)
        check("WITHOUT the rule the same regeneration stores every item again (the test can fail)",
              feed(conn, cfg, sid, regen, later, None).articles_written == len(last))
        conn.close()

        print("\n== 3. cases ==")
        base = dict(title="Acme Limited - Ex-Date: 10-Nov-2026", link="x", published="01-Nov-2026 06:10:00",
                    summary="SERIES:EQ |PURPOSE:INTERIM DIVIDEND - RS 2 PER SHARE |FACE VALUE:10 "
                            "|RECORD DATE:10-Nov-2026 |BOOK CLOSURE START DATE:- |BOOK CLOSURE END DATE:-")
        k = item_identity.identify(RULE, base)
        check("pubDate does not change the key or the signature",
              item_identity.identify(RULE, dict(base, published="02-Nov-2026 06:10:00")) == k)
        check("a different purpose is a different item",
              item_identity.identify(RULE, dict(base, summary=base["summary"].replace("RS 2", "RS 3")))[1] != k[1])
        fv = item_identity.identify(RULE, dict(base, summary=base["summary"].replace("FACE VALUE:10", "FACE VALUE:1")))
        check("a face-value change keeps the key and changes the signature", fv[1] == k[1] and fv[2] != k[2])
        check("an entry of another shape is not keyed",
              item_identity.identify(RULE, {"title": "Something else", "summary": "no fields"}) is None)

        cfg, conn, sid = fresh_db(tmp, "legacy")
        legacy = [dict(base, title="Zeta Limited - Ex-Date: 10-Nov-2026"), base]
        feed(conn, cfg, sid, legacy, "2026-11-01T07:00:00.000Z", None)    # Acme filed as a revision of Zeta
        ingest.backfill_item_keys(conn, sid, RULE)
        changed = [dict(base, summary=base["summary"].replace("FACE VALUE:10", "FACE VALUE:1"),
                        published="01-Nov-2026 09:00:00")]
        feed(conn, cfg, sid, changed, "2026-11-01T09:30:00.000Z", RULE)
        new = conn.execute("SELECT a.revision_of, k.supersedes_article_id FROM articles a JOIN "
                           "article_item_keys k ON k.article_id=a.id ORDER BY a.id DESC LIMIT 1").fetchone()
        acme = conn.execute("SELECT id FROM articles WHERE title_raw LIKE 'Acme%' ORDER BY id LIMIT 1").fetchone()[0]
        check("an update to an item whose first row is a legacy mis-filed revision is linked by "
              "supersedes, not forced onto revision_of", new["revision_of"] is None
              and new["supersedes_article_id"] == acme, str(dict(new)))
        rep = feed(conn, cfg, sid, [{"title": "Odd item", "link": "x", "summary": "nothing",
                                     "published": "01-Nov-2026 10:00:00"}], "2026-11-01T10:30:00.000Z", RULE)
        check("an unparseable item is still stored, counted, and not keyed",
              rep.articles_written == 1 and rep.identity_unparsed == 1)
        check("article_item_keys is write-once", _rejects(conn, "UPDATE article_item_keys SET item_key='x'")
              and _rejects(conn, "DELETE FROM article_item_keys"))
        conn.close()

        print("\n== 4. config ==")
        raw = yaml.safe_load(Path("config.yaml").read_text())
        raw["database"]["path"] = "t.db"
        raw["sources"][0]["identity"] = "no_such_rule"
        bad = tmp / "bad.yaml"; bad.write_text(yaml.safe_dump(raw))
        try:
            load(bad); refused = False
        except ConfigError:
            refused = True
        check("an unknown identity rule is refused", refused)
    finally:
        shutil.rmtree(tmp, ignore_errors=True)

    print(f"\n{len(PASS)} passed, {len(FAIL)} failed")
    return 1 if FAIL else 0


def _rejects(conn, sql) -> bool:
    try:
        conn.execute(sql)
    except sqlite3.DatabaseError:
        return True
    return False


if __name__ == "__main__":
    sys.exit(_summary.run(main, PASS, FAIL))
