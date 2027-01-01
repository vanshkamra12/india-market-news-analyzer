"""Data export v1 for the F&O project. Mac only, from snapshots, read-only on every input.

    python -m eventstudy.fo_export build  --news-db <snapshot.db> --out <dir>
    python -m eventstudy.fo_export check  <export_dir> --news-db <snapshot.db>

The contract is eventstudy/EXPORT_CONTRACT.md. Three Parquet files and a manifest:

  scheduled_events.parquet  official macro calendar (eventstudy.db macro_events + forward_events,
                            plus verified release-time evidence)
  outages.parquet           recorded ingestion outages (news snapshot ingestion_outages)
  daily_indices.parquet     official NSE index closes (eventstudy.db prices), missing dates explicit
  manifest.json

Two rules this module exists to keep:

  * **A t0 is a time an official source states.** A date-only event has public_t0_utc NULL and an
    uncertainty interval spanning its local day. No t0 is ever taken from when WE observed something
    (an article's fetched_at, a poll, a price-file download, a calendar row's verified_at); `check`
    fails if any exported t0 equals one of those instants.
  * **Byte-identical from the same inputs.** Rows are sorted, Parquet is written with fixed options,
    nothing time-dependent is written into a data file, and export_id is derived from the file hashes.
    created_at in the manifest is the only wall-clock field.

The F&O conventions (expiry, strike, lot size) are deliberately absent: they belong to the consumer.
"""
from __future__ import annotations

import argparse
import datetime as dt
import hashlib
import json
import re
import sqlite3
import sys
from pathlib import Path
from urllib.parse import parse_qs, urlparse
from zoneinfo import ZoneInfo

import pyarrow as pa
import pyarrow.parquet as pq

from . import db as esdb

SCHEMA_VERSION = "1.0.0"
UTC = dt.timezone.utc
IST = ZoneInfo("Asia/Kolkata")
TS = pa.timestamp("ms", tz="UTC")
PARQUET_OPTS = dict(compression="zstd", compression_level=3, use_dictionary=False,
                    write_statistics=True, version="2.6", data_page_version="1.0",
                    row_group_size=1_000_000)

ISSUER = {"rbi_mpc": "Reserve Bank of India", "fomc": "Federal Reserve (FOMC)",
          "us_cpi": "US Bureau of Labor Statistics", "india_cpi": "MoSPI / PIB",
          "india_gdp": "MoSPI / PIB"}
# youtube.com/watch is admitted only through release_time_evidence, whose loader asserts the video is
# a live stream on the "Reserve Bank of India" channel with the meeting's date in its title.
OFFICIAL_HOSTS = ("rbi.org.in", "website.rbi.org.in", "federalreserve.gov", "bls.gov", "pib.gov.in",
                  "mospi.gov.in", "www.youtube.com/watch", "x.com/RBI", "twitter.com/RBI")
# Bases a non-null t0 may have. There is deliberately no value meaning "when we saw it".
T0_BASES = ("official_stated_time", "official_schedule", "official_release_evidence")
# Series whose recorded source page itself states the clock time (FOMC "For release at 2:00 p.m.",
# BLS schedule "8:30 AM", PIB "embargoed ... till 5.30 pm today"). The 19 RBI rows with a time are
# NOT here: their 11:45/14:30 came from pre-announcement notices whose URLs were never recorded, and
# no clock time appears on any RBI resolution page (NOTES L84, L86). Exporting those as a stated t0
# would claim evidence we do not hold.
TIME_ON_SOURCE_PAGE = ("fomc", "us_cpi", "india_cpi", "india_gdp")
RBI_UNRECORDED_NOTE = ("a pre-announcement notice gave {t} IST as the scheduled time; that notice's URL "
                       "was not recorded and the resolution page states no time, so no t0 is exported")
SCHEDULE_NULL_REASON = ("calendar backfilled in 2026 from official result pages; the date this "
                        "schedule first became public is not evidenced in our records")
