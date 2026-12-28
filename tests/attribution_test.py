"""Per-item publisher attribution for aggregator feeds (migration 033).

    ./.venv/bin/python -m tests.attribution_test

A Google News query feed carries dozens of outlets, each item naming its original in
<source url="...">. Credited at feed level, a Google copy of an ET story counts as a second
publisher next to our direct ET article. These run the real parser, ingest.store, the schema's
triggers and the real Deduper on a throwaway database.

  1. THE PAIR        -- a Google copy of an ET story and the ET original: one story, two feeds,
                        corroboration_publishers 1. The same input attributed at feed level gives 2.
  2. KEYING          -- outlet domains resolve to the publishers our direct feeds already use,
                        ET verticals included; unknown outlets get one row each, reused.
  3. FALLBACK        -- an item without <source> keeps the feed's publisher, counted.
  4. SEVERAL OUTLETS -- one aggregator feed, three outlets, one story: publishers 3 > feeds 2 is
                        now legal; members still bound it.
  5. SCHEMA          -- write-once, and no attribution after an article joined a story.
  6. TEXT CLEANING   -- the outlet suffix and the echo-only summary are what stop the copy matching.
  7. CONFIG          -- a Google News feed without attribution: item_source is refused.
"""
from __future__ import annotations

import shutil
import sqlite3
import sys
import tempfile
from datetime import datetime, timedelta, timezone
from pathlib import Path

import yaml

from newsfeed import db, ingest, publishers
from newsfeed.config import ConfigError, load
from tests import _summary

PASS, FAIL = [], []
NOW = datetime(2026, 10, 30, 12, 0, tzinfo=timezone.utc)

ET_FEED = "https://economictimes.indiatimes.com/rssfeedsdefault.cms"
MINT_FEED = "https://www.livemint.com/rss/economy"
GNEWS_FEED = "https://news.google.com/rss/search?q=RBI+monetary+policy&hl=en-IN&gl=IN&ceid=IN:en"

HEADLINE = "RBI keeps repo rate unchanged at 5.25%, retains neutral stance as inflation cools"


def check(name: str, condition: bool, detail: str = "") -> None:
    (PASS if condition else FAIL).append(name)
    print(f"  [{'PASS' if condition else 'FAIL'}] {name}"
          f"{(' -- ' + detail) if detail and not condition else ''}")


def rejects(conn, sql, params=()) -> bool:
    try:
        conn.execute(sql, params)
    except sqlite3.DatabaseError:
        return True
    return False


def pub(minutes: int) -> str:
    return (NOW - timedelta(minutes=minutes)).strftime("%a, %d %b %Y %H:%M:%S GMT")


def rss(items: list[str]) -> bytes:
    return ("<?xml version='1.0'?><rss version='2.0'><channel><title>t</title>"
            + "".join(items) + "</channel></rss>").encode()


def direct_item(title: str, link: str, summary: str, minutes: int) -> str:
    return (f"<item><title>{title}</title><link>{link}</link><guid>{link}</guid>"
            f"<description>{summary}</description><pubDate>{pub(minutes)}</pubDate></item>")


def gnews_item(title: str, outlet: str | None, outlet_url: str | None, token: str,
               minutes: int) -> str:
    link = f"https://news.google.com/rss/articles/{token}?oc=5"
    shown = f"{title} - {outlet}" if outlet else title
    summary = (f"&lt;a href=\"{link}\" target=\"_blank\"&gt;{title}&lt;/a&gt;&amp;nbsp;&amp;nbsp;"
               f"&lt;font color=\"#6f6f6f\"&gt;{outlet or ''}&lt;/font&gt;")
    source = f"<source url=\"{outlet_url}\">{outlet}</source>" if outlet_url else ""
    return (f"<item><title>{shown}</title><link>{link}</link>"
            f"<guid isPermaLink=\"false\">{token}</guid><pubDate>{pub(minutes)}</pubDate>"
            f"<description>{summary}</description>{source}</item>")


