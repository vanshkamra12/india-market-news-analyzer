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

    print(f"\n{len(PASS)} passed, {len(FAIL)} failed")
    return _skip.exit_code(FAIL)


if __name__ == "__main__":
    sys.exit(_summary.run(main, PASS, FAIL))