# A run of more weekdays than this missing from the official archive is a hole, not a holiday
# (eventstudy.returns.MAX_HOLIDAY_WEEKDAYS; NSE has never closed for more than three in a row).
MAX_HOLIDAY_WEEKDAYS = 3


# ----------------------------------------------------------------------------------- helpers

def _utc(s: str | None) -> dt.datetime | None:
    if not s:
        return None
    return dt.datetime.fromisoformat(s.replace("Z", "+00:00")).astimezone(UTC)


def _ist_display(t: dt.datetime | None) -> str | None:
    return None if t is None else t.astimezone(IST).strftime("%Y-%m-%d %H:%M IST")


def _local_to_utc(date_local: str, time_local: str, tz: str) -> dt.datetime:
    naive = dt.datetime.fromisoformat(f"{date_local}T{time_local}")
    return naive.replace(tzinfo=ZoneInfo(tz)).astimezone(UTC)


def _day_bounds(date_local: str, tz: str) -> tuple[dt.datetime, dt.datetime]:
    start = dt.datetime.fromisoformat(f"{date_local}T00:00").replace(tzinfo=ZoneInfo(tz))
    return start.astimezone(UTC), (start + dt.timedelta(days=1)).astimezone(UTC)


def _doc_id(url: str) -> str | None:
    q = parse_qs(urlparse(url).query)
    for key in ("prid", "PRID", "NoteId"):
        if key in q:
            return f"{key.lower()}={q[key][0]}"
    return None


def _slug(name: str) -> str:
    return re.sub(r"[^A-Z0-9]+", "_", name.upper().replace("&", " AND ")).strip("_")


def _sha256(path: Path) -> str:
    h = hashlib.sha256()
    with open(path, "rb") as fh:
        for chunk in iter(lambda: fh.read(1 << 20), b""):
            h.update(chunk)
    return h.hexdigest()


def _write(table: pa.Table, path: Path) -> None:
    pq.write_table(table, path, **PARQUET_OPTS)


# ------------------------------------------------------------------------ scheduled_events

SCHED_SCHEMA = pa.schema([
    ("event_id", pa.string()), ("family", pa.string()), ("label", pa.string()),
    ("status", pa.string()), ("official_source", pa.string()),
    ("doc_url", pa.string()), ("doc_id", pa.string()), ("source_quote", pa.string()),
    ("scheduled_date_local", pa.date32()), ("tz_label", pa.string()),
    ("public_t0_utc", TS), ("public_t0_ist_display", pa.string()),
    ("t0_precision", pa.string()), ("t0_trust", pa.string()), ("timing_provenance", pa.string()),
    ("t0_basis", pa.string()), ("t0_evidence_url", pa.string()), ("t0_note", pa.string()),
    ("t0_lower_utc", TS), ("t0_upper_utc", TS), ("t0_uncertainty_sec", pa.int64()),
    ("decision", pa.string()), ("bps", pa.int32()), ("rate_after_pct", pa.float64()),
    ("decision_available_at_utc", TS),
    ("off_cycle", pa.bool_()), ("rescheduled", pa.bool_()), ("tentative", pa.bool_()),
    ("revision_note", pa.string()),
    ("schedule_published_at_utc", TS), ("schedule_published_provenance", pa.string()),
    ("schedule_published_null_reason", pa.string()),
    ("outcome_cross_checked", pa.bool_()), ("quote_verbatim", pa.bool_()),
])


def _evidence(es: sqlite3.Connection) -> dict:
    """Verified official release-time evidence (migration 014), keyed (series, date)."""
    have = es.execute("SELECT 1 FROM sqlite_master WHERE name='release_time_evidence'").fetchone()
    if not have:
        return {}
    return {(r["series"], r["decision_date_local"]): r for r in es.execute(
        "SELECT * FROM release_time_evidence WHERE precision IN ('exact_minute','window') "
        "AND verified=1 ORDER BY precision='window'")}


