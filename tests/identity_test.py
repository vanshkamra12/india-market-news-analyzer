"""Fetch identity vs semantic identity (Item 1).

The property under test: changing the text normaliser must be a REPROCESS, not a
rebuild. Article rows are untouched and only derived (article_id, normaliser_version)
rows move. Before the split, `content_hash` was both the semantic key and the uniqueness
constraint, so a normaliser change would have re-ingested every article as new -- a
silent duplicate explosion.

    ./.venv/bin/python -m tests.identity_test
"""

from __future__ import annotations

import shutil
import sqlite3
import sys
import tempfile
from pathlib import Path

import yaml

from newsfeed import db, semantics
from newsfeed.config import load
from newsfeed.determinism import sha256_bytes
from tests import _summary

PASS, FAIL = [], []


def check(name: str, condition: bool, detail: str = "") -> None:
    (PASS if condition else FAIL).append(name)
    print(f"  [{'PASS' if condition else 'FAIL'}] {name}"
          f"{(' -- ' + detail) if detail and not condition else ''}")


def make_db(tmp: Path, normaliser_version: str):
    raw = yaml.safe_load(Path("config.yaml").read_text())
    raw["database"]["path"] = "t.db"
    raw["normalisation"]["version"] = normaliser_version
    path = tmp / f"config-{normaliser_version}.yaml"
    path.write_text(yaml.safe_dump(raw, allow_unicode=True))
    return load(path)


def nse_timestamp_section() -> None:
    """NSE's "24-Aug-2026 17:39:16" must parse, and must be read as IST.

    Enabling the NSE feeds exposed two bugs in succession, both silent and both 5.5 hours wide.

    1. The loose parser required WHITESPACE between day and month, so the hyphenated NSE form was
       "unparseable". The item was then stored with published_at = fetched_at, trust untrusted and
       t0_unbounded -- a filing from weeks earlier recorded as having arrived the instant we
       polled, which would corrupt any latency or event measurement built on it.
    2. With hyphens accepted, the timezone detector's "[+-]\d{2}:?\d{2}" matched "-2026" inside
       the date. had_timezone came back True for a stamp with no zone at all, the naive-means-IST
       correction was skipped, and an IST wall clock was recorded as UTC. Anchoring the offset to
       the end of the string did not fix it either: in the date-only form "24-Aug-2026" the YEAR is
       at the end. A real offset is always preceded by a clock time, which is now required.

    Both bugs produced plausible-looking timestamps, which is why they are pinned here.
    """
    print("\n== NSE hyphenated timestamps parse, and are read as IST ==")
    from newsfeed import timestamps as T
    cases = [
        ("24-Aug-2026 17:39:16", False, "2026-08-24 12:09:16+00:00"),
        ("08-Oct-2026 12:41",    False, "2026-10-08 07:11:00+00:00"),
        ("10-Oct-2026 00:02:59", False, "2026-10-09 18:32:59+00:00"),
        ("24-Aug-2026",          False, "2026-08-23 18:30:00+00:00"),
        ("2026-10-08T12:41:00+05:30",      True, "2026-10-08 07:11:00+00:00"),
        ("Fri, 09 Oct 2026 14:00:00 GMT",  True, "2026-10-09 14:00:00+00:00"),
        ("Thu, 08 Oct 2026 13:30:00 +0200", True, "2026-10-08 11:30:00+00:00"),
        ("2026-10-08T12:41:00Z",           True, "2026-10-08 12:41:00+00:00"),
        ("9 Oct 2026 10:00",    False, "2026-10-09 04:30:00+00:00"),
        # SEBI: date-only WITH an explicit zone. Midnight IST, not 5.5 hours before it.
        ("31 Aug, 2026 +0530",  True,  "2026-08-30 18:30:00+00:00"),
        ("08 Oct, 2026 +0530",  True,  "2026-10-07 18:30:00+00:00"),
        ("2026-10-09",          False, "2026-10-08 18:30:00+00:00"),
    ]
    for raw, want_tz, want in cases:
        r = T.parse_raw(raw, None, "item.pubDate")
        check(f"{raw!r} -> {r.dt_utc} (had_tz={r.had_timezone})",
              r.had_timezone == want_tz and str(r.dt_utc) == want)
    check("genuine rubbish is still unparseable",
          T.parse_raw("rubbish", None, "x").parse_error == "unparseable")

    print("\n  -- falsifiability: the two previous regexes, reinstated --")
    import re
    old_loose = re.compile(
        r"^\s*(?P<d>\d{1,2})\s+(?P<mon>[A-Za-z]{3,9})\s*,?\s*(?P<y>\d{4})"
        r"(?:\s+(?P<h>\d{1,2}):(?P<mi>\d{2})(?::(?P<s>\d{2}))?)?"
        r"(?:\s*(?P<tz>[+-]\d{2}:?\d{2}))?\s*$")
    check("the whitespace-only loose regex rejects the NSE form entirely",
          old_loose.match("24-Aug-2026 17:39:16") is None)
    old_tz = re.compile(r"(?:[+-]\d{2}:?\d{2}|\bZ\b|Z$)", re.IGNORECASE)
    check("the unanchored tz regex wrongly sees a timezone in '24-Aug-2026 17:39:16'",
          old_tz.search("24-Aug-2026 17:39:16") is not None)
    anchored_tz = re.compile(r"(?:[+-]\d{2}:?\d{2}\s*$|\bZ\b|Z$)", re.IGNORECASE)
    check("and anchoring alone still wrongly sees one in the date-only '24-Aug-2026'",
          anchored_tz.search("24-Aug-2026") is not None)
    clock_only_tz = re.compile(
        r"(?:\d{1,2}:\d{2}(?::\d{2})?\s*[+-]\d{2}:?\d{2}\s*$|\bZ\b|Z$)", re.IGNORECASE)
    check("and requiring a clock time MISSES the real zone in SEBI's '31 Aug, 2026 +0530'",
          clock_only_tz.search("31 Aug, 2026 +0530") is None)
    check("the shipped regex sees SEBI's zone",
          T._TZ_RE.search("31 Aug, 2026 +0530") is not None)
    check("the shipped regex sees neither",
          T._TZ_RE.search("24-Aug-2026 17:39:16") is None
          and T._TZ_RE.search("24-Aug-2026") is None)