# Unrelated stories, so the idf the dedup metric fits is not degenerate.
FILLER = [
    ("Infosys says deal pipeline stable in Q2, keeps revenue guidance", "Infosys kept guidance."),
    ("Sensex falls 300 points as metal stocks slide on China demand worries", "Metals dragged."),
    ("Tata Motors July sales rise 12% on strong SUV demand", "Passenger vehicles grew."),
    ("Monsoon rainfall 8% above normal so far, says IMD", "Kharif sowing is ahead."),
    ("Adani Ports cargo volumes hit record in September", "Volumes rose at Mundra."),
    ("GST collections cross Rs 1.9 lakh crore in October", "Collections rose 9% on year."),
]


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
    ids = {}
    for key, url, tier in (("et", ET_FEED, 1), ("mint", MINT_FEED, 1), ("gnews", GNEWS_FEED, 3)):
        ids[key] = conn.execute(
            "INSERT INTO sources(key,name,tier,feed_url,created_at,updated_at) VALUES (?,?,?,?,?,?)",
            (key, key, tier, url, db.utcnow(), db.utcnow())).lastrowid
    publishers.ensure(conn, cfg)
    conn.commit()
    return cfg, conn, ids


def ingest_feed(conn, cfg, source_id: int, items: list[str], *, item_attribution: bool):
    _, parsed = ingest.parse_feed(rss(items), NOW, cfg)
    report = ingest.store(conn, source_id, parsed, cfg, item_attribution=item_attribution)
    conn.commit()
    return report


def run_dedup(cfg, conn):
    from newsfeed.dedup import Deduper
    report = Deduper(cfg, conn).run(rebuild=True)
    conn.commit()
    return report


def story_of(conn, title_like: str, source_id: int):
    return conn.execute(
        "SELECT st.* FROM stories st JOIN story_members m ON m.story_id=st.id "
        "JOIN articles a ON a.id=m.article_id WHERE a.title_raw LIKE ? AND a.source_id=?",
        (title_like, source_id)).fetchone()


def build_pair(tmp: Path, name: str, *, item_attribution: bool):
    cfg, conn, ids = fresh_db(tmp, name)
    ingest_feed(conn, cfg, ids["mint"], [
        direct_item(t, f"https://www.livemint.com/x/{i}.html", s, 300 + i * 7)
        for i, (t, s) in enumerate(FILLER)], item_attribution=False)
    ingest_feed(conn, cfg, ids["et"], [direct_item(
        HEADLINE, "https://economictimes.indiatimes.com/news/economy/policy/rbi-repo/articleshow/1.cms",
        "The Reserve Bank of India's monetary policy committee kept the repo rate unchanged at "
        "5.25% and retained its neutral stance as inflation cooled.", 60)], item_attribution=False)
    rep = ingest_feed(conn, cfg, ids["gnews"], [gnews_item(
        HEADLINE, "The Economic Times", "https://m.economictimes.com", "CBMiQUFVX3lxTE1zZnAz", 40)],
        item_attribution=item_attribution)
    run_dedup(cfg, conn)
    return cfg, conn, ids, rep


