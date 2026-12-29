#!/usr/bin/env python3
"""Push alarms to a phone over ntfy.sh, with recovery notices and no repeat spam.

Thresholds are measured, not guessed. A guessed threshold of 5 barren polls is what produced
the false positive that flagged three healthy CNBC feeds as degraded while they were storing
258/98/328 articles, so every number below cites what it came from:

  LIVENESS 900s   -- clean poll-to-poll gap over 35 days: p50 6s, p99 38s, p99.9 467s. 900s is
                     ~2x the p99.9 and matches the ingestion_outages threshold already in use,
                     so the alarm and the recorded outage agree by construction.
  BARREN 150min   -- longest corpus-wide stretch with zero new articles while the daemon was
                     demonstrably live (>=0.5 polls/min) was 69.9 min, p99 ~57 min, over 35 days
                     including five weekends. 150 min is 2.1x the observed maximum.
  DISK 85%        -- 145 GB volume, measured growth ~30 MB/day plus backups.
  BACKUP 150min   -- hourly cadence; two consecutive misses.
  SILENCE         -- per source, see SILENCE_GAP_H below: 1.5x the longest gap between consecutive new
                     original articles that the feed itself produced, counted in BUSINESS hours.

BARREN is advisory. It notifies and it clears, but it never writes a degraded flag -- that
decision stands from the false positive. A multi-day market holiday is the one plausible
legitimate trigger, and the right response to an alarm is to look, not to act on it.

An alarm raised here cannot report this host being down. Two things cover that:

  - scripts/mac_watch.py, a second observer on the Mac -- which sleeps, so it has holes.
  - healthchecks.io, an EXTERNAL dead-man. This script pings a healthchecks check on every run
    where liveness is green. If the pings stop, healthchecks.io notifies ntfy by itself, from its
    own infrastructure, so it works when the VM is dead AND the Mac is asleep.

The ping is deliberately conditional on liveness being green rather than unconditional. An
unconditional ping would only ever report "the host is up", which the Mac already covers; gating it
means a stopped daemon, a wedged database or a crash of this very script all stop the pings too.
"""
from __future__ import annotations

import datetime as dt
import json
import math
import os
import shutil
import ssl
import sqlite3
import sys
import urllib.error
import urllib.request
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
DB = ROOT / "data" / "newsfeed.db"
STATE = ROOT / "run" / "alert_state.json"
BACKUPS = ROOT / "backups"
# Process memory, sampled every run (L106). systemd's MemoryPeak counts page cache and sat at the
# MemoryHigh ceiling (602 MiB) both before and after the Oct 10 sources, so it cannot show what a
# change costs. The daemon's own anonymous memory and swap can.
PROCMEM = ROOT / "logs" / "procmem.csv"
PROCMEM_FIELDS = ("VmRSS", "RssAnon", "RssFile", "RssShmem", "VmSwap")

LIVENESS_SEC = 900
BARREN_MIN = 150
DISK_PCT = 85
BACKUP_MIN = 150

HOST = os.uname().nodename

