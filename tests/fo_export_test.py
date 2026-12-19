"""F&O data export v1 (eventstudy/fo_export.py, contract eventstudy/EXPORT_CONTRACT.md).

    NEWS_SNAPSHOT=<restored snapshot.db> ./.venv/bin/python -m tests.fo_export_test

Mac only. NEWS_SNAPSHOT is a restored news corpus (`scripts/pull_archive.py --verify --keep` leaves
one at archive/verify-rebuild.db, the default). eventstudy.db is read in place, read-only.

  1. REPRODUCIBLE  -- two builds from the same inputs: every file's SHA-256 equal, manifests equal
                      except created_at, same export_id.
  2. GUARD         -- a t0 copied from an article's fetched_at, dressed with an official basis and an
                      official URL so only the by-value check can see it, must FAIL check; a t0 whose
                      basis admits it came from our clock must FAIL; the honest build must PASS.
  3. TAMPER        -- one changed byte in a file must FAIL the manifest check.
  4. CONTENT       -- date-only events carry no t0; the 19 RBI rows whose time has no recorded
                      evidence are date-only with a note; missing prices stay missing (127 archive
                      holes, no close on any missing row); timestamps are timestamp[ms, UTC].
"""
from __future__ import annotations

import datetime as dt
import json
import os
import shutil
import sqlite3
import sys
import tempfile
from pathlib import Path

from tests import _skip
from tests import _summary

_ES_DB = "eventstudy/data/eventstudy.db"
_NEWS = os.environ.get("NEWS_SNAPSHOT", "archive/verify-rebuild.db")
if __name__ == "__main__" and not _skip.have(_NEWS, _ES_DB):
    # Checked before pyarrow is imported: a machine without the data need not have pyarrow either.
    _skip.skip("F&O export over a restored corpus",
               f"needs {_NEWS} (pull_archive.py --verify --keep) and {_ES_DB}")
    sys.exit(_skip.exit_code([]))

import pyarrow as pa
import pyarrow.parquet as pq

from eventstudy import fo_export as X

PASS, FAIL = [], []
NEWS = os.environ.get("NEWS_SNAPSHOT", "archive/verify-rebuild.db")


def check(name: str, ok: bool, detail: str = "") -> None:
    (PASS if ok else FAIL).append(name)
    print(f"  [{'PASS' if ok else 'FAIL'}] {name}{(' -- ' + detail) if detail and not ok else ''}")


