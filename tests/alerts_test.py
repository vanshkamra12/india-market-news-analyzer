"""Alarm contracts for scripts/alerts.py.

An alert channel fails in two opposite ways and both have already happened on this project:

  - it cries wolf, and gets muted. The barren detector flagged three healthy CNBC feeds as
    degraded while they were storing 258/98/328 articles, because its threshold of 5 was
    guessed rather than measured.
  - it never fires, and is trusted anyway. The dead-feed detector had never worked at all.

So every alarm below is driven in BOTH directions against a synthetic database, and each
section ends by reintroducing the bug and showing the check goes red.

  1. EDGES      -- notify on the rising edge, recover on the falling edge.
  2. NO SPAM    -- a still-firing alarm must not re-notify every five minutes.
  3. THRESHOLDS -- each alarm fires above its limit and is silent below it.
  4. BARREN/LIVENESS EXCLUSIVITY -- a dead daemon must raise liveness only. Two alarms for one
                   cause is how a channel gets muted.
  5. UNDELIVERED -- a push that fails must be retried next run, not recorded as told; and the
                   dead-man follows what the check saw, not whether the notice got through.
"""
from __future__ import annotations

import datetime as dt
import importlib.util
import os
import pathlib
import shutil
import sqlite3
import sys
import tempfile
from tests import _summary

ROOT = pathlib.Path(__file__).resolve().parents[1]
spec = importlib.util.spec_from_file_location("alerts", ROOT / "scripts" / "alerts.py")
alerts = importlib.util.module_from_spec(spec)
spec.loader.exec_module(alerts)

PASS: list[str] = []
FAIL: list[str] = []


def check(label: str, ok: bool) -> None:
    (PASS if ok else FAIL).append(label)
    print(f"  [{'PASS' if ok else 'FAIL'}] {label}")


SENT: list[tuple[str, str]] = []


class _PinnedDisk:
    """The edge tests are about notification bookkeeping, not disk. Reading the REAL filesystem
    made them fail the moment the Mac crossed 85%: a second alarm fired and the counts moved.
    A test whose result depends on the free space of the machine running it is not a test."""

    def __init__(self, pct: float) -> None:
        self.pct = pct

    def __enter__(self):
        import collections
        Usage = collections.namedtuple("Usage", "total used free")
        gib = 2 ** 30
        self._real = alerts.shutil.disk_usage
        alerts.shutil.disk_usage = lambda _p: Usage(
            145 * gib, int(self.pct / 100 * 145 * gib), int((1 - self.pct / 100) * 145 * gib))
        return self

    def __exit__(self, *exc):
        alerts.shutil.disk_usage = self._real
        return False


def fake_push(title, body, priority, tags):
    SENT.append((title, body))
    return True


def synth(poll: float, art: float, backup: float) -> pathlib.Path:
    """A database whose newest clean poll and newest article sit at chosen ages."""
    d = pathlib.Path(tempfile.mkdtemp(prefix="nf-alert-"))
    db = d / "newsfeed.db"
    now = dt.datetime.now(dt.timezone.utc).replace(tzinfo=None)
    iso = lambda m: (now - dt.timedelta(minutes=m)).strftime("%Y-%m-%dT%H:%M:%S.000Z")
    c = sqlite3.connect(db)
    c.executescript("""
        create table fetch_log (id integer primary key, started_at text, error_class text);
        create table articles  (id integer primary key, fetched_at text);
        create table sources   (id integer primary key, key text, enabled int, status text,
                                consecutive_failures int, last_success_at text);
        insert into sources (key, enabled, status, consecutive_failures, last_success_at) values
            ('healthy_feed', 1, 'active', 0, '2026-12-28T15:00:00Z'),
            ('retired_on_purpose', 0, 'active', 0, '2026-11-12T07:44:00Z');
    """)
    c.execute("insert into fetch_log (started_at, error_class) values (?, null)", (iso(poll),))
    # an errored poll more recent than the clean one must not count as liveness
    c.execute("insert into fetch_log (started_at, error_class) values (?, 'timeout')", (iso(0),))
    c.execute("insert into articles (fetched_at) values (?)", (iso(art),))
    c.commit(); c.close()

    b = d / "backups"; b.mkdir()
    f = b / "newsfeed-20261007T000000.db.gz"
    f.write_bytes(b"x")
    import os
    t = dt.datetime.now().timestamp() - backup * 60
    os.utime(f, (t, t))

    alerts.DB = db
    alerts.BACKUPS = b
    alerts.STATE = d / "run" / "alert_state.json"
    return d