# SILENCE -- a feed that answers but no longer produces. sebi_all served an empty 200 ("[]"-sized body,
# items_seen=0, body_changed=1) from 2026-11-15 to 11-26 and no alarm noticed: the breaker (source:<key>)
# only sees HTTP failures. Business_Standard likewise returned 403 for 6.7 days (12-03..12-10).
#
# Measured on the 2026-12-28 snapshot (Sep 2 - Dec 28), gap = time between consecutive NEW ORIGINAL
# articles (revision_of IS NULL) of one source, by articles.fetched_at, with
#   - stretches where the source itself was not polled (>1h between its polls) removed,
#   - Saturday and Sunday (IST) removed from the clock: weekday-only publishers (SEBI, RBI, NSE
#     filings) pause for ~50-72h every Friday->Monday, and a wall clock needed 108h for sebi_all and
#     still false-alarmed 3 times in the Nov-Dec holdout,
#   - gaps that were themselves outages removed (200 with an empty parsed body, or >=50% failed polls),
#     otherwise the silence being detected would calibrate its own threshold.
# SILENCE_GAP_H is that longest clean gap in business hours. The limit is SILENCE_K x it, rounded UP
# to 12h, floor 24h. K=1.5 is the knee of a sweep run on a holdout (limits fitted on Sep 2 - Oct 31,
# scored on Nov 1 - Dec 28): K=2.0 missed the second sebi_all silence, K<=1.25 raised false alarms,
# K=1.5 raised none and caught every real silence.
# Only sources with >=200 originals are listed: a sparse feed's longest gap is not measurable in four
# months (ecb_press 22 originals, fed_press_all 47, a 1-month calibration of such feeds false-alarmed
# 31 times in the holdout), so those are in SILENCE_EXEMPT, named, with their reason.
SILENCE_K = 1.5
SILENCE_FLOOR_H = 24
SILENCE_ROUND_H = 12
SILENCE_POLL_GAP_SEC = 3600       # >1h between a source's own polls = not polled; the clock restarts
SILENCE_GAP_H = {
    # tier 0
    "pib_all": 14.0, "pib_english": 13.9, "rbi_press": 38.0, "sebi_all": 48.0,
    # tier 2
    "bloomberg_economics": 11.6, "bloomberg_markets": 7.2, "bs_industry": 15.4, "bs_latest": 7.7,
    "bs_markets": 12.4, "bs_top_stories": 9.8, "bt_all": 7.0, "cnbc18_business": 16.8,
    "cnbc18_economy": 25.2, "cnbc18_latest": 6.3, "cnbc18_market": 10.8, "et_markets": 11.5,
    "hbl_companies": 14.8, "hbl_main": 8.6, "hbl_markets": 11.6, "hbl_stocks": 20.8,
    "investing_commodities": 15.8, "investing_economy": 7.4, "livemint_markets": 6.0,
    "marketwatch_top": 15.5, "mint_companies": 6.4, "mint_industry": 17.7, "mint_money": 9.1,
    "mint_news": 7.0, "nse_buyback": 46.7, "nse_integrated_filing": 28.6, "nse_offer_documents": 43.0,
    "nse_voting_results": 71.1,
    # tier 3
    "boj_whatsnew": 58.6, "gnews_india_macro": 9.2, "gnews_rbi_policy": 13.8, "gnews_rupee_fx": 33.0,
    "gnews_sebi": 18.8, "gnews_sensex_nifty": 4.5,
}
SILENCE_EXEMPT = {
    "ecb_press": "22 originals in 80 days; longest gap 229 bus-h, not measurable",
    "fed_monetary": "22 originals; longest gap 264 bus-h",
    "fed_press_all": "47 originals; longest gap 195 bus-h",
    "rbi_notifications": "137 originals; longest gap 192 bus-h (limit would be 12 days)",
    "boe_publications": "114 originals; longest gap 92 bus-h, 1-month calibration false-alarmed 7 times",
    "nse_corporate_action": "158 originals, mostly revisions of one URL; 117 bus-h gap",
    "nse_sast_reg29": "698 originals but longest gap 167 bus-h: limit 252h exceeds the 120h cap",
    "nse_sast_reg31": "109 originals; longest gap 295 bus-h",
    "nse_financial_results": "2 originals; disabled",
    "moneycontrol_business": "0 originals; disabled",
    "eia_press": "14 originals; the breaker (source:<key>) covers its 403s",
    "eia_today_in_energy": "41 originals; the breaker (source:<key>) covers its 403s",
}


def healthchecks_url() -> str | None:
    """The external dead-man's ping URL, or None when it has not been configured yet.

    Absence is reported, never silently skipped: a dead-man nobody is pinging is the exact shape of
    an instrument that exists and does nothing, which this project has already been bitten by.
    """
    env = os.environ.get("NEWSFEED_HC_URL")
    if env:
        return env.strip()
    try:
        url = (ROOT / ".healthchecks_url").read_text().strip()
        return url or None
    except OSError:
        return None


def ping_deadman(ok: bool) -> str:
    """Ping the external dead-man when healthy. Returns a one-word status for the log."""
    url = healthchecks_url()
    if not url:
        return "unconfigured"
    if not ok:
        return "withheld (liveness red)"
    try:
        req = urllib.request.Request(url, headers={"User-Agent": f"newsfeed/{HOST}"})
        with urllib.request.urlopen(req, timeout=20, context=_ssl_context()) as r:
            # The STATUS CODE cannot tell a real check from a non-existent one: hc-ping.com answers
            # 200 for any well-formed UUID. Only the body distinguishes them -- "OK" for a
            # registered check, "OK (not found)" otherwise. Reporting a 200 as a successful ping
            # would mean a typo'd URL looked healthy forever while nothing was being monitored.
            body = (r.read(64) or b"").decode("utf-8", "replace").strip()
            if "not found" in body.lower():
                return f"pinged-but-CHECK-NOT-FOUND ({body!r}) -- the URL names no live check"
            return f"pinged ({r.status} {body!r})"
    except (urllib.error.URLError, OSError) as exc:
        return f"FAILED ({type(exc).__name__})"


