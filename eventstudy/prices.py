"""Daily index levels from NSE Indices Ltd's per-trading-day all-index snapshot.

    https://www.niftyindices.com/Daily_Snapshot/ind_close_all_DDMMYYYY.csv

One official file per trading day carries every index plus India VIX, back to at least 2015-01-02,
which is why no second source and no separate VIX feed are needed.

Three things this module refuses to assume.

**HTTP 200 does not mean a trading day.** The endpoint answers 200 with a 78,910-byte HTML error
page for every non-trading date, byte-identical each time. A date counts as a trading day only when
the body parses as the expected CSV *and* the Index Date inside it equals the date requested.

**Weekends are not all holidays.** NSE runs special Saturday sessions; 2015-02-28 and 2020-02-01
(Union Budget days) both return real data. Skipping weekends would have silently dropped them, so
every calendar date is probed.

**Index names changed.** The November 2015 rename means 2015 files say "CNX Nifty" and later ones
say "Nifty 50". Matching only modern names yields an empty 2015 with no error, so the old names live
in instrument_aliases.
"""
from __future__ import annotations

import csv
import datetime as dt
import functools
import hashlib
import io
import sqlite3
import ssl
import time
import urllib.error
import urllib.request
from pathlib import Path

ROOT = Path(__file__).resolve().parent
RAW_DIR = ROOT / "raw" / "niftyindices"
URL = "https://www.niftyindices.com/Daily_Snapshot/ind_close_all_{ddmmyyyy}.csv"
UA = ("Mozilla/5.0 (Macintosh; Intel Mac OS X 10_15_7) AppleWebKit/537.36 "
      "(KHTML, like Gecko) Chrome/124.0 Safari/537.36")

# The non-trading-day error page, as observed. Recorded for recognition only; the parse test is
# what decides, so a change to this page cannot cause a non-trading day to be read as a trading one.
ERROR_PAGE_SHA256 = "66cb37969a6c38c0244235a1"      # first 24 chars
EXPECTED_HEADER_START = "Index Name"
POLITE_DELAY_SEC = 0.35


@functools.lru_cache(maxsize=1)
def _ssl_context() -> ssl.SSLContext:
    """The Mac's Python has no system CA store wired into urllib, so a bare urlopen raises
    CERTIFICATE_VERIFY_FAILED. This is the second time that has bitten this project -- the ntfy
    push path hit the identical error -- so it is fixed the same way, with certifi, which the
    fetch stack already depends on.

    Cached: building a context re-parses certifi's ~200 KB bundle, and doing that once per request
    was most of a measured 1.2s per fetch across 4,298 dates."""
    try:
        import certifi
        return ssl.create_default_context(cafile=certifi.where())
    except ImportError:
        return ssl.create_default_context()


def _fetch(ddmmyyyy: str, timeout: int = 40) -> tuple[int, bytes]:
    req = urllib.request.Request(URL.format(ddmmyyyy=ddmmyyyy), headers={"User-Agent": UA})
    try:
        with urllib.request.urlopen(req, timeout=timeout, context=_ssl_context()) as r:
            return r.status, r.read()
    except urllib.error.HTTPError as exc:
        return exc.code, exc.read() or b""


def parse_snapshot(body: bytes, requested: dt.date) -> tuple[bool, str | None, list[dict]]:
    """(is_trading_day, inner_date_as_printed, rows).

    Returns is_trading_day False for anything that is not the expected CSV for exactly this date.
    """
    try:
        text = body.decode("utf-8-sig", errors="strict")
    except UnicodeDecodeError:
        return False, None, []
    if not text.lstrip().startswith(EXPECTED_HEADER_START):
        return False, None, []

    rows = list(csv.DictReader(io.StringIO(text)))
    if not rows:
        return False, None, []

    want = requested.strftime("%d-%m-%Y")
    inner = (rows[0].get("Index Date") or "").strip()
    if inner != want:
        # A file that exists but is dated differently is a real anomaly, not a holiday: say nothing
        # rather than attribute someone else's prices to this date.
        return False, None, []
    for r in rows:
        if (r.get("Index Date") or "").strip() != want:
            return False, None, []
    return True, inner, rows


def _num(v: str | None) -> float | None:
    if v is None:
        return None
    v = v.strip().replace(",", "")
    if v in ("", "-", "NA", "N.A.", "nan"):
        return None
    try:
        return float(v)
    except ValueError:
        return None


