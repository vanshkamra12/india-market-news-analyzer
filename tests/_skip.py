"""Explicit skips for checks whose data is not in the repository.

The corpus, the eval/ blind sets and the restored snapshots are local-only (copyright and
blindness; see README). A suite that needs them must SAY it did not run, never exit 0 having
checked nothing -- that is a zero reported as a pass. idempotency_test used to do exactly that.

Exit codes: 0 all checks ran and passed; 1 a check failed; 77 nothing failed but at least one
check was skipped for missing data. `tests/run_all.py --require-data` treats 77 as a failure,
which is how the analysis host proves the full suite still runs there.
"""
from __future__ import annotations

from pathlib import Path

SKIP_EXIT = 77
SKIPPED: list[str] = []


def have(*paths: str | Path) -> bool:
    return all(Path(p).exists() for p in paths)


def skip(label: str, reason: str) -> None:
    SKIPPED.append(label)
    print(f"  [SKIP] {label} -- {reason}")


def exit_code(failed: list) -> int:
    if failed:
        return 1
    return SKIP_EXIT if SKIPPED else 0
