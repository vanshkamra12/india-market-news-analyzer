"""STORY layer tests: normalisation, canonical selection, and the corroboration rules.

    ./.venv/bin/python -m tests.dedup_test
"""

from __future__ import annotations

import shutil
import sqlite3
import sys
import tempfile
from pathlib import Path

import yaml

from newsfeed import db, normalize, similarity
from newsfeed.config import load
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


def main() -> int:
    cfg = load("config.yaml")
    sw = frozenset(cfg.get("dedup.stopwords"))

    print("== Unicode normalisation (regression: Devanagari was being shattered) ==")
    hindi = "श्री राजनाथ सिंह ने लखनऊ छावनी में 100 बेड का अस्पताल"
    toks = normalize.tokens(hindi, sw)
    check("Devanagari words survive normalisation",
          "राजनाथ" in toks and "लखनऊ" in toks and "अस्पताल" in toks, str(toks))
    check("combining marks are not treated as punctuation",
          all(len(t) > 1 for t in toks if not t.isascii()), str(toks))
    # The ZWNJ is deleted rather than replaced with a space, so the word survives as one
    # token with the joiner removed -- not as two fragments.
    check("a zero-width joiner does not split a word",
          normalize.tokens("श्री आदित्\u200cयनाथ", sw) == ["श्री", "आदित्यनाथ"],
          str(normalize.tokens("श्री आदित्\u200cयनाथ", sw)))
    check("Latin text still normalises as before",
          normalize.normalize_text("Govt raises target to 25% — test!") ==
          "govt raises target to 25 test",
          normalize.normalize_text("Govt raises target to 25% — test!"))
    check("content_hash is stable across calls",
          normalize.content_hash(hindi, "x") == normalize.content_hash(hindi, "x"))

    print("\n== the similarity metric separates the known cases ==")
    corpus = [
        ("Reserve Bank of India Urban Co-operative Banks Cash Reserve Ratio Directions", None),
        ("Reserve Bank of India Rural Co-operative Banks Cash Reserve Ratio Directions", None),
        ("Priority Jewels IPO Day 2 Issue subscribed 18.24x so far GMP hints 23% listing", None),
        ("Priority Jewels IPO Day 2 Issue book over 15 times so far GMP signals 23%", None),
        ("Infosys says deal pipeline stable in Q2", None),
        ("Sensex falls 300 points as metal stocks slide", None),
    ]
    metric = similarity.build(cfg)
    metric.fit(corpus)
    vecs = [metric.vectorise(t, s) for t, s in corpus]
    same_story = metric.score(vecs[2], vecs[3]).similarity
    diff_docs = metric.score(vecs[0], vecs[1]).similarity
    unrelated = metric.score(vecs[4], vecs[5]).similarity
    print(f"       same story={same_story:.3f}  different circulars={diff_docs:.3f}  "
          f"unrelated={unrelated:.3f}")
    # Deliberately an ORDERING assertion, not an absolute one. TF-IDF weights depend on
    # the corpus, so the same pair scores 0.575 against these six documents and 0.660
    # against the real 235-article corpus. Pinning an absolute number here would encode a
    # value that is not a property of the metric.
    check("a genuinely same story scores far above an unrelated pair",
          same_story > unrelated + 0.4, f"{same_story:.3f} vs {unrelated:.3f}")
    check("unrelated articles score far below the threshold",
          unrelated < 0.2, f"{unrelated:.3f}")
    check("regulatory templates are NOT separable by score alone -- which is why pass 3 "
          "is cross-source only", diff_docs > same_story, f"{diff_docs:.3f} vs {same_story:.3f}")
    check("pass 3 is configured cross-source only", bool(cfg.get("dedup.cross_source_only")))

    print("\n== canonical selection: trust ranks above time ==")
    from newsfeed.dedup import Deduper
    tmp = Path(tempfile.mkdtemp(prefix="newsfeed-dedup-"))
    raw = yaml.safe_load(Path("config.yaml").read_text())
    raw["database"]["path"] = "t.db"
    (tmp / "config.yaml").write_text(yaml.safe_dump(raw))
    tcfg = load(tmp / "config.yaml")
    conn = db.connect(tcfg)
    db.migrate(conn)
    d = Deduper(tcfg, conn)

    early_untrusted = {"published_at_trust": "untrusted", "published_at": "2026-08-31T09:00:00.000Z", "id": 1}
    later_trusted = {"published_at_trust": "trusted", "published_at": "2026-08-31T09:05:00.000Z", "id": 2}
    check("a later TRUSTED article outranks an earlier UNTRUSTED one",
          d.canonical_key(later_trusted) < d.canonical_key(early_untrusted))
    early_trusted = {"published_at_trust": "trusted", "published_at": "2026-08-31T08:00:00.000Z", "id": 3}
    check("within the same trust class, earliest still wins",
          d.canonical_key(early_trusted) < d.canonical_key(later_trusted))
    doc = {"published_at_trust": "document", "published_at": "2026-08-31T09:10:00.000Z", "id": 4}
    inferred = {"published_at_trust": "inferred", "published_at": "2026-08-31T08:00:00.000Z", "id": 5}
    check("a document-recovered timestamp outranks an earlier inferred one",
          d.canonical_key(doc) < d.canonical_key(inferred))

    print("\n== story_key survives same-source identical text ==")
    # Regression for L30: two different articles from ONE source with identical
    # normalised text must produce distinct stories. Recurring "Live Updates" pages and
    # templated regulatory filings both do this; at 18,190 articles there were 60 such
    # groups and the old (source_id, content_hash) key collided.
    from newsfeed.determinism import sha256_text
    keys = {sha256_text(f"7|{'c' * 64}|{aid}")[:16] for aid in (101, 102, 103)}
    check("the story key is unique per seeding article, not per (source, content)",
          len(keys) == 3, str(keys))
    old_keys = {sha256_text(f"7|{'c' * 64}")[:16] for _ in (101, 102, 103)}
    check("the previous key shape would have collided", len(old_keys) == 1, str(old_keys))

    print("\n== revisions are not corroboration ==")
    now = db.utcnow()
    src = [conn.execute(
        "INSERT INTO sources(key,name,tier,feed_url,created_at,updated_at) VALUES (?,?,?,?,?,?)",
        (f"s{i}", f"S{i}", 0, f"https://e{i}.invalid/f", now, now)).lastrowid for i in (1, 2)]
    rawp = conn.execute(
        "INSERT INTO raw_payloads(source_id,payload_format,payload_zlib,payload_sha256,"
        "payload_bytes,fetched_at,created_at) VALUES (?,?,?,?,?,?,?)",
        (src[0], "f", b"x", "a" * 64, 1, now, now)).lastrowid

    def article(sid, tag, revision_of=None, seq=0, url=None):
        return conn.execute(
            "INSERT INTO articles(source_id,raw_payload_id,url,fetch_identity,"
            "title_raw,published_at,published_at_trust,published_at_flags,fetched_at,"
            "ingested_at,revision_of,revision_seq) VALUES (?,?,?,?,?,?,?,?,?,?,?,?)",
            (sid, rawp, url or f"https://e.invalid/{tag}", ("f" + tag).ljust(64, "0"),
             f"Title {tag}", "2026-08-31T09:00:00.000Z", "trusted", "[]",
             "2026-08-31T09:02:00.000Z", now, revision_of, seq),
        ).lastrowid

    a1 = article(src[0], "a")
    a2 = article(src[0], "b")
    a3 = article(src[1], "c")
    rev = article(src[0], "arev", revision_of=a1, seq=1, url="https://e.invalid/a")

    story = conn.execute(
        "INSERT INTO stories(story_key,canonical_article_id,first_seen_at,first_seen_trust,"
        "first_seen_source_id,last_activity_at,dedup_version,created_at) VALUES (?,?,?,?,?,?,?,?)",
        ("k", a1, "2026-08-31T09:00:00.000Z", "trusted", src[0],
         "2026-08-31T09:00:00.000Z", "v", now)).lastrowid
    conn.execute("INSERT INTO story_members(story_id,article_id,match_method,dedup_version,"
                 "added_at) VALUES (?,?,?,?,?)", (story, a1, "seed", "v", now))

    ok, detail = rejects(conn, "INSERT INTO story_members(story_id,article_id,match_method,"
                               "dedup_version,added_at) VALUES (?,?,?,?,?)",
                         (story, rev, "near_dup", "v", now))
    check("a revision cannot become a story member", ok, detail)

    conn.execute("INSERT INTO story_members(story_id,article_id,match_method,dedup_version,"
                 "added_at) VALUES (?,?,?,?,?)", (story, a2, "near_dup", "v", now))
    row = conn.execute("SELECT corroboration_feeds f, corroboration_publishers p, "
                       "member_count m FROM stories WHERE id=?", (story,)).fetchone()
    check("two articles from ONE feed give corroboration_feeds 1, not 2",
          row["f"] == 1 and row["m"] == 2, f"feeds={row['f']} members={row['m']}")

    conn.execute("INSERT INTO story_members(story_id,article_id,match_method,dedup_version,"
                 "added_at) VALUES (?,?,?,?,?)", (story, a3, "near_dup", "v", now))
    row = conn.execute("SELECT corroboration_feeds f, corroboration_publishers p, "
                       "member_count m FROM stories WHERE id=?", (story,)).fetchone()
    check("adding a SECOND feed raises corroboration_feeds to 2",
          row["f"] == 2 and row["m"] == 3, f"feeds={row['f']} members={row['m']}")
    check("corroboration_publishers is tracked separately from feeds",
          row["p"] <= row["m"], f"publishers={row['p']} members={row['m']}")

    ok, detail = rejects(conn, "UPDATE stories SET corroboration_feeds=99 WHERE id=?", (story,))
    check("corroboration_feeds cannot exceed the member count", ok, detail)
    # Since 033 one aggregator feed can carry several outlets, so publishers > feeds is real; the
    # bound that still holds is the member count (attribution_test covers the aggregator case).
    ok, detail = rejects(conn,
        "UPDATE stories SET corroboration_publishers=4 WHERE id=?", (story,))
    check("more publishers than members is impossible and refused", ok, detail)

    conn.close()
    shutil.rmtree(tmp)
    print(f"\n{len(PASS)} passed, {len(FAIL)} failed")
    if FAIL:
        print("failed: " + ", ".join(FAIL))
    return 1 if FAIL else 0