def scheduled_events(es: sqlite3.Connection, watermark: dt.datetime) -> pa.Table:
    """One row per event_id, with the status taken from the export's own watermark.

    `watermark` is the last poll in the news snapshot (outages() computes it). A macro_events row is
    `released` only if its announced_at_utc is at or before it; after it the row is `scheduled`, or
    `tentative` when forward_events holds the date as tentative. The wall clock is never read, so
    the same inputs always give the same export.

    Since 2027-01-01 macro_events also holds future dates that forward_events lists too (NOTES L120,
    L121). A forward_events row whose series and date are already in macro_events is skipped, and its
    tentative flag moves onto the macro_events row that stays. Before this, 11 events were exported
    twice and 25 future rows said `released`.
    """
    if watermark is None:
        raise ValueError("scheduled_events needs the export watermark (the news snapshot has no polls)")
    ev = _evidence(es)
    fwd = {(f["series"], f["announce_date_local"]): f for f in es.execute(
        "SELECT * FROM forward_events ORDER BY series, announce_date_local")}
    rows, in_macro = [], set()
    for m in es.execute("SELECT * FROM macro_events ORDER BY series, announce_date_local, id"):
        key = (m["series"], m["announce_date_local"])
        in_macro.add(key)
        released = _utc(m["announced_at_utc"]) <= watermark
        tentative = not released and key in fwd and bool(fwd[key]["tentative"])
        status = "released" if released else "tentative" if tentative else "scheduled"
        r = _base_event(m["series"], m["announce_date_local"], m["tz_label"], m["label"],
                        status, m["source_url"], m["source_quote"])
        r["tentative"] = tentative
        if m["time_precision"] == "exact" and m["series"] in TIME_ON_SOURCE_PAGE:
            t0 = _local_to_utc(m["announce_date_local"], m["announce_time_local"], m["tz_label"])
            if t0 != _utc(m["announced_at_utc"]):
                raise ValueError(f"macro_events {m['id']}: local time and stored UTC disagree")
            # Not yet released: the time is the schedule's, as for a forward_events row.
            _set_t0(r, t0, "official_stated_time" if released else "official_schedule", m["source_url"])
        elif (m["series"], m["announce_date_local"]) in ev:
            e = ev[(m["series"], m["announce_date_local"])]
            if e["precision"] == "exact_minute":
                t0 = _local_to_utc(m["announce_date_local"], e["release_time_local"], m["tz_label"])
                _set_t0(r, t0, "official_release_evidence", e["evidence_url"])
            else:
                _set_window(r, _utc(e["window_start_utc"]), _utc(e["window_end_utc"]),
                            e["evidence_url"], e["notes"])
        else:
            _set_date_only(r, m["announce_date_local"], m["tz_label"])
            if m["time_precision"] == "exact":
                r["t0_note"] = RBI_UNRECORDED_NOTE.format(t=m["announce_time_local"])
        r.update(decision=m["decision"], bps=m["bps"], rate_after_pct=m["rate_after"],
                 off_cycle=bool(m["off_cycle"]), rescheduled=bool(m["rescheduled"]),
                 outcome_cross_checked=bool(m["outcome_cross_checked"]),
                 quote_verbatim=bool(m["quote_verbatim"]),
                 decision_available_at_utc=r["public_t0_utc"] if m["decision"] else None)
        rows.append(r)
    for key, f in fwd.items():
        if key in in_macro:
            continue
        r = _base_event(f["series"], f["announce_date_local"], f["tz_label"],
                        "scheduled meeting", "tentative" if f["tentative"] else "scheduled",
                        f["source_url"], f["source_quote"])
        r["tentative"] = bool(f["tentative"])
        if f["announce_time_local"]:
            _set_t0(r, _local_to_utc(f["announce_date_local"], f["announce_time_local"],
                                     f["tz_label"]), "official_schedule", f["source_url"])
        else:
            _set_date_only(r, f["announce_date_local"], f["tz_label"])
        rows.append(r)
    rows.sort(key=lambda r: r["event_id"])
    ids = [r["event_id"] for r in rows]
    if len(ids) != len(set(ids)):
        dup = sorted({i for i in ids if ids.count(i) > 1})
        raise ValueError(f"scheduled_events: event_id not unique: {', '.join(dup[:10])}")
    return pa.Table.from_pylist(rows, schema=SCHED_SCHEMA)