def main() -> int:
    tmp = Path(tempfile.mkdtemp(prefix="attribution_test_"))
    try:
        print("\n== 1. a Google copy of an ET story does not corroborate the ET original ==")
        cfg, conn, ids, rep = build_pair(tmp, "item", item_attribution=True)
        check("the Google item was attributed from its <source>", rep.item_attributed == 1,
              f"attributed={rep.item_attributed} unattributed={rep.item_unattributed}")
        g = story_of(conn, HEADLINE + "%", ids["gnews"])
        e = story_of(conn, HEADLINE, ids["et"])
        check("the copy and the original are ONE story (so the count below means something)",
              g is not None and e is not None and g["id"] == e["id"],
              f"gnews story={g and g['id']} et story={e and e['id']}")
        check("that story has two members from two feeds",
              g is not None and g["member_count"] == 2 and g["corroboration_feeds"] == 2,
              f"members={g and g['member_count']} feeds={g and g['corroboration_feeds']}")
        check("corroboration_publishers = 1", g is not None and g["corroboration_publishers"] == 1,
              f"publishers={g and g['corroboration_publishers']}")
        et_pub = conn.execute("SELECT publisher_id FROM sources WHERE id=?", (ids["et"],)).fetchone()[0]
        got = conn.execute("SELECT ap.publisher_id FROM article_publishers ap JOIN articles a "
                           "ON a.id=ap.article_id WHERE a.source_id=?", (ids["gnews"],)).fetchone()
        check("credited to the SAME publisher row as our direct ET feed",
              got is not None and got[0] == et_pub, f"{got and got[0]} vs {et_pub}")
        conn.close()

        cfg, conn, ids, rep = build_pair(tmp, "feed", item_attribution=False)
        g = story_of(conn, HEADLINE + "%", ids["gnews"])
        check("WITH FEED-LEVEL attribution the same input gives corroboration_publishers = 2 "
              "(the test can fail)", g is not None and g["corroboration_publishers"] == 2,
              f"publishers={g and g['corroboration_publishers']} members={g and g['member_count']}")
        conn.close()

        print("\n== 2. outlet keying matches the publishers our feeds already use ==")
        cfg, conn, ids = fresh_db(tmp, "keys")
        def key_of(url):
            pid = publishers.item_publisher(conn, cfg, url, "Some Title")
            return conn.execute("SELECT key FROM publishers WHERE id=?", (pid,)).fetchone()[0]
        for url, want in (("https://m.economictimes.com", "economictimes.com"),
                          ("https://economictimes.indiatimes.com", "economictimes.com"),
                          ("https://bfsi.economictimes.indiatimes.com", "economictimes.com"),
                          ("https://www.livemint.com", "livemint.com"),
                          ("https://www.business-standard.com", "business-standard.com"),
                          ("https://www.rbi.org.in", "rbi.org.in"),
                          ("https://timesofindia.indiatimes.com", "timesofindia.com")):
            check(f"{url} -> {want}", key_of(url) == want, key_of(url))
        n0 = conn.execute("SELECT COUNT(*) FROM publishers").fetchone()[0]
        a = publishers.item_publisher(conn, cfg, "https://www.hdfcsky.com", "HDFC Sky")
        b = publishers.item_publisher(conn, cfg, "https://hdfcsky.com/news/x", "HDFC SKY")
        check("an unknown outlet gets exactly one new publisher row, reused",
              a == b and conn.execute("SELECT COUNT(*) FROM publishers").fetchone()[0] == n0 + 1)
        check("named by the outlet's own title when config has no name",
              conn.execute("SELECT name FROM publishers WHERE id=?", (a,)).fetchone()[0] == "HDFC Sky")
        # The parent-host override must not move any feed we already poll.
        prod = load("config.yaml")
        def old_rule(url):
            from newsfeed.hostpolicy import host_of
            host = host_of(url)
            ov = prod.get("publishers.overrides") or {}
            k = ov.get(host)
            if k is None:
                d = publishers.registrable_domain(host, list(prod.get("publishers.multi_label_suffixes")))
                k = ov.get(d, d)
            return k
        moved = [s["key"] for s in prod["sources"]
                 if publishers.publisher_for(s["feed_url"], prod)[0] != old_rule(s["feed_url"])]
        check(f"no configured feed changes publisher ({len(prod['sources'])} checked)", not moved, str(moved))
        conn.close()

        print("\n== 3. an item without <source> keeps the feed's publisher ==")
        cfg, conn, ids = fresh_db(tmp, "nosrc")
        rep = ingest_feed(conn, cfg, ids["gnews"], [gnews_item(
            "Rupee ends flat against dollar", None, None, "CBMiTk9TUkM", 20)], item_attribution=True)
        check("counted as unattributed, no row written",
              rep.item_unattributed == 1 and rep.item_attributed == 0
              and conn.execute("SELECT COUNT(*) FROM article_publishers").fetchone()[0] == 0)
        eff = conn.execute("SELECT v.publisher_id, v.basis FROM v_article_publisher v JOIN articles a "
                           "ON a.id=v.article_id WHERE a.source_id=?", (ids["gnews"],)).fetchone()
        gpub = conn.execute("SELECT publisher_id FROM sources WHERE id=?", (ids["gnews"],)).fetchone()[0]
        check("its effective publisher is the aggregator's own, basis 'feed'",
              eff["publisher_id"] == gpub and eff["basis"] == "feed", str(dict(eff)))
        conn.close()

        print("\n== 4. one aggregator feed carrying three outlets of one story ==")
        cfg, conn, ids = fresh_db(tmp, "multi")
        ingest_feed(conn, cfg, ids["mint"], [
            direct_item(t, f"https://www.livemint.com/x/{i}.html", s, 300 + i * 7)
            for i, (t, s) in enumerate(FILLER)], item_attribution=False)
        ingest_feed(conn, cfg, ids["et"], [direct_item(
            HEADLINE, "https://economictimes.indiatimes.com/a/1.cms",
            "The RBI kept the repo rate unchanged at 5.25%.", 60)], item_attribution=False)
        ingest_feed(conn, cfg, ids["gnews"], [
            gnews_item(HEADLINE, "Mint", "https://www.livemint.com", "CBMiTUlOVA", 50),
            gnews_item(HEADLINE, "Business Standard", "https://www.business-standard.com", "CBMiQlM", 45),
            gnews_item(HEADLINE, "Moneycontrol", "https://www.moneycontrol.com", "CBMiTUM", 44)],
            item_attribution=True)
        run_dedup(cfg, conn)
        st = story_of(conn, HEADLINE, ids["et"])
        check("all four land in one story", st is not None and st["member_count"] == 4,
              f"members={st and st['member_count']}")
        check("publishers 4 (ET, Mint, BS, Moneycontrol) from feeds 2 is accepted",
              st is not None and st["corroboration_publishers"] == 4 and st["corroboration_feeds"] == 2,
              f"publishers={st and st['corroboration_publishers']} feeds={st and st['corroboration_feeds']}")
        check("publishers above members is still refused",
              rejects(conn, "UPDATE stories SET corroboration_publishers=5 WHERE id=?", (st["id"],)))

        print("\n== 4b. two outlets via Google, no direct copy: cross-source means cross-OUTLET ==")
        def google_only(name, item_attribution):
            cfg, conn, ids = fresh_db(tmp, name)
            ingest_feed(conn, cfg, ids["mint"], [
                direct_item(t, f"https://www.livemint.com/x/{i}.html", s, 300 + i * 7)
                for i, (t, s) in enumerate(FILLER)], item_attribution=False)
            ingest_feed(conn, cfg, ids["gnews"], [
                gnews_item(HEADLINE, "Business Standard", "https://www.business-standard.com", "CBMiQlM", 45),
                gnews_item(HEADLINE, "Moneycontrol", "https://www.moneycontrol.com", "CBMiTUM", 44)],
                item_attribution=item_attribution)
            run_dedup(cfg, conn)
            n = conn.execute("SELECT COUNT(DISTINCT m.story_id) FROM story_members m JOIN articles a "
                             "ON a.id=m.article_id WHERE a.source_id=?", (ids["gnews"],)).fetchone()[0]
            p = conn.execute("SELECT MAX(corroboration_publishers) FROM stories").fetchone()[0]
            conn.close()
            return n, p
        n, p = google_only("g_item", True)
        check("item-attributed: the BS and Moneycontrol copies are one story, 2 publishers",
              n == 1 and p == 2, f"stories={n} max publishers={p}")
        n, p = google_only("g_feed", False)
        check("feed-attributed: the same pair stays split (same feed + same publisher = same source)",
              n == 2, f"stories={n}")

        print("\n== 5. schema: write-once, and attribution before membership ==")
        ap = conn.execute("SELECT * FROM article_publishers LIMIT 1").fetchone()
        check("an attribution cannot be updated",
              rejects(conn, "UPDATE article_publishers SET publisher_id=publisher_id WHERE id=?", (ap["id"],)))
        check("or deleted", rejects(conn, "DELETE FROM article_publishers WHERE id=?", (ap["id"],)))
        et_article = conn.execute("SELECT id FROM articles WHERE source_id=?", (ids["et"],)).fetchone()[0]
        check("an attribution for an article already in a story is refused",
              rejects(conn, "INSERT INTO article_publishers(article_id,publisher_id,basis,source_url,"
                            "attributed_at) VALUES (?,?,'item_source','https://x.invalid','t')",
                      (et_article, ap["publisher_id"])))
        check("basis is constrained", rejects(conn,
              "INSERT INTO article_publishers(article_id,publisher_id,basis,source_url,attributed_at) "
              "VALUES (99999,1,'guess','u','t')"))
        conn.close()

        print("\n== 6. the aggregator's title suffix and link markup are what block the match ==")
        from newsfeed import dedup, similarity
        cfg, conn, ids, _ = build_pair(tmp, "clean", item_attribution=True)
        rows = {r["source_id"]: r for r in conn.execute(
            "SELECT a.*, vp.source_title FROM articles a JOIN v_article_publisher vp "
            "ON vp.article_id=a.id WHERE a.source_id IN (?,?)", (ids["et"], ids["gnews"]))}
        g, e = rows[ids["gnews"]], rows[ids["et"]]
        check("the suffix is stripped and the echo-only summary dropped",
              dedup.story_text(g) == (HEADLINE, None), str(dedup.story_text(g)))
        check("an ordinary article's text is untouched",
              dedup.story_text(e) == (e["title_raw"], e["summary_raw"]))
        metric = similarity.build(cfg)
        metric.fit([dedup.story_text(r) for r in conn.execute(
            "SELECT a.*, vp.source_title FROM articles a JOIN v_article_publisher vp ON vp.article_id=a.id")])
        threshold = float(cfg.get("dedup.near_dup_threshold"))
        clean = metric.score(metric.vectorise(*dedup.story_text(g)), metric.vectorise(*dedup.story_text(e))).similarity
        raw = metric.score(metric.vectorise(g["title_raw"], g["summary_raw"]),
                           metric.vectorise(e["title_raw"], e["summary_raw"])).similarity
        check(f"cleaned copy scores above the threshold ({clean:.3f} >= {threshold})", clean >= threshold)
        # Measured, not assumed: on this fixture the raw copy ALSO clears the threshold (0.739 when
        # written), so cleaning is not shown to decide the match here. What it does is raise it.
        check(f"cleaning raises the copy's score ({raw:.3f} -> {clean:.3f})", clean > raw)
        conn.close()

        print("\n== 8. a batch that fails part-way stores nothing ==")
        def failing(atomic: bool) -> int:
            cfg, conn, ids = fresh_db(tmp, f"atomic_{atomic}")
            # Exactly the 2026-11-01 failure: the code ran before its migration was applied.
            conn.execute("DROP TABLE article_publishers")
            _, parsed = ingest.parse_feed(rss([gnews_item(HEADLINE, "Mint", "https://www.livemint.com",
                                                          "CBMiTUlOVA", 50)]), NOW, cfg)
            fn = ingest.store_atomic if atomic else ingest.store
            try:
                fn(conn, ids["gnews"], parsed, cfg, item_attribution=True)
            except sqlite3.OperationalError:
                pass
            n = conn.execute("SELECT COUNT(*) FROM articles").fetchone()[0]
            conn.close()
            return n
        check("store_atomic: the article is rolled back with its failed attribution", failing(True) == 0)
        # Plain store() now rolls back the ITEM whose write fails (a per-item savepoint), so the
        # single-item 2026-11-01 case no longer strands an article even without the batch guard.
        check("plain store no longer strands the failing article itself", failing(False) == 0)

        def failing_second(atomic: bool) -> tuple[int, int]:
            # What the batch guard is still for: item 1 stores, item 2's attribution fails.
            cfg, conn, ids = fresh_db(tmp, f"atomic2_{atomic}")
            _, parsed = ingest.parse_feed(rss([
                gnews_item(HEADLINE, "Mint", "https://www.livemint.com", "CBMiTUlOVA", 50),
                gnews_item("RBI keeps repo rate unchanged at 5.25%", "Mint",
                           "https://www.livemint.com", "CBMiTUlOVB", 40)]), NOW, cfg)
            calls = {"n": 0}
            real = ingest._attribute

            def attribute_then_fail(*a, **k):
                calls["n"] += 1
                if calls["n"] == 2:
                    raise sqlite3.OperationalError("no such table: article_publishers")
                return real(*a, **k)
            ingest._attribute = attribute_then_fail
            fn = ingest.store_atomic if atomic else ingest.store
            try:
                fn(conn, ids["gnews"], parsed, cfg, item_attribution=True)
            except sqlite3.OperationalError:
                pass
            finally:
                ingest._attribute = real
            n = conn.execute("SELECT COUNT(*) FROM articles").fetchone()[0]
            open_txn = conn.in_transaction
            conn.close()
            return n, open_txn
        check("plain store keeps item 1 of a batch whose item 2 fails (no batch atomicity)",
              failing_second(False) == (1, False))
        check("store_atomic stores nothing from that batch (the guard is load-bearing)",
              failing_second(True) == (0, False))

        print("\n== 9. stranded articles are repaired from their stored payload ==")
        cfg, conn, ids = fresh_db(tmp, "backfill")
        ingest_feed(conn, cfg, ids["gnews"], [gnews_item(HEADLINE, "Mint", "https://www.livemint.com",
                                                         "CBMiTUlOVA", 50)], item_attribution=False)
        before = conn.execute("SELECT COUNT(*) FROM article_publishers").fetchone()[0]
        res = ingest.backfill_attribution(conn, cfg, [ids["gnews"]])
        key = conn.execute("SELECT p.key FROM article_publishers ap JOIN publishers p ON p.id=ap.publisher_id"
                           ).fetchone()
        check("an unattributed Google article is attributed from its stored bytes",
              before == 0 and res["attributed"] == 1 and key and key[0] == "livemint.com", f"{res} {key}")
        check("a second run finds nothing to do", ingest.backfill_attribution(conn, cfg, [ids["gnews"]])
              == {"attributed": 0, "no_source": 0, "in_story": 0})
        conn.close()

        print("\n== 7. config refuses a Google News feed attributed at feed level ==")
        raw_cfg = yaml.safe_load(Path("config.yaml").read_text())
        raw_cfg["database"]["path"] = "t.db"
        raw_cfg["sources"].append({"key": "gn_bad", "name": "x", "tier": 3, "feed_url": GNEWS_FEED})
        bad = tmp / "bad.yaml"; bad.write_text(yaml.safe_dump(raw_cfg))
        try:
            load(bad); refused = False
        except ConfigError:
            refused = True
        check("missing attribution on news.google.com is refused", refused)
        raw_cfg["sources"][-1]["attribution"] = "item_source"
        bad.write_text(yaml.safe_dump(raw_cfg))
        try:
            load(bad); accepted = True
        except ConfigError as exc:
            accepted = False; print("   ", exc)
        check("and accepted with attribution: item_source", accepted)
    finally:
        shutil.rmtree(tmp, ignore_errors=True)

    print(f"\n{len(PASS)} passed, {len(FAIL)} failed")
    return 1 if FAIL else 0


if __name__ == "__main__":
    sys.exit(_summary.run(main, PASS, FAIL))