def topic() -> str:
    t = os.environ.get("NEWSFEED_NTFY_TOPIC")
    if t:
        return t.strip()
    return (ROOT / ".ntfy_topic").read_text().strip()


def _ssl_context() -> ssl.SSLContext:
    """The Mac's Python has no system CA store wired into urllib, so a bare urlopen fails with
    CERTIFICATE_VERIFY_FAILED -- and a push that silently fails is worse than no push at all.
    certifi is already a dependency of the fetch stack."""
    try:
        import certifi
        return ssl.create_default_context(cafile=certifi.where())
    except ImportError:
        return ssl.create_default_context()


def push(title: str, body: str, priority: str, tags: str) -> bool:
    req = urllib.request.Request(
        f"https://ntfy.sh/{topic()}",
        data=body.encode(),
        headers={"Title": title, "Priority": priority, "Tags": tags},
        method="POST",
    )
    try:
        with urllib.request.urlopen(req, timeout=20, context=_ssl_context()) as r:
            return 200 <= r.status < 300
    except (urllib.error.URLError, OSError) as exc:
        print(f"  ntfy push FAILED: {exc}", file=sys.stderr)
        return False


def load_state() -> dict:
    try:
        return json.loads(STATE.read_text())
    except (OSError, ValueError):
        return {}


def save_state(s: dict) -> None:
    STATE.parent.mkdir(parents=True, exist_ok=True)
    STATE.write_text(json.dumps(s, indent=1))


def _check_liveness(conn: sqlite3.Connection, now: dt.datetime) -> tuple[tuple[str, bool, str], float]:
    last_poll = conn.execute("select max(started_at) from fetch_log where error_class is null").fetchone()[0]
    age = (now - dt.datetime.strptime(last_poll[:19], "%Y-%m-%dT%H:%M:%S")).total_seconds()
    return (("liveness", age > LIVENESS_SEC,
             f"last clean poll {age/60:.1f} min ago (limit {LIVENESS_SEC/60:.0f} min)"), age)


def _check_barren(conn: sqlite3.Connection, now: dt.datetime, polling: bool) -> tuple[str, bool, str]:
    last_art = conn.execute("select max(fetched_at) from articles").fetchone()[0]
    art_age = (now - dt.datetime.strptime(last_art[:19], "%Y-%m-%dT%H:%M:%S")).total_seconds() / 60
    # Barren only counts when polling is alive -- otherwise it is just liveness again, and two
    # alarms firing for one cause is how an alert channel gets muted.
    return ("barren", polling and art_age > BARREN_MIN,
            f"no new article for {art_age:.0f} min while polling (limit {BARREN_MIN} min, "
            f"35-day healthy max 70 min)")


def _check_disk() -> tuple[str, bool, str]:
    used = shutil.disk_usage(ROOT)
    pct = used.used / used.total * 100
    return ("disk", pct > DISK_PCT,
            f"{pct:.0f}% of {used.total/2**30:.0f} GiB used, {used.free/2**30:.0f} GiB free")


def _check_backup() -> tuple[str, bool, str]:
    # .CORRUPT copies are renamed from a verification failure and keep a fresh mtime; counting them
    # let an hour-after-hour failing backup read as "newest backup 5 min old".
    stamps = sorted(p for p in BACKUPS.glob("newsfeed-2*.db*")
                    if not p.name.endswith(".CORRUPT")) if BACKUPS.is_dir() else []
    corrupt = len(list(BACKUPS.glob("newsfeed-2*.CORRUPT"))) if BACKUPS.is_dir() else 0
    if stamps:
        newest = max(p.stat().st_mtime for p in stamps)
        b_age = (dt.datetime.now().timestamp() - newest) / 60
        return ("backup", b_age > BACKUP_MIN,
                f"newest VERIFIED backup {b_age:.0f} min old, {len(stamps)} kept, "
                f"{corrupt} .CORRUPT (limit {BACKUP_MIN} min)")
    return ("backup", True, "no timestamped backup present at all")


