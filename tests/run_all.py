"""Run every test suite, each in its own process, and report PASS / FAIL / SKIP per suite.

    ./.venv/bin/python -m tests.run_all                  # fresh clone / CI: no data needed
    ./.venv/bin/python -m tests.run_all --require-data   # analysis host: a skip is a failure
    ./.venv/bin/python -m tests.run_all --only item_identity_test,config_test

Suites are discovered as tests/*_test.py, so a new suite cannot be forgotten here.
Exit codes per suite: 0 pass, 77 passed-but-skipped (data absent; see tests/_skip.py), else fail.

HEAVY: idempotency_test copies the corpus database four times. It belongs on the analysis host
against a snapshot, never on the ingestion VM. Without a database it skips.
"""
from __future__ import annotations

import argparse
import re
import subprocess
import sys
import time
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
SKIP_EXIT = 77


def honest_tail(out: list[str], returncode: int) -> str:
    """The suite's summary line, flagged when it contradicts the exit code.

    A suite that crashes before its summary has no " passed, " line, and the last one printed (or a
    traceback line) is not a verdict. A failing exit with a summary claiming no failures is the
    same lie from the other side. tests/_summary.py stops both inside a suite's main(); this catches
    what happens outside it -- a crash at import time, a suite that bypasses the guard.
    """
    tail = next((l.strip() for l in reversed(out) if " passed, " in l), None)
    if returncode in (0, SKIP_EXIT):
        return tail if tail is not None else (out[-1].strip() if out else "")
    if tail is None:
        return f"CRASHED: exit {returncode}, no summary line" + (f" -- {out[-1].strip()}" if out else "")
    if not re.search(r"\b[1-9]\d* failed|CRASHED", tail):
        return f"CRASHED: exit {returncode}, but the summary claims no failures -- {tail}"
    return tail


def main() -> int:
    ap = argparse.ArgumentParser()
    ap.add_argument("--require-data", action="store_true",
                    help="treat a skipped suite as a failure (the full suite must run here)")
    ap.add_argument("--only", default="", help="comma-separated suite names")
    a = ap.parse_args()

    suites = sorted(p.stem for p in (ROOT / "tests").glob("*_test.py"))
    if a.only:
        wanted = set(a.only.split(","))
        unknown = wanted - set(suites)
        if unknown:
            print(f"unknown suite(s): {', '.join(sorted(unknown))}")
            return 2
        suites = [s for s in suites if s in wanted]

    results = []
    for name in suites:
        t0 = time.monotonic()
        r = subprocess.run([sys.executable, "-m", f"tests.{name}"], cwd=ROOT,
                           capture_output=True, text=True)
        dt = time.monotonic() - t0
        out = (r.stdout + r.stderr).strip().splitlines()
        tail = honest_tail(out, r.returncode)
        status = {0: "PASS", SKIP_EXIT: "SKIP"}.get(r.returncode, "FAIL")
        results.append((name, status, r.returncode, dt, tail))
        print(f"{status:4}  {name:28} {dt:6.1f}s  {tail[:90]}", flush=True)
        if status == "FAIL":
            print("\n".join("      | " + l for l in out[-25:]))
        if status == "SKIP":
            for l in out:
                if "[SKIP]" in l:
                    print("      " + l.strip())

    n = {s: sum(1 for r in results if r[1] == s) for s in ("PASS", "SKIP", "FAIL")}
    print(f"\n{len(results)} suites: {n['PASS']} passed, {n['SKIP']} passed with skipped checks "
          f"(data not present), {n['FAIL']} failed")
    if n["FAIL"]:
        return 1
    if n["SKIP"] and a.require_data:
        print("--require-data: skips are failures here")
        return 1
    return 0


if __name__ == "__main__":
    sys.exit(main())