def firing(poll=1.0, art=1.0, backup=1.0) -> dict[str, bool]:
    d = synth(poll, art, backup)
    try:
        return {n: f for n, f, _ in alerts.checks()}
    finally:
        shutil.rmtree(d)


def thresholds_section() -> None:
    print("\n3. THRESHOLDS -- each alarm fires above its measured limit, silent below")
    lim = alerts.LIVENESS_SEC / 60
    check(f"liveness silent at {lim - 1:.0f} min", firing(poll=lim - 1)["liveness"] is False)
    check(f"liveness fires at {lim + 1:.0f} min", firing(poll=lim + 1)["liveness"] is True)
    b = alerts.BARREN_MIN
    check(f"barren silent at {b - 10} min", firing(art=b - 10)["barren"] is False)
    check(f"barren fires at {b + 10} min", firing(art=b + 10)["barren"] is True)
    check("barren silent at the 70 min healthy maximum actually observed",
          firing(art=70)["barren"] is False)
    # disk reads the real filesystem, so drive it through shutil instead of filling a volume.
    import collections
    Usage = collections.namedtuple("Usage", "total used free")
    real_du = alerts.shutil.disk_usage
    gib = 2 ** 30
    alerts.shutil.disk_usage = lambda _p: Usage(145 * gib, int(0.80 * 145 * gib), int(0.20 * 145 * gib))
    silent = firing()["disk"]
    alerts.shutil.disk_usage = lambda _p: Usage(145 * gib, int(0.90 * 145 * gib), int(0.10 * 145 * gib))
    fires = firing()["disk"]
    alerts.shutil.disk_usage = real_du
    check(f"disk silent at 80% (limit {alerts.DISK_PCT}%)", silent is False)
    check("disk fires at 90%", fires is True)

    k = alerts.BACKUP_MIN
    check(f"backup silent at {k - 10} min", firing(backup=k - 10)["backup"] is False)
    check(f"backup fires at {k + 10} min", firing(backup=k + 10)["backup"] is True)


def exclusivity_section() -> None:
    print("\n4. EXCLUSIVITY -- a dead daemon raises liveness ONLY, never liveness+barren")
    f = firing(poll=600, art=600)       # dead for ten hours: both raw conditions are true
    check("liveness fires", f["liveness"] is True)
    check("barren stays silent because polling is not alive", f["barren"] is False)
    f2 = firing(poll=1, art=600)        # polling fine, nothing arriving: the real barren case
    check("barren fires when polling IS alive", f2["barren"] is True)
    check("and liveness stays silent", f2["liveness"] is False)