def _base_event(series, date_local, tz, label, status, url, quote) -> dict:
    return {k: None for k in SCHED_SCHEMA.names} | {
        "event_id": f"{series}:{date_local}", "family": series, "label": label, "status": status,
        "official_source": ISSUER[series], "doc_url": url, "doc_id": _doc_id(url),
        "source_quote": quote, "scheduled_date_local": dt.date.fromisoformat(date_local),
        "tz_label": tz, "off_cycle": False, "rescheduled": False, "tentative": False,
        "schedule_published_at_utc": None, "schedule_published_provenance": None,
        "schedule_published_null_reason": SCHEDULE_NULL_REASON,
    }


def _set_t0(r: dict, t0: dt.datetime, basis: str, url: str) -> None:
    r.update(public_t0_utc=t0, public_t0_ist_display=_ist_display(t0), t0_precision="exact_minute",
             t0_trust="trusted", timing_provenance="published", t0_basis=basis, t0_evidence_url=url,
             t0_lower_utc=t0, t0_upper_utc=t0 + dt.timedelta(seconds=60), t0_uncertainty_sec=60)


def _set_window(r: dict, lo: dt.datetime, hi: dt.datetime, url: str, note: str) -> None:
    """Officially evidenced bounds without a point time (e.g. RBI's livestream of the Governor's
    statement, in which the decision is announced). No public_t0 is exported for a window."""
    r.update(public_t0_utc=None, public_t0_ist_display=None, t0_precision="window",
             t0_trust="trusted", timing_provenance="published", t0_basis="official_release_evidence",
             t0_evidence_url=url, t0_note=note, t0_lower_utc=lo, t0_upper_utc=hi,
             t0_uncertainty_sec=int((hi - lo).total_seconds()))


def _set_date_only(r: dict, date_local: str, tz: str) -> None:
    lo, hi = _day_bounds(date_local, tz)
    r.update(public_t0_utc=None, public_t0_ist_display=None, t0_precision="date_only",
             t0_trust="inferred", timing_provenance="inferred", t0_basis=None, t0_evidence_url=None,
             t0_lower_utc=lo, t0_upper_utc=hi, t0_uncertainty_sec=int((hi - lo).total_seconds()))


# ---------------------------------------------------------------------------------- outages

OUT_SCHEMA = pa.schema([
    ("outage_id", pa.string()), ("scope", pa.string()), ("source_id", pa.string()),
    ("start_utc", TS), ("end_utc", TS), ("duration_sec", pa.float64()),
    ("detection_status", pa.string()), ("detected_from", pa.string()), ("cause", pa.string()),
    ("export_watermark_utc", TS),
])


def outages(news: sqlite3.Connection) -> tuple[pa.Table, dt.datetime]:
    watermark = _utc(news.execute("SELECT MAX(started_at) FROM fetch_log").fetchone()[0])
    rows = []
    for o in news.execute("SELECT * FROM ingestion_outages ORDER BY started_at, scope"):
        rows.append({
            "outage_id": hashlib.sha256(f"{o['scope']}|{o['started_at']}".encode()).hexdigest()[:16],
            "scope": "global" if o["scope"] == "global" else "source",
            "source_id": None if o["scope"] == "global" else o["scope"],
            "start_utc": _utc(o["started_at"]), "end_utc": _utc(o["ended_at"]),
            "duration_sec": o["duration_sec"],
            "detection_status": "closed" if o["ended_at"] else "open_at_watermark",
            "detected_from": o["detected_from"], "cause": o["cause"],
            "export_watermark_utc": watermark})
    return pa.Table.from_pylist(rows, schema=OUT_SCHEMA), watermark


