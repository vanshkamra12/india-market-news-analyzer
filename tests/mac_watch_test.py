"""mac_watch's stale-archive alarm fires, holds without repeating, and clears (L115).

    ./.venv/bin/python -m tests.mac_watch_test

Drives the real mac_watch.main() -- its edge-triggered push loop and state file -- with the VM probe,
the host check and alerts.push replaced, so nothing is sent and no VM is needed. The archive marker
is a temp marks.json whose `_last_pull_ok` is faked old and fresh.
"""
from __future__ import annotations

import contextlib
import datetime as dt
import importlib.util
import io
import json
import sys
import tempfile
import types
from pathlib import Path

from tests import _summary

PASS: list[str] = []
FAIL: list[str] = []
ROOT = Path(__file__).resolve().parents[1]


def check(name: str, cond: bool, detail: str = "") -> None:
    (PASS if cond else FAIL).append(name)
    print(f"  [{'PASS' if cond else 'FAIL'}] {name}" + (f"  -- {detail}" if detail else ""))


def load_watch():
    spec = importlib.util.spec_from_file_location("mac_watch", ROOT / "scripts" / "mac_watch.py")
    mw = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mw)
    return mw


def main() -> int:
    mw = load_watch()
    tmp = Path(tempfile.mkdtemp(prefix="nf-macwatch-"))
    marks = tmp / "marks.json"
    pushes: list[tuple[str, str, str]] = []
    mw.STATE = str(tmp / "state.json")
    mw.ARCHIVE_MARKS = str(marks)
    mw.vm_target.require = lambda h, k: None
    mw.probe = lambda: (True, 30.0, "last clean poll 0.5 min ago")
    mw.alerts.push = lambda title, text, prio, tag: pushes.append((title, text, prio)) or 1
    # Hermetic: the real disk is not this test's business (on 2026-12-19 it was at 96%, which made
    # mac_disk push here and failed two checks for a reason unrelated to the archive alarm).
    half = types.SimpleNamespace(total=100, used=50, free=50)
    mw.shutil = types.SimpleNamespace(disk_usage=lambda path: half)

    def pulled(hours_ago: float | None) -> None:
        if hours_ago is None:
            marks.unlink(missing_ok=True)
            return
        t = dt.datetime.now(dt.timezone.utc) - dt.timedelta(hours=hours_ago)
        marks.write_text(json.dumps({"articles": 1, "_last_pull_ok": t.isoformat(timespec="seconds")}))

    def run() -> list[tuple[str, str, str]]:
        before = len(pushes)
        with contextlib.redirect_stdout(io.StringIO()):
            rc = mw.main()
        assert rc == 0
        return pushes[before:]

    def stale_state() -> bool:
        return json.loads(Path(mw.STATE).read_text())["archive_stale"]["firing"]

    print("\n== 1. the threshold, on archive_check directly ==")
    now = dt.datetime.now(dt.timezone.utc)
    for h, want in ((26.9, False), (47.9, False), (48.1, True), (111.3, True)):
        pulled(h)
        firing, text = mw.archive_check(str(marks), now)
        check(f"last pull {h} h ago -> {'FIRING' if want else 'ok'}", firing is want, text)
    marks.write_text('{"articles": 1}')
    check("no _last_pull_ok recorded -> FIRING", mw.archive_check(str(marks), now)[0] is True,
          mw.archive_check(str(marks), now)[1])
    marks.write_text("{not json")
    check("unreadable marks.json -> FIRING", mw.archive_check(str(marks), now)[0] is True)
    marks.write_text(json.dumps({"_last_pull_ok": "2026-12-18T09:00:46"}))
    check("a naive timestamp is read as UTC, not a crash",
          mw.archive_check(str(marks), dt.datetime(2026, 12, 19, 9, 0, 46, tzinfo=dt.timezone.utc))
          == (False, "archive fresh: last successful pull 24.0 h ago (2026-12-18T09:00:46)"))

    print("\n== 2. end to end through main(): fires once, holds, clears ==")
    pulled(26.9)
    got = run()
    check("fresh archive: nothing pushed", got == [], str(got))
    pulled(60)                              # the faked old timestamp
    got = run()
    check("stale archive: exactly one push", len(got) == 1, str(got))
    check("it is the ARCHIVE_STALE alarm, urgent, with the age in it",
          bool(got) and got[0][0] == "newsfeed ARCHIVE_STALE (seen from the Mac)"
          and got[0][2] == "urgent" and "60 h ago" in got[0][1], str(got))
    check("state file records it firing", stale_state() is True)
    got = run()
    check("still stale on the next run: no repeat", got == [], str(got))
    pulled(0.1)                              # a pull succeeds
    got = run()
    check("pull succeeds: exactly one RECOVERED notice",
          len(got) == 1 and got[0][0] == "newsfeed archive_stale RECOVERED (seen from the Mac)"
          and got[0][2] == "default" and "archive fresh" in got[0][1], str(got))
    check("state file records it cleared", stale_state() is False)
    got = run()
    check("fresh again: nothing pushed", got == [], str(got))
    pulled(None)
    got = run()
    check("marks.json disappears: fires", len(got) == 1 and "no successful archive pull" in got[0][1],
          str(got))
    check("the other checks did not push during any of this",
          all("ARCHIVE" in t.upper() for t, _, _ in pushes), str([t for t, _, _ in pushes]))

    print("\n== 3. a push that FAILS is retried next run, not recorded as told ==")
    pulled(0.1)
    run()                                    # settle: fresh and delivered
    fail = [1]

    def flaky(title, text, prio, tag):
        pushes.append((title, text, prio))
        if fail[0]:
            fail[0] -= 1
            return False
        return True

    mw.alerts.push = flaky
    pulled(60)
    got = run()
    check("stale, push FAILED: one attempt", len(got) == 1, str(got))
    check("...and the state still says not told", stale_state() is False)
    got = run()
    check("next run retries the same ARCHIVE_STALE notice",
          len(got) == 1 and "ARCHIVE_STALE" in got[0][0], str(got))
    check("delivered: now recorded as firing", stale_state() is True)
    got = run()
    check("delivered and still stale: no further push", got == [], str(got))
    fail[0] = 1
    pulled(0.1)
    run()
    check("recovered, RECOVERED push FAILED: still recorded as firing", stale_state() is True)
    got = run()
    check("the RECOVERED notice is retried and delivered",
          len(got) == 1 and "RECOVERED" in got[0][0] and stale_state() is False, str(got))

    print(f"\n{len(PASS)} passed, {len(FAIL)} failed")
    return 1 if FAIL else 0


if __name__ == "__main__":
    sys.exit(_summary.run(main, PASS, FAIL))