def edges_section() -> None:
    print("\n1./2. EDGES and NO SPAM -- notify once on rising, once on falling, nothing between")
    SENT.clear()
    real, alerts.push = alerts.push, fake_push
    d = synth(poll=600, art=1, backup=1)
    try:
      with _PinnedDisk(50):
        alerts.main()
        check(f"rising edge notified once ({len(SENT)})", len(SENT) == 1)
        check("the notice names the alarm", "LIVENESS" in SENT[0][0])
        alerts.main()
        alerts.main()
        check(f"still firing: no further notice ({len(SENT)} total after 3 runs)", len(SENT) == 1)

        # recover: rewrite the clean poll to be recent, keep the state file
        state = alerts.STATE
        c = sqlite3.connect(alerts.DB)
        now = dt.datetime.now(dt.timezone.utc).replace(tzinfo=None)
        c.execute("update fetch_log set started_at=? where error_class is null",
                  (now.strftime("%Y-%m-%dT%H:%M:%S.000Z"),))
        c.commit(); c.close()
        check("state file persisted between runs", state.exists())
        alerts.main()
        check(f"falling edge notified ({len(SENT)} total)", len(SENT) == 2)
        check("the recovery notice says RECOVERED", "RECOVERED" in SENT[1][0])
        alerts.main()
        check(f"recovered and quiet: no further notice ({len(SENT)})", len(SENT) == 2)
    finally:
        alerts.push = real
        shutil.rmtree(d)


def undelivered_section() -> None:
    print("\n5. UNDELIVERED -- a failed push is retried, never recorded as told")
    attempts: list[str] = []
    fail_next = [0]

    def flaky_push(title, body, priority, tags):
        attempts.append(title)
        if fail_next[0]:
            fail_next[0] -= 1
            return False
        return True

    pinged: list[bool] = []
    real_push, real_ping = alerts.push, alerts.ping_deadman
    alerts.push = flaky_push
    alerts.ping_deadman = lambda ok: pinged.append(ok) or "stub"
    d = synth(poll=600, art=1, backup=1)
    try:
      with _PinnedDisk(50):
        fail_next[0] = 1
        alerts.main()
        st = alerts.load_state().get("liveness", {})
        check(f"rising edge, push FAILED: state still says the user was not told ({st.get('firing')})",
              st.get("firing") is False and "undelivered" in st)
        check(f"the dead-man is withheld anyway: it follows the check, not the notice ({pinged[-1:]})",
              pinged[-1:] == [False])
        alerts.main()
        check(f"next run retries the same edge ({len(attempts)} attempts)", len(attempts) == 2)
        st = alerts.load_state().get("liveness", {})
        check("delivered on retry: now recorded as firing, marker cleared",
              st.get("firing") is True and "undelivered" not in st)
        alerts.main()
        check(f"delivered and still firing: no further push ({len(attempts)})", len(attempts) == 2)

        c = sqlite3.connect(alerts.DB)
        now = dt.datetime.now(dt.timezone.utc).replace(tzinfo=None)
        c.execute("update fetch_log set started_at=? where error_class is null",
                  (now.strftime("%Y-%m-%dT%H:%M:%S.000Z"),))
        c.commit(); c.close()
        fail_next[0] = 1
        alerts.main()
        check("falling edge, push FAILED: still recorded as firing",
              alerts.load_state()["liveness"]["firing"] is True)
        check(f"...but the dead-man is pinged as healthy: liveness really is green ({pinged[-1:]})",
              pinged[-1:] == [True])
        alerts.main()
        check(f"the RECOVERED notice is retried and delivered ({attempts[-1]!r})",
              "RECOVERED" in attempts[-1] and alerts.load_state()["liveness"]["firing"] is False)
        n = len(attempts)
        alerts.main()
        check(f"recovered and quiet afterwards ({len(attempts) - n} pushes)", len(attempts) == n)
    finally:
        alerts.push, alerts.ping_deadman = real_push, real_ping
        shutil.rmtree(d)


def corrupt_backup_section() -> None:
    print("\n6. A .CORRUPT copy is not a backup")
    d = synth(poll=1, art=1, backup=300)              # the newest VERIFIED backup is 5 h old
    try:
        fresh = alerts.BACKUPS / "newsfeed-20261229T000000.db.CORRUPT"
        fresh.write_bytes(b"x")                       # failed verification a minute ago
        f = {n: (on, txt) for n, on, txt in alerts.checks()}
        check(f"a fresh .CORRUPT beside a 5 h old backup -> backup FIRES ({f['backup'][1]})",
              f["backup"][0] is True)
        check("the detail counts the .CORRUPT copy", "1 .CORRUPT" in f["backup"][1])
        for p in alerts.BACKUPS.glob("newsfeed-2*.db.gz"):
            p.unlink()
        f = {n: (on, txt) for n, on, txt in alerts.checks()}
        check(f"only a .CORRUPT present -> 'no timestamped backup' fires ({f['backup'][1]})",
              f["backup"][0] is True and "no timestamped backup" in f["backup"][1])
    finally:
        shutil.rmtree(d)


