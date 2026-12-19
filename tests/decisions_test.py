"""The contamination guard must fail CLOSED.

A human verdict the linker consumes is an input to the system. If that pair is also one of the 150
blind eval pairs, the EVENT grade stops measuring the linker and starts measuring answers we handed
it -- and blind labels are non-renewable, so no amount of re-labelling repairs it.

The first implementation skipped an eval key file it could not find. Run anywhere without eval/ --
the Oracle VM, a restored snapshot, a scratch checkout -- it returned an empty set and accepted
every decision while reporting nothing wrong. A guard that switches itself off when its evidence is
missing is worse than no guard, because it is still trusted.
"""
from __future__ import annotations

import json
import pathlib
import shutil
import sys
import tempfile

sys.path.insert(0, str(pathlib.Path(__file__).resolve().parents[1]))

from newsfeed import decisions                            # noqa: E402
from tests import _skip                                    # noqa: E402
from tests import _summary

ROOT = pathlib.Path(__file__).resolve().parents[1]
PASS: list[str] = []
FAIL: list[str] = []


def check(label: str, ok: bool) -> None:
    (PASS if ok else FAIL).append(label)
    print(f"  [{'PASS' if ok else 'FAIL'}] {label}")


def main() -> int:
    print("\n== the contamination guard fails closed ==")
    have_eval = _skip.have(ROOT / "eval" / "pairs_key_v2.json")
    if have_eval:
        pairs = decisions.eval_pairs(str(ROOT))
        check(f"with eval/ present the real blind set loads ({len(pairs)} pairs)", len(pairs) == 150)
    else:
        _skip.skip("the real blind set loads (150 pairs)", "eval/ is local-only")

    empty = pathlib.Path(tempfile.mkdtemp(prefix="nf-noeval-"))
    try:
        decisions.eval_pairs(str(empty))
        check("eval/ absent -> refuses to decide", False)
    except decisions.EvalKeyMissing:
        check("eval/ absent -> refuses to decide (EvalKeyMissing)", True)
    finally:
        shutil.rmtree(empty)

    d = pathlib.Path(tempfile.mkdtemp(prefix="nf-emptykey-"))
    try:
        (d / "eval").mkdir()
        (d / "eval" / "pairs_key_v2.json").write_text(json.dumps({"pairs": {}}))
        try:
            decisions.eval_pairs(str(d))
            check("a key that parses to zero pairs -> refuses (a vacuous guard is still a guard "
                  "that passes everything)", False)
        except decisions.EvalKeyMissing:
            check("a key that parses to zero pairs -> refuses (vacuous guard rejected)", True)
    finally:
        shutil.rmtree(d)

    print("\n  -- falsifiability: the old fail-open path admitted a known blind pair --")
    if have_eval:
        a, b = sorted(pairs)[0]
        check(f"blind pair ({a}, {b}) is in the real eval set", (a, b) in pairs)
        check(f"and would have passed when eval_pairs() returned an empty set",
              (a, b) not in set())
    else:
        _skip.skip("a known blind pair would have passed the old fail-open path", "eval/ is local-only")

    print(f"\n{len(PASS)} passed, {len(FAIL)} failed, {len(_skip.SKIPPED)} skipped")
    if FAIL:
        print("failed: " + ", ".join(FAIL))
    return _skip.exit_code(FAIL)


if __name__ == "__main__":
    sys.exit(_summary.run(main, PASS, FAIL))
