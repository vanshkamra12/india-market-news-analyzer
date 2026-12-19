"""A suite's last line must be honest when the suite crashes.

Every suite ends `print(f"{len(PASS)} passed, {len(FAIL)} failed")`. If a section raises, that line
is never reached: the process exits 1 with a traceback and no summary, and anyone reading the last
summary-looking line sees whatever came before (L114: a crashed archive_test was read as clean).

    sys.exit(_summary.run(main, PASS, FAIL))

On an exception the traceback is printed, the crash is recorded as a failure, and the summary says
CRASHED with a nonzero failed count and that the remaining checks did not run. SystemExit and
KeyboardInterrupt pass through untouched: an explicit exit code (77 for a data skip) is the suite's
own verdict, and ^C is not a test result.
"""
from __future__ import annotations

import sys
import traceback
from typing import Callable


def run(main: Callable[[], int], passed: list, failed: list) -> int:
    try:
        return main()
    except Exception as exc:
        sys.stdout.flush()
        traceback.print_exc()
        sys.stderr.flush()
        failed.append(f"CRASHED: {type(exc).__name__}")
        print(f"\n{len(passed)} passed, {len(failed)} failed -- CRASHED: {type(exc).__name__}: {exc} "
              f"(the checks after the crash did not run)", flush=True)
        return 1