def source_section() -> None:
    print("\n7. SOURCES -- one alarm per breaker-disabled feed; silent while polling is dead")
    SENT.clear()
    real, alerts.push = alerts.push, fake_push
    real_ping, alerts.ping_deadman = alerts.ping_deadman, (lambda ok: "stub")
    d = synth(poll=1, art=1, backup=1)

    def set_status(key, status, fails):
        c = sqlite3.connect(alerts.DB)
        n = c.execute("update sources set status=?, enabled=?, consecutive_failures=? where key=?",
                      (status, 0 if status == "disabled" else 1, fails, key)).rowcount
        if not n:
            c.execute("insert into sources (key, enabled, status, consecutive_failures, "
                      "last_success_at) values (?, 0, ?, ?, '2026-12-18T20:50:00Z')",
                      (key, status, fails))
        c.commit(); c.close()
    try:
      with _PinnedDisk(50):
        alerts.main()
        check(f"healthy + retired-on-purpose sources: nothing fires ({len(SENT)})", len(SENT) == 0)
        set_status("eia_press", "disabled", 473)
        alerts.main()
        check(f"a breaker-disabled feed fires once ({[t for t, _ in SENT]})",
              len(SENT) == 1 and "SOURCE:EIA_PRESS" in SENT[0][0] and "473" in SENT[0][1])
        set_status("eia_press", "disabled", 0)          # a restart resets the count, not the state
        f = {n: txt for n, on, txt in alerts.checks()}
        check(f"after a restart (0 failures recorded) the detail does not claim '0 failures' "
              f"({f['source:eia_press']!r})",
              "after 0" not in f["source:eia_press"] and "reset by a restart" in f["source:eia_press"])
        set_status("eia_press", "disabled", 473)
        alerts.main()
        check(f"still disabled: no repeat ({len(SENT)})", len(SENT) == 1)
        set_status("healthy_feed", "disabled", 10)
        alerts.main()
        check(f"a SECOND feed dying is announced although the first is still down ({len(SENT)})",
              len(SENT) == 2 and "SOURCE:HEALTHY_FEED" in SENT[1][0])
        set_status("healthy_feed", "active", 0)
        alerts.main()
        check(f"it recovers: one RECOVERED notice for it ({SENT[-1][0]!r})",
              len(SENT) == 3 and "source:healthy_feed RECOVERED" in SENT[-1][0])
        alerts.main()
        check(f"recovered and quiet ({len(SENT)})", len(SENT) == 3)

        # every source trips the breaker in an outage -- liveness reports that, alone
        c = sqlite3.connect(alerts.DB)
        old = (dt.datetime.now(dt.timezone.utc).replace(tzinfo=None) - dt.timedelta(minutes=600))
        c.execute("update fetch_log set started_at=? where error_class is null",
                  (old.strftime("%Y-%m-%dT%H:%M:%S.000Z"),))
        c.execute("update sources set status='disabled', enabled=0, consecutive_failures=10")
        c.commit(); c.close()
        n = len(SENT)
        alerts.main()
        new = [t for t, _ in SENT[n:]]
        check(f"polling dead + every source disabled -> liveness only ({new})",
              new == [f"newsfeed LIVENESS on {alerts.HOST}"])
    finally:
        alerts.push, alerts.ping_deadman = real, real_ping
        shutil.rmtree(d)