# ---------------------------------------------------------------------------- daily_indices

IDX_SCHEMA = pa.schema([
    ("index_id", pa.string()), ("index_name", pa.string()), ("kind", pa.string()),
    ("trade_date", pa.date32()), ("official_close", pa.float64()),
    ("source", pa.string()), ("source_name_printed", pa.string()), ("source_file_sha256", pa.string()),
    ("is_missing", pa.bool_()), ("missing_reason", pa.string()),
])
SOURCE = "NSE Indices Ltd daily snapshot (niftyindices.com ind_close_all_DDMMYYYY.csv)"


def _archive_holes(es: sqlite3.Connection) -> set[str]:
    """Weekdays absent from the official archive in runs longer than a holiday can be (L87)."""
    have = {r[0] for r in es.execute("SELECT requested_date FROM raw_snapshots WHERE is_trading_day=1")}
    first, last = min(have), max(have)
    d, run, holes = dt.date.fromisoformat(first), [], set()
    end = dt.date.fromisoformat(last)
    while d <= end:
        iso = d.isoformat()
        if d.weekday() < 5 and iso not in have:
            run.append(iso)
        elif d.weekday() < 5:
            if len(run) > MAX_HOLIDAY_WEEKDAYS:
                holes.update(run)
            run = []
        d += dt.timedelta(days=1)
    return holes


def daily_indices(es: sqlite3.Connection) -> tuple[pa.Table, str]:
    days = [r[0] for r in es.execute(
        "SELECT requested_date FROM raw_snapshots WHERE is_trading_day=1 ORDER BY 1")]
    sha = {r[0]: r[1] for r in es.execute(
        "SELECT requested_date, sha256 FROM raw_snapshots WHERE is_trading_day=1")}
    holes = sorted(_archive_holes(es))
    rows = []
    for inst in es.execute("SELECT id, canonical, kind FROM instruments ORDER BY canonical"):
        have = {r["trade_date"]: r for r in es.execute(
            "SELECT trade_date, close, source_name FROM prices WHERE instrument_id=?", (inst["id"],))}
        if not have:
            continue
        lo, hi = min(have), max(have)
        iid = _slug(inst["canonical"])
        for d in days:
            if not lo <= d <= hi:
                continue
            p = have.get(d)
            rows.append({"index_id": iid, "index_name": inst["canonical"], "kind": inst["kind"],
                         "trade_date": dt.date.fromisoformat(d),
                         "official_close": p["close"] if p else None, "source": SOURCE,
                         "source_name_printed": p["source_name"] if p else None,
                         "source_file_sha256": sha[d], "is_missing": p is None,
                         "missing_reason": None if p else "index absent from that day's official file"})
        for d in holes:
            if lo <= d <= hi:
                rows.append({"index_id": iid, "index_name": inst["canonical"], "kind": inst["kind"],
                             "trade_date": dt.date.fromisoformat(d), "official_close": None,
                             "source": SOURCE, "source_name_printed": None, "source_file_sha256": None,
                             "is_missing": True,
                             "missing_reason": "official archive hole (weekday run > 3 with no file)"})
    rows.sort(key=lambda r: (r["index_id"], r["trade_date"]))
    return pa.Table.from_pylist(rows, schema=IDX_SCHEMA), days[-1]


# ------------------------------------------------------------------------------------ build