def checks() -> list[tuple[str, bool, str]]:
    """(name, firing, detail) for each alarm.

    Every check is independent: one that raises (locked or corrupt DB, a NULL where a timestamp was
    expected, an unreadable directory) becomes a FIRING "check_error:<name>" alarm and the others
    still run. Before, the exception left main() with nothing evaluated, nothing pushed and the
    state file unsaved -- the alarm script failing was silent. A failed liveness check is simply
    absent from the result, which main() treats as "liveness not evaluated" (dead-man withheld).
    """
    now = dt.datetime.now(dt.timezone.utc).replace(tzinfo=None)
    out: list[tuple[str, bool, str]] = []
    errors: set[str] = set()
    ran: set[str] = set()                  # checks that evaluated cleanly THIS run

    def run(name: str, fn):
        try:
            result = fn()
            ran.add(name)
            return result
        except Exception as exc:
            errors.add(name)
            out.append((f"check_error:{name}", True,
                        f"check '{name}' raised {type(exc).__name__}: {exc}"))
            return None

    conn = run("db", lambda: sqlite3.connect(f"file:{DB}?mode=ro", uri=True, timeout=30))
    try:
        age = None
        if conn is not None:
            res = run("liveness", lambda: _check_liveness(conn, now))
            if res is not None:
                out.append(res[0])
                age = res[1]
        if age is not None:
            polling = age <= LIVENESS_SEC
            r = run("barren", lambda: _check_barren(conn, now, polling))
            if r is not None:
                out.append(r)
            r = run("sources", lambda: source_checks(conn, polling))
            if r is not None:
                out.extend(r)
            r = run("silence", lambda: source_silence_checks(conn, polling, now))
            if r is not None:
                out.extend(r)
    finally:
        if conn is not None:
            conn.close()

    for fn, name in ((_check_disk, "disk"), (_check_backup, "backup")):
        r = run(name, fn)
        if r is not None:
            out.append(r)

    for name, entry in sorted(load_state().items()):
        # Only a check that actually ran cleanly can recover. barren and sources are skipped while
        # liveness itself cannot be evaluated; "not run" is not "evaluates again without error".
        if name.startswith("check_error:") and entry.get("firing") and name[12:] in ran:
            out.append((name, False, f"check '{name[12:]}' evaluates again without error"))
    return out


def source_checks(conn: sqlite3.Connection, polling: bool) -> list[tuple[str, bool, str]]:
    """One alarm per source the circuit breaker has disabled ("source:<key>").

    No threshold of our own: the daemon's breaker already applies health.disabled_after_failures
    (10 consecutive failures) and marks the row status='disabled'. A source switched off on purpose
    keeps status 'active' with enabled=0, so it never fires here. Both EIA feeds were disabled this
    way on 2026-12-18 (HTTP 403, 473 failures each by 12-28) and no alarm said so.

    Per source, so a second feed dying is announced although the first is still down. A source that
    was firing and has since recovered is still emitted once, not firing, so the edge loop sends its
    RECOVERED notice. Silent while polling is dead: every source trips its breaker in an outage, and
    liveness already reports that -- forty-five notices for one cause is how a channel gets muted.
    """
    if not polling:
        return []
    rows = conn.execute("select key, consecutive_failures, last_success_at from sources "
                        "where status = 'disabled' order by key").fetchall()
    # consecutive_failures is reset by a daemon restart while status='disabled' persists (the
    # breaker's state is sticky across restarts), so 0 here does not mean "no failures": say so.
    out = [(f"source:{key}", True,
            f"{key} is disabled by the circuit breaker "
            + (f"({fails} consecutive failures recorded" if fails else
               "(failure count since reset by a restart")
            + f"; last success {(last or 'never')[:16]}). The disabled state survives restarts, "
              "after which the feed is not polled at all: re-enabling it is a manual step.")
           for key, fails, last in rows]
    down = {name for name, _, _ in out}
    for name, entry in sorted(load_state().items()):
        if name.startswith("source:") and entry.get("firing") and name not in down:
            out.append((name, False, f"{name[7:]} polling again (no longer disabled)"))
    return out


def silence_limit_h(key: str) -> int:
    """Business hours of silence that fire the alarm for `key`: SILENCE_K x its measured longest gap."""
    g = SILENCE_GAP_H[key]
    return max(SILENCE_FLOOR_H, math.ceil(SILENCE_K * g / SILENCE_ROUND_H) * SILENCE_ROUND_H)