def check_error_section() -> None:
    print("\n6. CHECK ERRORS -- a check that raises is an alarm, and the others still run")
    SENT.clear()
    pinged: list[bool] = []
    real_push, real_ping = alerts.push, alerts.ping_deadman
    alerts.push = fake_push
    alerts.ping_deadman = lambda ok: pinged.append(ok) or "stub"
    d = synth(poll=600, art=1, backup=1)
    try:
      with _PinnedDisk(50):
        # Fault 1: the articles table vanishes -> the barren check raises OperationalError.
        c = sqlite3.connect(alerts.DB); c.execute("alter table articles rename to articles_x")
        c.commit(); c.close()
        try:
            alerts.main()
            survived = True
        except Exception as exc:
            survived = False
            print(f"    main() raised {type(exc).__name__}: {exc}")
        check("main() survives a raising check", survived)
        st = alerts.load_state() if alerts.STATE.exists() else {}
        check("state file saved despite the failure", alerts.STATE.exists())
        check("the raising check is a FIRING check_error:barren alarm",
              st.get("check_error:barren", {}).get("firing") is True)
        check("the other checks still ran: liveness fired and was pushed",
              st.get("liveness", {}).get("firing") is True
              and any("LIVENESS" in t for t, _ in SENT))
        check("the check_error alarm was pushed",
              any("CHECK_ERROR:BARREN" in t for t, _ in SENT))
        n = len(SENT)
        alerts.main()
        check(f"still failing: no repeat push ({len(SENT) - n})", len(SENT) == n)

        # barren still broken AND liveness now unevaluable: barren is SKIPPED, not re-run, so its
        # check_error must not "recover" (a false RECOVERED, then a repeat alarm next time).
        c = sqlite3.connect(alerts.DB)
        saved_polls = c.execute("select started_at, error_class from fetch_log "
                                "where error_class is null").fetchall()
        c.execute("delete from fetch_log where error_class is null"); c.commit(); c.close()
        n = len(SENT)
        alerts.main()
        check(f"a SKIPPED check does not recover ({[t for t, _ in SENT[n:]]})",
              not any("check_error:barren RECOVERED" in t for t, _ in SENT[n:])
              and alerts.load_state()["check_error:barren"]["firing"] is True)
        c = sqlite3.connect(alerts.DB)
        c.executemany("insert into fetch_log (started_at, error_class) values (?, ?)", saved_polls)
        c.commit(); c.close()

        # recovery: the table comes back
        c = sqlite3.connect(alerts.DB); c.execute("alter table articles_x rename to articles")
        c.commit(); c.close()
        alerts.main()
        check("recovered: falling edge pushed and state cleared",
              any("check_error:barren RECOVERED" in t for t, _ in SENT)
              and alerts.load_state()["check_error:barren"]["firing"] is False)

        # Fault 2: liveness itself cannot be evaluated (no clean poll row -> NULL).
        c = sqlite3.connect(alerts.DB); c.execute("delete from fetch_log where error_class is null")
        c.commit(); c.close()
        pinged.clear()
        try:
            alerts.main()
            survived = True
        except Exception:
            survived = False
        check("main() survives an unevaluable liveness", survived)
        check("check_error:liveness fires",
              alerts.load_state().get("check_error:liveness", {}).get("firing") is True)
        check(f"the dead-man is WITHHELD when liveness cannot be evaluated ({pinged[-1:]})",
              pinged[-1:] == [False])
        check("disk and backup were still evaluated",
              "disk" in alerts.load_state() and "backup" in alerts.load_state())

        # Fault 3: the database file itself is unreadable.
        alerts.DB.write_bytes(b"not a database" * 100)
        try:
            alerts.main()
            survived = True
        except Exception:
            survived = False
        check("main() survives a corrupt database", survived)
        check("disk/backup still evaluated with the DB corrupt",
              "disk" in alerts.load_state())
    finally:
        alerts.push, alerts.ping_deadman = real_push, real_ping
        shutil.rmtree(d, ignore_errors=True)


