"""A crashed suite must never read as clean (L115).

    ./.venv/bin/python -m tests.summary_test

Two layers: tests/_summary.run turns a crash inside main() into a summary saying CRASHED with a
nonzero failed count; run_all.honest_tail flags any failing exit whose summary is missing or claims
no failures (a crash at import time, a suite without the guard). Both are checked against real
subprocesses, since a crash's output ordering is part of what is being tested.
"""
from __future__ import annotations

import subprocess
import sys
import tempfile
from pathlib import Path

from tests import _summary
from tests.run_all import honest_tail

PASS: list[str] = []
FAIL: list[str] = []
ROOT = Path(__file__).resolve().parents[1]


def check(name: str, cond: bool, detail: str = "") -> None:
    (PASS if cond else FAIL).append(name)
    print(f"  [{'PASS' if cond else 'FAIL'}] {name}" + (f"  -- {detail}" if detail else ""))


SUITE = '''
import sys
from tests import _summary
PASS, FAIL = [], []
def main():
    PASS.append("a"); PASS.append("b")
    print("2 checks done")
    {body}
    print(f"\\n{{len(PASS)}} passed, {{len(FAIL)}} failed")
    return 1 if FAIL else 0
if __name__ == "__main__":
    sys.exit({runner})
'''


def run_fake(body: str, guarded: bool = True) -> tuple[int, list[str]]:
    runner = "_summary.run(main, PASS, FAIL)" if guarded else "main()"
    with tempfile.TemporaryDirectory() as d:
        f = Path(d) / "fake_suite.py"
        f.write_text(SUITE.format(body=body, runner=runner))
        r = subprocess.run([sys.executable, str(f)], cwd=ROOT, capture_output=True, text=True,
                           env={"PYTHONPATH": str(ROOT), "PATH": "/usr/bin:/bin"})
    return r.returncode, (r.stdout + r.stderr).strip().splitlines()


def main() -> int:
    print("\n== 1. the guard: a crash in main() is reported in the summary ==")
    rc, out = run_fake('raise TypeError("can only join an iterable")')
    last = next((l for l in reversed(out) if " passed, " in l), "")
    check("exit code 1", rc == 1, str(rc))
    check("summary line printed despite the crash", bool(last), last)
    check("summary says CRASHED and names the exception",
          "CRASHED: TypeError: can only join an iterable" in last, last)
    check("failed count is nonzero (2 passed, 1 failed)", last.startswith("2 passed, 1 failed"), last)
    check("the traceback is still shown", any(l.startswith("Traceback") for l in out))

    rc, out = run_fake("")
    check("a clean suite is unchanged: exit 0, '2 passed, 0 failed'",
          rc == 0 and out[-1] == "2 passed, 0 failed", f"{rc} {out[-1:]}")
    rc, out = run_fake("sys.exit(77)")
    check("an explicit exit code (77 = data skip) passes through, not called a crash",
          rc == 77 and not any("CRASHED" in l for l in out), f"{rc} {out[-1:]}")

    print("\n== 2. run_all: a failing exit never shows a clean summary ==")
    rc, out = run_fake('raise TypeError("x")', guarded=False)
    t = honest_tail(out, rc)
    check("unguarded crash (no summary line) -> CRASHED", rc == 1 and t.startswith("CRASHED: exit 1"), t)
    t = honest_tail(["9 passed, 0 failed", "Traceback (most recent call last):", "ValueError: y"], 1)
    check("exit 1 with a stale '0 failed' summary -> CRASHED", t.startswith("CRASHED: exit 1, but"), t)
    check("exit 1 with failures counted -> the summary as is",
          honest_tail(["7 passed, 2 failed"], 1) == "7 passed, 2 failed")
    check("exit 0 -> the summary as is", honest_tail(["x", "5 passed, 0 failed"], 0) == "5 passed, 0 failed")
    check("exit 77 -> the summary as is",
          honest_tail(["4 passed, 0 failed, 1 skipped"], 77) == "4 passed, 0 failed, 1 skipped")
    check("'10 failed' counts as failures (not matched as '0 failed')",
          honest_tail(["1 passed, 10 failed"], 1) == "1 passed, 10 failed")

    print(f"\n{len(PASS)} passed, {len(FAIL)} failed")
    return 1 if FAIL else 0


if __name__ == "__main__":
    sys.exit(_summary.run(main, PASS, FAIL))