def build(news_db: str, out: str, es_path: str | None = None, *,
          _sched_hook=None) -> dict:
    """Write the export. `_sched_hook` exists for the guard test only: it may alter the
    scheduled_events table before it is written, so the test can inject a fetched_at t0."""
    es = esdb.connect(es_path, readonly=True)
    news = sqlite3.connect(f"file:{news_db}?mode=ro", uri=True)
    news.row_factory = sqlite3.Row
    outdir = Path(out)
    outdir.mkdir(parents=True, exist_ok=True)

    outs, watermark = outages(news)
    sched = scheduled_events(es, watermark)
    if _sched_hook:
        sched = _sched_hook(sched, news)
    idx, prices_to = daily_indices(es)
    files = {"scheduled_events.parquet": sched, "outages.parquet": outs,
             "daily_indices.parquet": idx}
    meta = {}
    for name, table in files.items():
        _write(table, outdir / name)
        meta[name] = {"rows": table.num_rows, "sha256": _sha256(outdir / name)}
    export_id = hashlib.sha256((SCHEMA_VERSION + json.dumps(meta, sort_keys=True)).encode()
                               ).hexdigest()[:20]
    calendar_verified = es.execute(
        "SELECT MAX(verified_at) FROM macro_events").fetchone()[0]
    manifest = {
        "schema_version": SCHEMA_VERSION, "export_id": export_id,
        "created_at": dt.datetime.now(UTC).isoformat(timespec="seconds").replace("+00:00", "Z"),
        "as_of": {"outages_watermark_utc": watermark.isoformat().replace("+00:00", "Z"),
                  "prices_last_trade_date": prices_to,
                  "calendar_last_verified_utc": calendar_verified},
        "files": meta,
        "contract": "eventstudy/EXPORT_CONTRACT.md",
        "reproducible_fields_note": "every field except created_at is a function of the inputs",
    }
    (outdir / "manifest.json").write_text(json.dumps(manifest, indent=1, sort_keys=True) + "\n")
    return manifest


# ------------------------------------------------------------------------------------ check

T0_COLUMNS = ("public_t0_utc", "decision_available_at_utc", "schedule_published_at_utc")


def _ms(t: dt.datetime) -> int:
    return int(round(t.timestamp() * 1000))


def _observation_instants(news: sqlite3.Connection, es: sqlite3.Connection) -> set[int]:
    """Every instant at which WE observed something, in epoch MILLISECONDS. A t0 equal to one of
    them was taken from our observation clock, not from a source.

    Milliseconds, not seconds: fetch_log alone holds ~580k polls, enough to cover a large share of
    all seconds, and a seconds comparison flagged the FOMC 2026-10-28 18:00:00Z schedule time against
    an unrelated poll at 18:00:00.941. A t0 copied from fetched_at matches to the millisecond; a
    minute-stated official time sits on .000. Second-precision sources (raw_snapshots, verified_at)
    land on .000 too, and are few enough that a coincidence there is negligible."""
    out: set[int] = set()
    for sql, conn in (("SELECT fetched_at FROM articles", news),
                      ("SELECT started_at FROM fetch_log", news),
                      ("SELECT finished_at FROM fetch_log", news),
                      ("SELECT fetched_at FROM raw_snapshots", es),
                      ("SELECT verified_at FROM macro_events", es),
                      ("SELECT added_at FROM forward_events", es)):
        for (v,) in conn.execute(sql):
            t = _utc(v)
            if t:
                out.add(_ms(t))
    return out