def falsifiability_section() -> None:
    print("\nFALSIFIABILITY -- reintroduce each bug and show the check goes red")
    SENT.clear()
    real, alerts.push = alerts.push, fake_push
    d = synth(poll=600, art=1, backup=1)
    try:
      with _PinnedDisk(50):
        # BUG 1: no state file -> every run re-notifies. This is the muted-channel failure.
        for _ in range(3):
            alerts.STATE.unlink(missing_ok=True)
            alerts.main()
        check(f"WITHOUT persisted state, 3 runs send 3 notices ({len(SENT)}) -- spam bug reproduced",
              len(SENT) == 3)

        # BUG 2: the guessed threshold of 5 barren polls, as a 5-minute barren limit.
        saved, alerts.BARREN_MIN = alerts.BARREN_MIN, 5
        f = firing(art=70)
        alerts.BARREN_MIN = saved
        check("WITH a guessed 5 min barren limit, the real 70 min healthy maximum false-fires",
              f["barren"] is True)

        # BUG 3: counting errored polls as liveness hides a daemon that only throws.
        d2 = synth(poll=600, art=1, backup=1)
        c = sqlite3.connect(alerts.DB)
        bad = c.execute("select count(*) from fetch_log where error_class is not null").fetchone()[0]
        c.close()
        naive = alerts.checks()
        shutil.rmtree(d2)
        check(f"an errored poll exists at age 0 ({bad} row) yet liveness still fires -- "
              "error_class filter is load-bearing",
              dict((n, f) for n, f, _ in naive)["liveness"] is True)
    finally:
        alerts.push = real
        shutil.rmtree(d, ignore_errors=True)


def procmem_section() -> None:
    print("\n== process memory sampler ==")
    import tempfile
    fixture = ("Name:\tpython\nVmPeak:\t 900000 kB\nVmRSS:\t  451000 kB\nRssAnon:\t  210000 kB\n"
               "RssFile:\t  240000 kB\nRssShmem:\t    1000 kB\nVmSwap:\t  182000 kB\n")
    m = alerts.read_proc_memory(fixture)
    check("parses RssAnon / RssFile / VmSwap exactly from a /proc status text",
          m == {"VmRSS": 451000, "RssAnon": 210000, "RssFile": 240000, "RssShmem": 1000, "VmSwap": 182000})
    check("VmPeak (which counts what is no longer held) is NOT read", "VmPeak" not in m)
    p = pathlib.Path(tempfile.mkdtemp()) / "procmem.csv"
    check("no pid: says so and writes nothing",
          "not sampled" in alerts.sample_process_memory(None, p) and not p.exists())
    check("an unreadable pid: says so and writes nothing",
          "not sampled" in alerts.sample_process_memory(2 ** 30, p) and not p.exists())
    if pathlib.Path("/proc/self/status").exists():
        out = alerts.sample_process_memory(os.getpid(), p)
        rows = p.read_text().splitlines()
        check(f"a live pid appends a header and one row ({out})",
              len(rows) == 2 and rows[0].startswith("ts,pid,"))
    else:
        print("  [SKIPPED] live-pid sample: no /proc on this host (the VM has one)")


def main() -> int:
    # main() is driven repeatedly below; it must never sample the real daemon or write the real CSV.
    import tempfile
    alerts.PROCMEM = pathlib.Path(tempfile.mkdtemp()) / "procmem.csv"
    real_daemon_pid = alerts.daemon_pid
    alerts.daemon_pid = lambda: None
    procmem_section()
    edges_section()
    undelivered_section()
    check_error_section()
    corrupt_backup_section()
    source_section()
    thresholds_section()
    exclusivity_section()
    falsifiability_section()
    print(f"\n{len(PASS)} passed, {len(FAIL)} failed")
    if FAIL:
        print("failed: " + ", ".join(FAIL))
    return 1 if FAIL else 0


if __name__ == "__main__":
    sys.exit(_summary.run(main, PASS, FAIL))
