"""The weekly v2 count must not depend on a successful archive pull, and must only ever count from a
VERIFIED archive.

    ./.venv/bin/python -m tests.v2_counter_test

From 2026-11-30 to 2026-12-14 every weekly run died at the pull step on `Connection reset by peer`
and recorded no count at all. Two pieces are tested here, neither needs the VM or any data:

  1. pull_archive.verified_chain -- which prefix of today's delta chain the last green verify
     proved. It must leave out deltas pulled since, and must refuse (never guess) when the base was
     replaced or a verified delta is missing, renamed or has had one inserted before it.
  2. v2_progress.choose_snapshot -- the decision: a failed pull is not fatal; a verify that ran and
     found a MISMATCH is fatal; a verify that could not reach the VM falls back to the verified chain.
"""
from __future__ import annotations

import importlib.util
import os
import sys
from tests import _summary

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
PASS: list[str] = []
FAIL: list[str] = []


def check(name: str, condition: bool, detail: str = "") -> None:
    (PASS if condition else FAIL).append(name)
    print(f"  [{'PASS' if condition else 'FAIL'}] {name}" + (f"  -- {detail}" if detail else ""))


def load(name: str):
    spec = importlib.util.spec_from_file_location(name, os.path.join(ROOT, "scripts", f"{name}.py"))
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    return mod


def raises(fn, exc) -> bool:
    try:
        fn()
    except exc:
        return True
    except Exception:
        return False
    return False