def check(export_dir: str, news_db: str, es_path: str | None = None) -> list[str]:
    """Problems found; empty means the export passes."""
    d = Path(export_dir)
    problems: list[str] = []
    manifest = json.loads((d / "manifest.json").read_text())
    for name, m in manifest["files"].items():
        if _sha256(d / name) != m["sha256"]:
            problems.append(f"{name}: sha256 differs from manifest")
        if pq.read_metadata(d / name).num_rows != m["rows"]:
            problems.append(f"{name}: row count differs from manifest")
    s = pq.read_table(d / "scheduled_events.parquet").to_pylist()
    news = sqlite3.connect(f"file:{news_db}?mode=ro", uri=True)
    es = esdb.connect(es_path, readonly=True)
    observed = _observation_instants(news, es)
    for r in s:
        if r["public_t0_utc"] is not None:
            if r["t0_basis"] not in T0_BASES:
                problems.append(f"{r['event_id']}: t0 basis {r['t0_basis']!r} is not an official one")
            host = urlparse(r["t0_evidence_url"] or "").netloc + urlparse(r["t0_evidence_url"] or "").path
            if not any(h in host for h in OFFICIAL_HOSTS):
                problems.append(f"{r['event_id']}: t0 evidence URL is not an official source")
            if r["t0_precision"] == "date_only":
                problems.append(f"{r['event_id']}: date-only event carries a t0")
            # A second, independent guard: an official t0 falls on the event's own local date.
            # A t0 joined from the wrong row or from an observation clock almost never does.
            local = r["public_t0_utc"].astimezone(ZoneInfo(r["tz_label"])).date()
            if local != r["scheduled_date_local"]:
                problems.append(f"{r['event_id']}: t0 falls on {local}, not the scheduled date "
                                f"{r['scheduled_date_local']}")
        if r["t0_precision"] == "window":
            for col in ("t0_lower_utc", "t0_upper_utc"):
                v = r[col]
                if _ms(v) in observed:
                    problems.append(f"{r['event_id']}: {col} equals one of our observation instants")
                if v.astimezone(ZoneInfo(r["tz_label"])).date() != r["scheduled_date_local"]:
                    problems.append(f"{r['event_id']}: {col} falls off the scheduled date")
            if r["t0_basis"] not in T0_BASES or not any(
                    h in (urlparse(r["t0_evidence_url"] or "").netloc + urlparse(r["t0_evidence_url"] or "").path)
                    for h in OFFICIAL_HOSTS):
                problems.append(f"{r['event_id']}: window without official evidence")
        for col in T0_COLUMNS:
            v = r[col]
            if v is not None and _ms(v) in observed:
                problems.append(f"{r['event_id']}: {col} {v.isoformat()} equals one of our observation "
                                f"instants (fetched_at / poll / download / verified_at)")
        if r["schedule_published_at_utc"] is None and not r["schedule_published_null_reason"]:
            problems.append(f"{r['event_id']}: schedule_published_at NULL without a reason")
        lo, hi = r["t0_lower_utc"], r["t0_upper_utc"]
        if lo is None or hi is None or hi <= lo or int((hi - lo).total_seconds()) != r["t0_uncertainty_sec"]:
            problems.append(f"{r['event_id']}: t0 interval inconsistent")
    for t in ("daily_indices", "outages", "scheduled_events"):
        tab = pq.read_table(d / f"{t}.parquet")
        for f in tab.schema:
            if pa.types.is_timestamp(f.type) and (f.type.unit != "ms" or f.type.tz != "UTC"):
                problems.append(f"{t}.{f.name}: timestamp type {f.type}, contract is timestamp[ms, UTC]")
    idx = pq.read_table(d / "daily_indices.parquet").to_pylist()
    for r in idx:
        if r["is_missing"] != (r["official_close"] is None):
            problems.append(f"daily_indices {r['index_id']} {r['trade_date']}: missing flag and close disagree")
            break
    return problems


def main() -> int:
    ap = argparse.ArgumentParser()
    sub = ap.add_subparsers(dest="cmd", required=True)
    b = sub.add_parser("build"); b.add_argument("--news-db", required=True); b.add_argument("--out", required=True)
    c = sub.add_parser("check"); c.add_argument("export_dir"); c.add_argument("--news-db", required=True)
    a = ap.parse_args()
    if a.cmd == "build":
        m = build(a.news_db, a.out)
        print(json.dumps(m, indent=1, sort_keys=True))
        problems = check(a.out, a.news_db)
    else:
        problems = check(a.export_dir, a.news_db)
    for p in problems[:50]:
        print("  FAIL", p)
    print(f"check: {'PASS' if not problems else f'{len(problems)} problem(s)'}")
    return 1 if problems else 0


if __name__ == "__main__":
    sys.exit(main())