def main() -> int:
    if not Path(NEWS).exists():
        print(f"no news snapshot at {NEWS}; run scripts/pull_archive.py --verify --keep first")
        return 2
    tmp = Path(tempfile.mkdtemp(prefix="fo_export_test_"))
    try:
        print("\n== 1. reproducible from the same inputs ==")
        m1 = X.build(NEWS, str(tmp / "a"))
        m2 = X.build(NEWS, str(tmp / "b"))
        for name in m1["files"]:
            same = (tmp / "a" / name).read_bytes() == (tmp / "b" / name).read_bytes()
            check(f"{name} byte-identical ({m1['files'][name]['rows']} rows)",
                  same and m1["files"][name]["sha256"] == m2["files"][name]["sha256"])
        strip = lambda m: {k: v for k, v in m.items() if k != "created_at"}
        check("manifests equal except created_at, same export_id",
              strip(m1) == strip(m2) and m1["export_id"] == m2["export_id"])
        check("the honest build passes check", X.check(str(tmp / "a"), NEWS) == [],
              str(X.check(str(tmp / "a"), NEWS)[:3]))

        print("\n== 2. a t0 filled from fetched_at is caught ==")
        news = sqlite3.connect(f"file:{NEWS}?mode=ro", uri=True)
        fetched = news.execute("SELECT fetched_at FROM articles WHERE fetched_at LIKE '2024%' "
                               "OR fetched_at >= '2026-09-15' ORDER BY id LIMIT 1").fetchone()[0]
        t_fetch = dt.datetime.fromisoformat(fetched.replace("Z", "+00:00"))

        def disguised(table: pa.Table, _news) -> pa.Table:
            rows = table.to_pylist()
            r = next(r for r in rows if r["t0_precision"] == "date_only" and r["family"] == "rbi_mpc")
            # Everything a careless join would produce: plausible basis, official URL, a precise t0.
            r.update(public_t0_utc=t_fetch, t0_precision="exact_minute", t0_trust="trusted",
                     timing_provenance="published", t0_basis="official_stated_time",
                     t0_evidence_url=r["doc_url"], t0_lower_utc=t_fetch,
                     t0_upper_utc=t_fetch + dt.timedelta(seconds=60), t0_uncertainty_sec=60)
            return pa.Table.from_pylist(rows, schema=table.schema)

        X.build(NEWS, str(tmp / "leak"), _sched_hook=disguised)
        probs = X.check(str(tmp / "leak"), NEWS)
        check("disguised fetched_at t0 FAILS check, and says why",
              any("observation instants" in p for p in probs), str(probs[:3]))
        check("... and the date guard independently flags it (t0 off the scheduled date)",
              any("not the scheduled date" in p for p in probs), str(probs[:3]))

        def admitted(table: pa.Table, _news) -> pa.Table:
            rows = table.to_pylist()
            r = next(r for r in rows if r["t0_precision"] == "date_only")
            t = r["t0_lower_utc"] + dt.timedelta(hours=4, minutes=17, seconds=23)
            r.update(public_t0_utc=t, t0_precision="exact_minute", t0_basis="fetched_at",
                     t0_evidence_url=None)
            return pa.Table.from_pylist(rows, schema=table.schema)

        def window_leak(table: pa.Table, _news) -> pa.Table:
            rows = table.to_pylist()
            r = next(r for r in rows if r["t0_precision"] == "window")
            r["t0_upper_utc"] = t_fetch
            r["t0_uncertainty_sec"] = int((t_fetch - r["t0_lower_utc"]).total_seconds())
            return pa.Table.from_pylist(rows, schema=table.schema)

        X.build(NEWS, str(tmp / "wleak"), _sched_hook=window_leak)
        probs = X.check(str(tmp / "wleak"), NEWS)
        check("a window bound taken from fetched_at FAILS check",
              any("t0_upper_utc equals one of our observation" in p for p in probs), str(probs[:3]))

        X.build(NEWS, str(tmp / "admit"), _sched_hook=admitted)
        probs = X.check(str(tmp / "admit"), NEWS)
        check("a t0 whose basis is our own clock FAILS check",
              any("not an official one" in p for p in probs), str(probs[:3]))
        check("restored: the honest build still passes", X.check(str(tmp / "a"), NEWS) == [])

        print("\n== 3. tampering is detected ==")
        shutil.copytree(tmp / "a", tmp / "t")
        p = tmp / "t" / "outages.parquet"
        b = bytearray(p.read_bytes()); b[len(b) // 2] ^= 0x01; p.write_bytes(bytes(b))
        check("one flipped byte FAILS the manifest check",
              any("sha256 differs" in x for x in X.check(str(tmp / "t"), NEWS)))

        print("\n== 4. content rules ==")
        s = pq.read_table(tmp / "a" / "scheduled_events.parquet").to_pylist()
        check("no date-only event carries a t0",
              all(r["public_t0_utc"] is None for r in s if r["t0_precision"] == "date_only"))
        noted = [r for r in s if r["t0_note"] and r["t0_precision"] == "date_only"]
        check("the 19 RBI times without recorded evidence are date-only with a note",
              len(noted) == 19 and all(r["family"] == "rbi_mpc" and r["public_t0_utc"] is None
                                       for r in noted), str(len(noted)))
        win = [r for r in s if r["t0_precision"] == "window"]
        check("17 RBI meetings (Aug 2023-Aug 2026) carry an official livestream window, no point t0",
              len(win) == 17 and all(r["family"] == "rbi_mpc" and r["public_t0_utc"] is None
                                     and "youtube.com/watch" in r["t0_evidence_url"] for r in win),
              str(len(win)))
        check("every window lies inside 09:15-15:30 IST of its own date (so day 0 is that day)",
              all(r["t0_lower_utc"].astimezone(X.IST).date() == r["scheduled_date_local"]
                  and dt.time(9, 15) <= r["t0_lower_utc"].astimezone(X.IST).time()
                  and r["t0_upper_utc"].astimezone(X.IST).time() <= dt.time(15, 30) for r in win))
        check("schedule_published_at is NULL with a reason on every row (calendar backfilled)",
              all(r["schedule_published_at_utc"] is None and r["schedule_published_null_reason"]
                  for r in s))
        check("decision_available_at is never set without a t0",
              all(r["decision_available_at_utc"] is None for r in s if r["public_t0_utc"] is None))
        idx = pq.read_table(tmp / "a" / "daily_indices.parquet").to_pylist()
        holes = {r["trade_date"] for r in idx if (r["missing_reason"] or "").startswith("official archive hole")}
        check("127 archive-hole dates, matching NOTES L87's independent weekday count", len(holes) == 127,
              str(len(holes)))
        check("no close on any missing row, no missing flag on any priced row",
              all((r["official_close"] is None) == r["is_missing"] for r in idx))
        ts = [(t, f.name, f.type) for t in ("scheduled_events", "outages", "daily_indices")
              for f in pq.read_schema(tmp / "a" / f"{t}.parquet") if pa.types.is_timestamp(f.type)]
        check(f"all {len(ts)} timestamp columns are timestamp[ms, UTC]",
              all(ty.unit == "ms" and ty.tz == "UTC" for _, _, ty in ts))
        o = pq.read_table(tmp / "a" / "outages.parquet").to_pylist()
        n_db = news.execute("SELECT COUNT(*) FROM ingestion_outages").fetchone()[0]
        check(f"outages: every recorded outage exported ({n_db})", len(o) == n_db)
    finally:
        shutil.rmtree(tmp, ignore_errors=True)
    print(f"\n{len(PASS)} passed, {len(FAIL)} failed")
    return 1 if FAIL else 0


if __name__ == "__main__":
    sys.exit(_summary.run(main, PASS, FAIL))
