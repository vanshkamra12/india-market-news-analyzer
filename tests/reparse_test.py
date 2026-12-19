"""Re-interpretation tests: the partial-batch guard, on the live reparse() path.

    ./.venv/bin/python -m tests.reparse_test

The guard exists because `assess_feed` is a statistic over one poll's batch, and a reparse can
only see the items that were STORED. Reconstructed from the two or three stored items of a later
poll, it declares "suspect" for feeds whose timestamps are in fact fine -- a full-corpus trial
downgraded 44% of articles that way. These tests drive `reparse()` itself rather than the guard's
helper, because the guard's first shipped version crashed on its own first invocation (it read a
column the driver query did not select) and no test noticed: nothing had ever executed that branch.
"""

from __future__ import annotations

import datetime as dt
import json
import shutil
import sqlite3
import sys
import tempfile
import zlib
from pathlib import Path

import yaml

from newsfeed import db, reparse
from newsfeed.config import load
from tests import _summary

PASS, FAIL = [], []

# Five properly zoned, distinct, plausible stamps from one real poll. At n=5 assess_feed calls
# them trusted; at n=2 it calls them suspect. That difference is the artefact, in one line.
STAMPS = ["Tue, 08 Sep 2026 13:25:27 +0530", "Tue, 08 Sep 2026 12:10:02 +0530",
          "Tue, 08 Sep 2026 11:47:19 +0530", "Tue, 08 Sep 2026 10:30:00 +0530",
          "Tue, 08 Sep 2026 09:05:44 +0530"]
FETCHED = "2026-09-08T08:00:00.000Z"


def check(name: str, condition: bool, detail: str = "") -> None:
    (PASS if condition else FAIL).append(name)
    print(f"  [{'PASS' if condition else 'FAIL'}] {name}"
          f"{(' -- ' + detail) if detail and not condition else ''}")


def build(tmp: Path, *, items_seen: int, stored: int, stored_value,
          trust: str = "trusted", flags: str = '["feed_ts_ok"]', dated: bool = True,
          unc: float | None = None):
    """One source, one poll claiming `items_seen` items, `stored` of them actually kept."""
    raw = yaml.safe_load(Path("config.yaml").read_text())
    raw["database"]["path"] = "t.db"
    (tmp / "config.yaml").write_text(yaml.safe_dump(raw))
    cfg = load(tmp / "config.yaml")
    conn = db.connect(cfg)
    db.migrate(conn)
    conn.row_factory = sqlite3.Row
    now = db.utcnow()

    sid = conn.execute(
        "INSERT INTO sources(key,name,tier,feed_url,created_at,updated_at) VALUES (?,?,?,?,?,?)",
        ("nse", "NSE", 0, "https://nse.invalid/f", now, now)).lastrowid
    flid = conn.execute(
        "INSERT INTO fetch_log(source_id,started_at,http_status,items_seen,items_new) "
        "VALUES (?,?,?,?,?)", (sid, FETCHED, 200, items_seen, stored)).lastrowid

    ids = []
    for i in range(stored):
        entry = {"title": f"T{i}", "link": f"https://nse.invalid/{i}"}
        if dated:
            entry["published"] = STAMPS[i]
        entry = json.dumps(entry)
        blob = zlib.compress(entry.encode())
        pid = conn.execute(
            "INSERT INTO raw_payloads(source_id,fetch_log_id,payload_format,payload_zlib,"
            "payload_sha256,payload_bytes,fetched_at,created_at) VALUES (?,?,?,?,?,?,?,?)",
            (sid, flid, "feedparser_entry_json_v1", blob, f"{i}".ljust(64, "0"),
             len(blob), FETCHED, now)).lastrowid
        ids.append(conn.execute(
            "INSERT INTO articles(source_id,raw_payload_id,url,fetch_identity,title_raw,"
            "published_at,published_at_trust,published_at_flags,fetched_at,ingested_at,"
            "t0_uncertainty_sec) VALUES (?,?,?,?,?,?,?,?,?,?,?)",
            (sid, pid, f"https://nse.invalid/{i}", f"fi{i}".ljust(64, "0"), f"T{i}",
             stored_value[i] if isinstance(stored_value, (list, tuple)) else stored_value,
             trust, flags, FETCHED, now, unc)).lastrowid)
    conn.commit()
    return cfg, conn, ids