def main() -> int:
    tmp = Path(tempfile.mkdtemp(prefix="newsfeed-identity-"))
    cfg = make_db(tmp, "norm-A")
    conn = db.connect(cfg)
    db.migrate(conn)

    now = db.utcnow()
    source = conn.execute(
        "INSERT INTO sources(key,name,tier,feed_url,created_at,updated_at) "
        "VALUES (?,?,?,?,?,?)", ("s", "S", 0, "https://e.invalid/f", now, now)).lastrowid

    titles = [
        "Govt raises ethanol blending target to 25% for ESY 2027",
        "श्री राजनाथ सिंह ने लखनऊ छावनी में 100 बेड का अस्पताल राष्ट्र को समर्पित किया",
        "Infosys says deal pipeline stable in Q2 — sources",
    ]
    for i, title in enumerate(titles):
        payload = f"entry-{i}".encode()
        sha = sha256_bytes(payload)
        raw_id = conn.execute(
            "INSERT INTO raw_payloads(source_id,payload_format,payload_zlib,payload_sha256,"
            "payload_bytes,fetched_at,created_at) VALUES (?,?,?,?,?,?,?)",
            (source, "f", payload, sha, len(payload), now, now)).lastrowid
        aid = conn.execute(
            "INSERT INTO articles(source_id,raw_payload_id,url,fetch_identity,title_raw,"
            "summary_raw,published_at,published_at_trust,published_at_flags,fetched_at,"
            "ingested_at) VALUES (?,?,?,?,?,?,?,?,?,?,?)",
            (source, raw_id, f"https://e.invalid/{i}", sha, title, "summary text",
             "2026-09-08T09:00:00.000Z", "trusted", "[]",
             "2026-09-08T09:01:00.000Z", now)).lastrowid
        semantics.store(conn, aid, title, "summary text", f"https://e.invalid/{i}", cfg)

    articles_before = conn.execute("SELECT COUNT(*) FROM articles").fetchone()[0]
    sem_a = conn.execute("SELECT COUNT(*) FROM article_semantics").fetchone()[0]
    check("fixture stored", articles_before == 3 and sem_a == 3, f"{articles_before}/{sem_a}")

    print("\n== fetch identity is the only idempotency guard ==")
    dup = conn.execute("SELECT fetch_identity, raw_payload_id, url, title_raw "
                       "FROM articles LIMIT 1").fetchone()
    try:
        conn.execute(
            "INSERT INTO articles(source_id,raw_payload_id,url,fetch_identity,title_raw,"
            "published_at,published_at_trust,published_at_flags,fetched_at,ingested_at) "
            "VALUES (?,?,?,?,?,?,?,?,?,?)",
            (source, dup["raw_payload_id"], dup["url"], dup["fetch_identity"],
             dup["title_raw"], "2026-09-08T09:00:00.000Z", "trusted", "[]",
             "2026-09-08T09:01:00.000Z", now))
        ok = False
        detail = "duplicate fetch identity was ACCEPTED"
    except sqlite3.IntegrityError as exc:
        ok, detail = True, str(exc)
    check("re-inserting identical fetch identity is refused", ok, detail)
    check("the guard is on fetch_identity, not a normalised hash",
          "fetch_identity" in detail, detail)

    print("\n== changing the normaliser is a REPROCESS, not a rebuild ==")
    conn.close()
    cfg_b = make_db(tmp, "norm-B")           # same DB file, different normaliser version
    conn = db.connect(cfg_b)

    result = semantics.reprocess(conn, cfg_b)
    check("article count is unchanged after a normaliser change",
          result["articles_before"] == result["articles_after"] == articles_before,
          f"{result['articles_before']} -> {result['articles_after']}")
    check("no article row was rewritten or duplicated",
          conn.execute("SELECT COUNT(*) FROM articles").fetchone()[0] == articles_before)

    versions = {r["normaliser_version"] for r in
                conn.execute("SELECT DISTINCT normaliser_version FROM article_semantics")}
    check("both normaliser versions are present side by side", len(versions) == 2, str(versions))
    new_rows = conn.execute(
        "SELECT COUNT(*) FROM article_semantics WHERE normaliser_version=?",
        (cfg_b.version_of("normalisation"),)).fetchone()[0]
    check("derived rows were written for the new version", new_rows == articles_before,
          str(new_rows))
    old_rows = conn.execute(
        "SELECT COUNT(*) FROM article_semantics WHERE normaliser_version=?",
        (cfg.version_of("normalisation"),)).fetchone()[0]
    check("the previous version's derived rows are retained, not overwritten",
          old_rows == articles_before, str(old_rows))

    print("\n== script detection (item 4) ==")
    langs = {r["title_raw"][:12]: r["language"] for r in conn.execute(
        "SELECT a.title_raw, s.language FROM articles a JOIN article_semantics s "
        "ON s.article_id=a.id WHERE s.normaliser_version=?",
        (cfg_b.version_of("normalisation"),))}
    values = sorted(langs.values())
    check("Hindi and English are distinguished", values == ["en", "en", "hi"], str(values))
    check("detection is deterministic",
          semantics.detect_language("श्री राजनाथ सिंह") == "hi"
          and semantics.detect_language("Infosys Q2 results") == "en"
          and semantics.detect_language("12345 ###") == "und")

    conn.close()
    shutil.rmtree(tmp)
    nse_timestamp_section()
    print(f"\n{len(PASS)} passed, {len(FAIL)} failed")
    if FAIL:
        print("failed: " + ", ".join(FAIL))
    return 1 if FAIL else 0


if __name__ == "__main__":
    sys.exit(_summary.run(main, PASS, FAIL))