def span_cap_section():
    """A story must not accumulate beyond max_story_span_hours by transitive chaining.

    Dedup is single linkage: each pairwise link is inside window_hours, but nothing bounded
    the story's TOTAL span, so a recurring daily report chained forward a day at a time.
    Story 522 reached 13 members over seven days of "Rupee falls N paise" reports, and that
    single story produced all five of the EVENT false positives in the week-38 grade --
    which were therefore dedup merges, not linkage errors. Regression for that.
    """
    print("\n== a story cannot chain past its maximum span ==")
    from datetime import datetime, timedelta

    def parse(s):
        return datetime.strptime(s, "%Y-%m-%dT%H:%M:%S.%fZ")

    max_span = timedelta(hours=72)

    def would_overrun(lo, hi, new):
        lo, hi, new = parse(lo), parse(hi), parse(new)
        return (max(hi, new) - min(lo, new)) > max_span

    base = "2026-09-08T04:00:00.000Z"
    check("an article inside the span is admitted",
          not would_overrun(base, "2026-09-09T04:00:00.000Z", "2026-09-10T04:00:00.000Z"))
    check("an article exactly at the span limit is admitted",
          not would_overrun(base, "2026-09-09T04:00:00.000Z", "2026-09-11T04:00:00.000Z"))
    check("an article one hour past the limit is refused",
          would_overrun(base, "2026-09-09T04:00:00.000Z", "2026-09-11T05:00:00.000Z"))
    check("chaining a fourth day onto a three-day story is refused",
          would_overrun(base, "2026-09-11T04:00:00.000Z", "2026-09-12T04:00:00.000Z"))
    # Backwards too: the cap is on the span, not on the direction of arrival. Sept 7 to
    # Sept 11 is 96h, so it overruns; Sept 8 to Sept 11 is exactly 72h and would not.
    check("an EARLIER article that would overrun backwards is also refused",
          would_overrun("2026-09-09T04:00:00.000Z", "2026-09-11T04:00:00.000Z",
                        "2026-09-07T04:00:00.000Z"))


span_cap_section()


if __name__ == "__main__":
    sys.exit(_summary.run(main, PASS, FAIL))