def main() -> int:
    from tests import _skip
    pa = load("pull_archive")
    try:
        v2 = load("v2_progress")
    except ModuleNotFoundError as exc:      # eventstudy/ is Mac-only; deploy_vm.sh never ships it
        v2 = None
        missing = exc.name

    print("== 1. the verified chain is a proved prefix, or nothing ==")
    base = "/a/base-20261007T121925Z.db.gz"
    d = [f"/a/delta-2026120{i}T000000000000Z.ndjson.gz" for i in range(1, 6)]
    rec = pa.verified_record(base, d[:3], "2026-12-07T15:22:17+00:00")
    got = pa.verified_chain(rec, base, d)
    check("deltas pulled after the verify are left out", got == d[:3],
          f"{len(got)} of {len(d)} returned")
    check("the chain exactly as verified is returned whole", pa.verified_chain(rec, base, d[:3]) == d[:3])
    check("no record -> refuses", raises(lambda: pa.verified_chain(None, base, d), LookupError))
    check("base replaced since the verify -> refuses",
          raises(lambda: pa.verified_chain(rec, "/a/base-20261215T000000Z.db.gz", d), LookupError))
    check("no base at all -> refuses", raises(lambda: pa.verified_chain(rec, None, d), LookupError))
    check("a verified delta missing -> refuses",
          raises(lambda: pa.verified_chain(rec, base, [d[0], d[2], d[3]]), LookupError))
    check("fewer deltas than verified -> refuses",
          raises(lambda: pa.verified_chain(rec, base, d[:2]), LookupError))
    inserted = sorted(d + ["/a/delta-20261201T120000000000Z.ndjson.gz"])
    check("a delta inserted inside the verified span -> refuses",
          raises(lambda: pa.verified_chain(rec, base, inserted), LookupError))
    rec0 = pa.verified_record(base, [], "2026-12-07T15:22:17+00:00")
    check("a verify of the base alone -> the empty chain", pa.verified_chain(rec0, base, d) == [])

    print("\n== 2. choose_snapshot: the pull is best-effort, verification is not ==")
    if v2 is None:
        _skip.skip("choose_snapshot (v2_progress)", f"module {missing} is not on this host (Mac only)")
        print(f"\n{len(PASS)} passed, {len(FAIL)} failed")
        return _skip.exit_code(FAIL)

    def run(pull_rc, verify_rc):
        calls = []

        def fallback():
            calls.append("fallback")
            return {"at": "2026-12-07T15:22:17+00:00", "deltas": 3}
        try:
            out = v2.choose_snapshot(lambda: pull_rc, lambda: verify_rc, fallback)
        except SystemExit as exc:
            return ("refused", type(exc).__name__, calls)
        return ("counted", out, calls)

    r = run(1, 0)
    check("pull FAILED, verify green -> counts from the fresh verify (old code aborted here)",
          r[0] == "counted" and "verified against the VM" in r[1] and not r[2], str(r))
    r = run(0, 0)
    check("pull ok, verify green -> counts, no fallback", r[0] == "counted" and not r[2], str(r))
    r = run(0, 2)
    check("verify found a MISMATCH -> refuses, and does not fall back",
          r[0] == "refused" and r[1] == "ArchiveRejected" and not r[2], str(r))
    r = run(1, 2)
    check("pull failed AND mismatch -> still refuses", r[0] == "refused" and not r[2], str(r))
    r = run(1, 1)
    check("VM unreachable for both -> counts from the last verified archive",
          r[0] == "counted" and r[2] == ["fallback"] and "last verified archive" in r[1], str(r))
    r = run(0, 255)
    check("verify crashed some other way -> falls back, never counts unverified",
          r[0] == "counted" and r[2] == ["fallback"], str(r))

    def no_record():
        raise LookupError("no verified chain on record")
    check("VM unreachable and no verified record -> error, nothing counted",
          raises(lambda: v2.choose_snapshot(lambda: 1, lambda: 1, no_record), LookupError))

    print("\n== 3. power assertion: caffeinate -i -s -w PID, no-op where it does not exist ==")
    import datetime as dt
    import sqlite3
    import tempfile
    spawned = []

    class FakeProc:
        def terminate(self):
            spawned.append("terminated")

    def fake_popen(cmd, **kw):
        spawned.append(cmd)
        return FakeProc()
    proc = pa.hold_awake(4242, popen=fake_popen, exists=lambda p: True)
    check("caffeinate spawned with -i -s -w <pid>",
          proc is not None and spawned[0][1:] == ["-i", "-s", "-w", "4242"]
          and spawned[0][0] == "/usr/bin/caffeinate", str(spawned))
    pa.release_awake(proc)
    check("release terminates it", spawned[-1] == "terminated")
    spawned.clear()
    check("no /usr/bin/caffeinate -> no-op, nothing spawned",
          pa.hold_awake(1, popen=fake_popen, exists=lambda p: False) is None and not spawned)

    def boom(cmd, **kw):
        raise OSError("nope")
    check("spawn failure never raises", pa.hold_awake(1, popen=boom, exists=lambda p: True) is None)

    # pull_archive._main: held only for an actual pull, not a skip. Stubbed, no VM, no real caffeinate.
    import io
    from contextlib import redirect_stdout
    held_calls = []
    saved = {k: getattr(pa, k) for k in ("hold_awake", "auto_should_skip", "pull_deltas", "base_path",
                                         "load_marks", "save_marks", "disk_report", "dark_wake_skip")}
    pa.hold_awake = lambda *a, **k: held_calls.append("hold") or None
    pa.pull_deltas = lambda: {}
    pa.base_path = lambda: "/x/base.db.gz"
    pa.load_marks = lambda: {"_last_verify": dt.datetime.now(dt.timezone.utc).isoformat()}
    pa.save_marks = lambda m: None
    pa.disk_report = lambda: None
    saved_argv, saved_local = sys.argv, pa.LOCAL
    sys.argv = ["pull_archive.py", "--auto"]
    pa.LOCAL = tempfile.mkdtemp()
    try:
        pa.auto_should_skip = lambda m, n: "pulled recently"
        pa.dark_wake_skip = lambda c: None
        with redirect_stdout(io.StringIO()):
            pa.main()
        check("pull_archive --auto that skips holds no assertion", held_calls == [], str(held_calls))
        pa.auto_should_skip = lambda m, n: None
        pa.wake_capabilities = lambda: None
        with redirect_stdout(io.StringIO()):
            pa.main()
        check("pull_archive --auto that pulls holds one", held_calls == ["hold"], str(held_calls))
    finally:
        sys.argv, pa.LOCAL = saved_argv, saved_local
        for k, v in saved.items():
            setattr(pa, k, v)

    print("\n== 4. one weekly row per ISO week; scheduled runs skip, manual runs do not ==")
    conn = sqlite3.connect(":memory:")
    conn.execute("CREATE TABLE v2_progress (id INTEGER PRIMARY KEY, counted_at TEXT)")
    conn.execute("INSERT INTO v2_progress (counted_at) VALUES ('2026-12-21T05:00:00+00:00')")
    U = dt.timezone.utc
    check("no row this week (Dec 28 is the next week) -> None",
          v2.week_already_counted(conn, dt.datetime(2026, 12, 28, 4, 30, tzinfo=U)) is None)
    check("row earlier in the same ISO week -> returned",
          v2.week_already_counted(conn, dt.datetime(2026, 12, 27, 23, 0, tzinfo=U))
          == "2026-12-21T05:00:00+00:00")
    check("year boundary: Dec 31 2026 and Jan 1 2027 share ISO week 53",
          v2.week_key(dt.datetime(2026, 12, 31, tzinfo=U)) == v2.week_key(dt.datetime(2027, 1, 1, tzinfo=U)))
    check("--scheduled flag -> scheduled", v2.is_scheduled(True, {}))
    check("launchd label in XPC_SERVICE_NAME -> scheduled",
          v2.is_scheduled(False, {"XPC_SERVICE_NAME": v2.LAUNCHD_LABEL}))
    check("a terminal (XPC_SERVICE_NAME=0) -> manual", not v2.is_scheduled(False, {"XPC_SERVICE_NAME": "0"}))
    check("nothing set -> manual", not v2.is_scheduled(False, {}))

    print("\n== 5. snapshot provenance: max article id and age ==")
    tmp = os.path.join(tempfile.mkdtemp(), "s.db")
    c = sqlite3.connect(tmp)
    c.execute("CREATE TABLE articles (id INTEGER PRIMARY KEY, fetched_at TEXT)")
    c.executemany("INSERT INTO articles VALUES (?,?)",
                  [(7, "2026-12-20T00:00:00+00:00"), (9, "2026-12-21T12:00:00+00:00")])
    c.commit()
    c.close()
    info = v2.snapshot_info(tmp, dt.datetime(2026, 12, 28, 12, 0, tzinfo=U))
    check("max id and 7.0-day age reported",
          info["max_article_id"] == 9 and info["archive_age_days"] == 7.0, str(info))

    print("\n== 6. v2_progress.main wiring (stubs: no rebuild, no caffeinate, no push) ==")
    mc = sqlite3.connect(":memory:")
    mc.row_factory = sqlite3.Row
    mc.execute("CREATE TABLE v2_progress (id INTEGER PRIMARY KEY, counted_at TEXT)")
    mc.execute("INSERT INTO v2_progress (counted_at) VALUES (?)",
               (dt.datetime.now(dt.timezone.utc).isoformat(timespec="seconds"),))
    log = []
    v2.esdb = type("E", (), {"connect": staticmethod(lambda *a, **k: mc),
                             "migrate": staticmethod(lambda c: None)})
    fake_pa = type("P", (), {"hold_awake": staticmethod(lambda *a, **k: log.append("hold"))})
    v2._load_puller = lambda: fake_pa

    def stub_rebuild():
        log.append("rebuild")
        raise RuntimeError("stop here")
    v2.rebuild = stub_rebuild
    saved_argv = sys.argv
    try:
        sys.argv = ["v2_progress.py", "--scheduled", "--no-push"]
        with redirect_stdout(io.StringIO()) as out:
            rc = v2.main()
        check("scheduled run, week already counted -> exit 0, no rebuild, no assertion",
              rc == 0 and log == [] and "already has a v2_progress row" in out.getvalue(), str(log))
        sys.argv = ["v2_progress.py", "--no-push"]
        try:
            with redirect_stdout(io.StringIO()):
                v2.main()
        except RuntimeError:
            pass
        check("manual run, same week -> proceeds to rebuild, holding the Mac awake first",
              log == ["hold", "rebuild"], str(log))
    finally:
        sys.argv = saved_argv

    print(f"\n{len(PASS)} passed, {len(FAIL)} failed")
    return _skip.exit_code(FAIL)


if __name__ == "__main__":
    sys.exit(_summary.run(main, PASS, FAIL))