def business_hours(a: dt.datetime, b: dt.datetime) -> float:
    """Hours from a to b (naive UTC) with Saturday and Sunday (IST) removed."""
    ist = dt.timedelta(hours=5, minutes=30)
    cur, end, total = a + ist, b + ist, 0.0
    while cur < end:
        nxt = min(end, cur.replace(hour=0, minute=0, second=0, microsecond=0) + dt.timedelta(days=1))
        if cur.weekday() < 5:
            total += (nxt - cur).total_seconds()
        cur = nxt
    return total / 3600


def _parse_ts(ts: str) -> dt.datetime:
    return dt.datetime.strptime(ts[:19], "%Y-%m-%dT%H:%M:%S")


def source_silence_checks(conn: sqlite3.Connection, polling: bool,
                          now: dt.datetime) -> list[tuple[str, bool, str]]:
    """One alarm per source that is polled normally but has produced no new original article for
    longer than its measured limit ("source_silent:<key>").

    This is the gap the breaker cannot see: a feed that returns 200 with nothing in it, or 403s
    below the breaker's reach, or serves a frozen page. It is NOT the breaker's alarm: a source the
    breaker disabled or someone switched off is skipped (source:<key> already speaks for it).

    The clock starts at the newest original article, or at the end of the latest stretch in which
    the source's own polls were more than an hour apart -- after a daemon outage or restart the
    silence is counted from when polling resumed, not from before it. A source whose last poll is
    over an hour old is not polled at all; that is not silence either. Silent while polling is
    dead, like source:<key>: liveness reports that, once.
    """
    if not polling:
        return []
    out: list[tuple[str, bool, str]] = []
    rows = conn.execute("select id, key from sources where enabled = 1 and status != 'disabled' "
                        "order by key").fetchall()
    for sid, key in rows:
        if key not in SILENCE_GAP_H:
            continue
        # NOT INDEXED: walk the rowid backwards (ids rise with ingestion) and stop at the first hit;
        # the (source_id, url) index would instead visit every row of a 27k-article source.
        row = conn.execute("select fetched_at from articles not indexed "
                           "where source_id = ? and revision_of is null order by id desc limit 1",
                           (sid,)).fetchone()
        if row is None:
            continue
        limit = silence_limit_h(key)
        ref = _parse_ts(row[0])
        if business_hours(ref, now) < limit:
            continue
        # from one poll-gap before the article, so a daemon that was down when it arrived is seen
        since = (ref - dt.timedelta(seconds=SILENCE_POLL_GAP_SEC)).strftime("%Y-%m-%dT%H:%M:%S")
        polls = conn.execute("select started_at, http_status, error_class, items_seen, body_changed "
                             "from fetch_log where source_id = ? and started_at > ? "
                             "order by started_at", (sid, since)).fetchall()
        prev, bad, empty = ref, 0, 0
        for ts, status, err, seen, changed in polls:
            t = _parse_ts(ts)
            if (t - prev).total_seconds() > SILENCE_POLL_GAP_SEC:
                ref, bad, empty = t, 0, 0                 # polling resumed here: restart the clock
            prev = t
            if t >= ref:
                bad += 1 if (err or status not in (200, 304)) else 0
                empty += 1 if (status == 200 and seen == 0 and changed == 1) else 0
        if not polls or (now - prev).total_seconds() > SILENCE_POLL_GAP_SEC:
            continue                                      # not being polled: not "silent"
        silent = business_hours(ref, now)
        if silent < limit:
            continue
        n = sum(1 for p in polls if _parse_ts(p[0]) >= ref)
        out.append((f"source_silent:{key}", True,
                    f"{key}: no new article for {silent:.0f} business hours (limit {limit}h = "
                    f"{SILENCE_K}x its longest healthy gap {SILENCE_GAP_H[key]}h; weekends excluded), "
                    f"last {ref:%Y-%m-%d %H:%M}Z. Since then {n} polls: {bad} failed, {empty} returned "
                    "an empty feed. The feed answers; it has stopped producing."))
    firing_now = {name for name, _, _ in out}
    for name, entry in sorted(load_state().items()):
        if name.startswith("source_silent:") and entry.get("firing") and name not in firing_now:
            out.append((name, False, f"{name[14:]} produced a new article again (or is no longer checked)"))
    return out