def download_range(conn: sqlite3.Connection, start: dt.date, end: dt.date, *,
                   progress_every: int = 100) -> dict:
    """Fetch every calendar date in [start, end] not already recorded. Resumable."""
    RAW_DIR.mkdir(parents=True, exist_ok=True)
    have = {r[0] for r in conn.execute("SELECT requested_date FROM raw_snapshots")}
    todo = []
    d = start
    while d <= end:
        if d.isoformat() not in have:
            todo.append(d)
        d += dt.timedelta(days=1)

    stats = {"requested": 0, "trading": 0, "non_trading": 0, "errors": 0, "skipped": len(have)}
    # A loader that fails on everything must STOP, not log 4,300 errors over forty minutes. The
    # first run of this did exactly that: every fetch raised CERTIFICATE_VERIFY_FAILED, the broad
    # except counted it and slept, and the process sat there for three minutes looking busy while
    # writing nothing. A broad except that turns total failure into a slow no-op is worse than a
    # crash, because a crash is visible.
    CIRCUIT_AFTER = 20
    now = lambda: dt.datetime.now(dt.timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")
    for i, day in enumerate(todo, 1):
        ddmmyyyy = day.strftime("%d%m%Y")
        try:
            status, body = _fetch(ddmmyyyy)
        except Exception as exc:
            stats["errors"] += 1
            if stats["errors"] >= CIRCUIT_AFTER and stats["trading"] == 0:
                raise RuntimeError(
                    f"aborting: {stats['errors']} consecutive fetch failures and nothing parsed. "
                    f"Last error: {type(exc).__name__}: {exc}") from exc
            time.sleep(POLITE_DELAY_SEC * 3)
            continue
        sha = hashlib.sha256(body).hexdigest()
        is_td, inner, rows = parse_snapshot(body, day)
        stored = None
        if is_td:
            stored = str((RAW_DIR / f"ind_close_all_{ddmmyyyy}.csv").relative_to(ROOT))
            (ROOT / stored).write_bytes(body)
            stats["trading"] += 1
        else:
            stats["non_trading"] += 1
        conn.execute(
            """INSERT INTO raw_snapshots (requested_date, url, http_status, bytes, sha256,
                   is_trading_day, inner_date, index_rows, stored_path, fetched_at)
               VALUES (?,?,?,?,?,?,?,?,?,?)""",
            (day.isoformat(), URL.format(ddmmyyyy=ddmmyyyy), status, len(body), sha,
             1 if is_td else 0, inner, len(rows) if is_td else None, stored, now()))
        stats["requested"] += 1
        if i % progress_every == 0:
            conn.commit()
            print(f"    {i}/{len(todo)}  {day}  trading={stats['trading']} "
                  f"non_trading={stats['non_trading']} errors={stats['errors']}", flush=True)
        time.sleep(POLITE_DELAY_SEC)
    conn.commit()
    return stats


def rebuild_prices(conn: sqlite3.Connection) -> dict:
    """Parse the stored raw files into `prices`. Derived, so it deletes first and recomputes.

    Deleting first is deliberate: three reprocess paths in the news pipeline used INSERT OR REPLACE
    and could therefore never REMOVE a row that should no longer exist, which took three separate
    fixes to find. A derived table is rebuilt, not merged.
    """
    alias = {r["alias"]: r["instrument_id"]
             for r in conn.execute("SELECT alias, instrument_id FROM instrument_aliases")}
    for r in conn.execute("SELECT canonical, id FROM instruments"):
        alias[r["canonical"]] = r["id"]

    conn.execute("DELETE FROM prices")
    inserted = 0
    unmatched: dict[str, int] = {}
    files = 0
    for row in conn.execute("""SELECT id, requested_date, stored_path FROM raw_snapshots
                               WHERE is_trading_day = 1 ORDER BY requested_date"""):
        path = ROOT / row["stored_path"]
        if not path.exists():
            continue
        files += 1
        text = path.read_bytes().decode("utf-8-sig", errors="replace")
        for rec in csv.DictReader(io.StringIO(text)):
            name = (rec.get("Index Name") or "").strip()
            iid = alias.get(name)
            if iid is None:
                unmatched[name] = unmatched.get(name, 0) + 1
                continue
            close = _num(rec.get("Closing Index Value"))
            if close is None or close <= 0:
                continue
            conn.execute(
                """INSERT OR IGNORE INTO prices (instrument_id, trade_date, open, high, low,
                       close, volume, turnover_cr, source_name, raw_snapshot_id)
                   VALUES (?,?,?,?,?,?,?,?,?,?)""",
                (iid, row["requested_date"], _num(rec.get("Open Index Value")),
                 _num(rec.get("High Index Value")), _num(rec.get("Low Index Value")),
                 close, _num(rec.get("Volume")), _num(rec.get("Turnover (Rs. Cr.)")),
                 name, row["id"]))
            inserted += 1
    conn.commit()
    return {"files": files, "rows": inserted,
            "unmatched_index_names": len(unmatched),
            "unmatched_top": sorted(unmatched.items(), key=lambda kv: -kv[1])[:10]}