def interpreted(conn, article_id):
    r = conn.execute("SELECT published_at, trust, flags FROM article_timestamps "
                     "WHERE article_id=? ORDER BY id DESC LIMIT 1", (article_id,)).fetchone()
    return (r["published_at"], r["trust"], json.loads(r["flags"] or "[]")) if r else (None, None, [])


def main() -> int:
    # The stamp the corrected parser produces for STAMPS[0]: 13:25:27 +0530 -> 07:55:27Z.
    TRUE = "2026-09-08T07:55:27"
    # Each stamp's own correct value: +0530 -> UTC, per item.
    CORRECT = ["2026-09-08T07:55:27", "2026-09-08T06:40:02"]
    WRONG = "2026-09-08T08:00:00"  # what the broken parser stored: fetched_at

    print("== a PARTIAL batch corrects the value but carries trust forward ==")
    tmp = Path(tempfile.mkdtemp(prefix="newsfeed-reparse-"))
    cfg, conn, ids = build(tmp, items_seen=5, stored=2, stored_value=WRONG)
    st = reparse.reparse(conn, cfg, progress_every=10_000)
    value, trust, flags = interpreted(conn, ids[0])

    check("the guard's branch actually RAN (the crash proved it never had)",
          st.get("partial_value_only", 0) == 2, f"partial_value_only={st.get('partial_value_only')}")
    check("the poll was recognised as partial", st["batch_partial"] == 1 and st["batch_complete"] == 0,
          f"partial={st['batch_partial']} complete={st['batch_complete']}")
    check("the wrong VALUE is corrected", str(value)[:19] == TRUE, f"{value} != {TRUE}")
    check("the original TRUST is carried forward, not recomputed", trust == "trusted", str(trust))
    check("the reconstruction's feed verdict is discarded", "feed_ts_suspect" not in flags, str(flags))
    check("the original feed flags are preserved", "feed_ts_ok" in flags, str(flags))
    check("the row says its trust was carried, not derived",
          "reparse:trust_carried_forward" in flags, str(flags))
    check("the row says it came from partial evidence",
          "reparse:batch_partial" in flags, str(flags))
    conn.close(); shutil.rmtree(tmp, ignore_errors=True)

    print("\n== FALSIFIABILITY: the same two items, called a COMPLETE batch ==")
    # Identical data and identical stored values; only items_seen changes, so the guard no longer
    # applies. If this does NOT downgrade, the guard is protecting nothing and the test is blind.
    tmp = Path(tempfile.mkdtemp(prefix="newsfeed-reparse-"))
    cfg, conn, ids = build(tmp, items_seen=2, stored=2, stored_value=WRONG)
    st = reparse.reparse(conn, cfg, progress_every=10_000)
    value, trust, flags = interpreted(conn, ids[0])
    check("without the guard the batch is treated as complete", st["batch_complete"] == 1)
    check("GUARD IS LOAD-BEARING: trust is recomputed down to inferred", trust == "inferred",
          f"trust={trust} -- if this is 'trusted', the guard is untested")
    check("and the spurious feed verdict appears", "feed_ts_suspect" in flags, str(flags))
    check("the guard's marker is absent on this path",
          "reparse:trust_carried_forward" not in flags, str(flags))
    conn.close(); shutil.rmtree(tmp, ignore_errors=True)

    print("\n== a PARTIAL batch whose value is unchanged is skipped entirely ==")
    # Nothing to correct, so writing a row could only invite a spurious downgrade.
    tmp = Path(tempfile.mkdtemp(prefix="newsfeed-reparse-"))
    cfg, conn, ids = build(tmp, items_seen=5, stored=2, stored_value=CORRECT)
    st = reparse.reparse(conn, cfg, progress_every=10_000)
    value, trust, flags = interpreted(conn, ids[0])
    check("already-correct rows on a partial batch are skipped",
          st.get("skipped_partial_unchanged", 0) == 2,
          f"skipped={st.get('skipped_partial_unchanged')}")
    check("no interpretation row is written for them", value is None, str(value))
    check("so a correct corpus cannot be downgraded by a re-run", st["changed_trust"] == 0,
          f"changed_trust={st['changed_trust']}")
    conn.close(); shutil.rmtree(tmp, ignore_errors=True)

    print("\n== a timestamp recovered from the DOCUMENT PAGE is never reinterpreted ==")
    # PIB: the feed entry has no date, the stored value came from the release page. The entry
    # can only yield a fetched_at fallback, which must not replace the page's value.
    PAGE = "2026-09-08T07:13:00"
    DOC_FLAGS = '["doc_date:extract-1","doc_rule:pib_prdatetime"]'
    for seen, label in ((2, "complete"), (5, "partial")):
        tmp = Path(tempfile.mkdtemp(prefix="newsfeed-reparse-"))
        cfg, conn, ids = build(tmp, items_seen=seen, stored=2, stored_value=PAGE,
                               trust="document", flags=DOC_FLAGS, dated=False)
        st = reparse.reparse(conn, cfg, progress_every=10_000)
        value, trust, flags = interpreted(conn, ids[0])
        check(f"{label} batch: page-recovered rows are skipped",
              st.get("skipped_document", 0) == 2, f"skipped_document={st.get('skipped_document')}")
        check(f"{label} batch: no fetched_at fallback is written over the page value",
              value is None, f"wrote {value} {trust} {flags}")
        eff = conn.execute("SELECT published_at, published_at_trust FROM v_article_published "
                           "WHERE article_id=?", (ids[0],)).fetchone()
        check(f"{label} batch: the effective timestamp is still the page's",
              str(eff[0])[:19] == PAGE and eff[1] == "document", str(tuple(eff)))
        conn.close(); shutil.rmtree(tmp, ignore_errors=True)

    print("\n== carry-forward comes from the CURRENT interpretation, not the articles column ==")
    # Two NSE-like rows stored with the fetched_at fallback (untrusted, parse failure). An earlier
    # version (ts-2) already corrected both to `inferred`. A ts-3 pass over a PARTIAL batch must
    # keep that: carrying from the articles column would restore the parse-failure `untrusted`.
    tmp = Path(tempfile.mkdtemp(prefix="newsfeed-reparse-"))
    cfg, conn, ids = build(tmp, items_seen=5, stored=2, stored_value=WRONG, trust="untrusted",
                           flags='["parse_failed","fallback_fetched_at"]', unc=300.0)
    new_version = str(cfg.get("timestamps.parser_version"))
    check("the configured version is not the earlier one", new_version != "ts-2", new_version)
    reparse.register_version(conn, "ts-2")
    STALE = "2026-09-08T01:10:02"           # ts-2's value for item 1; ts-3 corrects it
    for aid, val in ((ids[0], CORRECT[0]), (ids[1], STALE)):
        conn.execute("INSERT INTO article_timestamps(article_id,parser_version,published_at,trust,"
                     "flags,t0_uncertainty_sec,created_at) VALUES (?,?,?,?,?,?,?)",
                     (aid, "ts-2", val + ".000Z", "inferred",
                      '["naive_assumed_ist","feed_ts_ok","reparse:batch_complete"]', None, FETCHED))
    conn.commit()
    st = reparse.reparse(conn, cfg, progress_every=10_000)
    cur = conn.execute("SELECT version FROM timestamp_parser_versions WHERE is_current=1").fetchone()[0]
    check("the new version is current after the pass", cur == new_version, cur)
    v1, t1, f1 = interpreted(conn, ids[1])
    check("a corrected VALUE takes the new parse", str(v1)[:19] == CORRECT[1], str(v1))
    check("and its trust comes from ts-2 (inferred), not the stored column (untrusted)",
          t1 == "inferred", f"trust={t1}")
    check("its feed flags come from ts-2 too", "feed_ts_ok" in f1, str(f1))
    v0, t0, f0 = interpreted(conn, ids[0])
    check("an UNCHANGED row with an earlier reinterpretation is re-issued under the new version",
          str(v0)[:19] == CORRECT[0] and "reparse:carried_unchanged" in f0, f"{v0} {f0}")
    eff = {r[0]: (str(r[1])[:19], r[2], r[3]) for r in conn.execute(
        "SELECT article_id, published_at, published_at_trust, timestamp_parser_version "
        "FROM v_article_published WHERE article_id IN (?,?)", (ids[0], ids[1]))}
    check("so through the view NEITHER row reverts to the stored fallback or loses trust",
          eff[ids[0]] == (CORRECT[0], "inferred", new_version)
          and eff[ids[1]] == (CORRECT[1], "inferred", new_version), str(eff))
    conn.close(); shutil.rmtree(tmp, ignore_errors=True)

    print(f"\n{len(PASS)} passed, {len(FAIL)} failed")
    for f in FAIL:
        print(f"  FAILED: {f}")
    return 1 if FAIL else 0


if __name__ == "__main__":
    sys.exit(_summary.run(main, PASS, FAIL))