def read_proc_memory(status_text: str) -> dict[str, int]:
    """The kB fields of interest from a /proc/<pid>/status text."""
    out = {}
    for line in status_text.splitlines():
        key, _, value = line.partition(":")
        if key in PROCMEM_FIELDS and value.strip():
            out[key] = int(value.split()[0])
    return out


def daemon_pid() -> int | None:
    import subprocess
    try:
        r = subprocess.run(["systemctl", "show", "-p", "MainPID", "--value", "newsfeed.service"],
                           capture_output=True, text=True, timeout=10)
        pid = int(r.stdout.strip() or 0)
    except (OSError, ValueError, subprocess.SubprocessError):
        return None
    return pid or None


def sample_process_memory(pid: int | None, path: Path | None = None) -> str:
    """Append one CSV row of the daemon's memory; return a one-line summary. Never raises."""
    path = path or PROCMEM                       # resolved at call time, so tests can redirect it
    if not pid:
        return "no daemon pid; not sampled"
    try:
        mem = read_proc_memory(Path(f"/proc/{pid}/status").read_text())
    except OSError as exc:
        return f"pid {pid}: /proc unreadable ({exc.__class__.__name__}); not sampled"
    if not all(f in mem for f in PROCMEM_FIELDS):
        return f"pid {pid}: fields missing {[f for f in PROCMEM_FIELDS if f not in mem]}; not sampled"
    try:
        new = not path.exists()
        with path.open("a") as fh:
            if new:
                fh.write("ts,pid," + ",".join(f + "_kb" for f in PROCMEM_FIELDS) + "\n")
            ts = dt.datetime.now(dt.timezone.utc).isoformat(timespec="seconds")
            fh.write(f"{ts},{pid}," + ",".join(str(mem[f]) for f in PROCMEM_FIELDS) + "\n")
    except OSError as exc:
        return f"write failed ({exc.__class__.__name__})"
    mib = lambda k: mem[k] / 1024
    return (f"rss {mib('VmRSS'):.0f} MiB (anon {mib('RssAnon'):.0f}, file {mib('RssFile'):.0f}), "
            f"swap {mib('VmSwap'):.0f} MiB")


def main() -> int:
    # state[name]["firing"] records what the USER WAS LAST TOLD, not what the check saw. An edge
    # moves it only once its notice was delivered; a failed push leaves it where it was, so the next
    # run sees the same edge and pushes again. Recording the new state regardless is how a failed
    # push lost an alert for good: nothing retried it and "no repeat while firing" kept it silent
    # (the Mac's twin of this loop logged ntfy DNS failures and HTTP 429s, 2026-12).
    state = load_state()
    seen: dict[str, bool] = {}               # what the checks actually saw this run
    sent = 0
    for name, firing, detail in checks():
        seen[name] = firing
        was = state.get(name, {}).get("firing", False)
        print(f"  {name:9s} {'FIRING ' if firing else 'ok     '} {detail}")
        if firing != was:
            if firing:
                ok = push(f"newsfeed {name.upper()} on {HOST}", detail,
                          "urgent" if name == "liveness" else "high", "rotating_light")
            else:
                ok = push(f"newsfeed {name} RECOVERED on {HOST}", detail, "default", "white_check_mark")
            if not ok:
                print(f"  {name:9s} notice NOT delivered; the next run retries it")
                state.setdefault(name, {"firing": was})["undelivered"] = detail
                continue
            sent += 1
        state[name] = {"firing": firing, "detail": detail,
                       "since": state.get(name, {}).get("since") if firing == was
                       else dt.datetime.now(dt.timezone.utc).isoformat(timespec="seconds")}
    # The dead-man is pinged only when liveness is green, so the external watcher also fires if
    # the daemon dies or this script stops running at all. It follows what the check SAW, not the
    # stored state: an undelivered liveness notice must not let the dead-man report healthy.
    # A liveness check that raised is absent from `seen`: not evaluated is not healthy.
    liveness_ok = "liveness" in seen and not seen["liveness"]
    print(f"  deadman   {ping_deadman(liveness_ok)}")
    try:
        print(f"  procmem   {sample_process_memory(daemon_pid())}")
    except Exception as exc:                      # an instrument must never break the alarms
        print(f"  procmem   error {exc.__class__.__name__}")

    save_state(state)
    print(f"  {sent} notification(s) sent")
    return 0


if __name__ == "__main__":
    sys.exit(main())
