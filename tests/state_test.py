"""State-detector contract, including one KNOWN OPEN BUG kept deliberately red.

The event state machine has never been evaluated. Event 309 produced the first concrete
evidence that it fires on the wrong article, and that evidence was only visible because of
an over-merge which has since been fixed -- so fixing the merge HIDES this bug rather than
resolving it. The article is therefore pinned here as a standing case.
"""
from __future__ import annotations

import json
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from newsfeed import config                                    # noqa: E402
from newsfeed.eventlink import EventLinker                     # noqa: E402
from tests import _skip                                         # noqa: E402
from tests import _summary

PASS: list[str] = []
FAIL: list[str] = []
OPEN_BUGS: list[str] = []


def check(label: str, ok: bool) -> None:
    (PASS if ok else FAIL).append(label)
    print(f"  [{'PASS' if ok else 'FAIL'}] {label}")


def check_known_bug(label: str, ok: bool, note: str) -> None:
    """A case that SHOULD hold but does not yet. Reported separately so it stays visible."""
    if ok:
        PASS.append(label)
        print(f"  [PASS] {label}  (known bug appears fixed -- promote this to check())")
    else:
        OPEN_BUGS.append(f"{label} -- {note}")
        print(f"  [OPEN BUG] {label}")
        print(f"             {note}")


class _DetectorOnly(EventLinker):
    """detect_state() needs only the configured rules and the state order, not a database."""

    def __init__(self, cfg):
        import re
        self.cfg = cfg
        states = list(cfg.get("event_states.states"))
        rules = cfg.get("event_states.rules")
        self.state_rules = {
            s: tuple(re.compile(p, re.I) for p in rules.get(s, ())) for s in states}
        self.state_vetoes = {
            st: tuple(re.compile(p, re.I) for p in ps)
            for st, ps in (cfg.get("event_states.vetoes") or {}).items()}
        self.initial_state = states[0]


def main() -> int:
    cfg = config.load()
    det = _DetectorOnly(cfg)

    print("== the detector finds the states it should ==")
    check("an explicit amendment notification is 'amended'",
          det.detect_state("RBI issues amendment to the Cash Reserve Ratio directions") == "amended")
    check("a plain report is not 'amended'",
          det.detect_state("Company reports quarterly profit of 120 crore") != "amended")

    if not _skip.have("eval/state_wrong_article_309.json", "eval/revised_blind_sample.json",
                      "eval/revised_labels.json"):
        _skip.skip("pinned wrong-article case, graded 'revised' sample, falsifiability",
                   "eval/ is local-only")
    else:
        print("\n== the wrong-article case that was tracked as an open bug, now fixed ==")
        # Was [OPEN BUG]: the `amended` rule was the bare keyword `\brevised\b`, which matched
        # "a government directive to implement a revised incentive PLI scheme" -- an adjective
        # describing what a bank strike was about. Graded blind at 18/33 = 55% precision, then
        # replaced with construction-specific patterns plus document-level vetoes. Promoted from
        # check_known_bug() to a permanent assertion once it passed.
        pinned = json.loads(Path("eval/state_wrong_article_309.json").read_text())
        text = f"{pinned['title']} {pinned['summary'] or ''}"
        got = det.detect_state(text)
        check(
            f"article {pinned['article_id']} must NOT produce an 'amended' transition",
            got != "amended")
        _unused = (
            "The `amended` rule was the bare keyword pattern "
            r"'\b(amend(ed|ment)|revised|modified|extended till|deadline extended)\b'. It matched "
            "'revised' inside \"a government directive to implement a revised incentive PLI "
            "scheme\" -- an adjective describing what the strike is ABOUT, not an announcement "
            "that anything was amended. `revised` drives 33 of 112 amended transitions (29%) and "
            "some of those are genuine, so the fix is a graded rule redesign, not deleting the "
            f"keyword. Detector returned {got!r}.")

        print("\n== the graded 'revised' sample: 33 blind-labelled cases ==")
        cases = {c["case_id"]: c for c in
                 json.loads(Path("eval/revised_blind_sample.json").read_text())}
        labels = {x["case_id"]: x for x in
                  json.loads(Path("eval/revised_labels.json").read_text())}
        tp = fp = fn = tn = 0
        for cid, lab in labels.items():
            want = lab["label"] == "AMENDED"
            got_amended = det.detect_state(cases[cid]["excerpt"]) == "amended"
            if want and got_amended:
                tp += 1
            elif want:
                fn += 1
            elif got_amended:
                fp += 1
            else:
                tn += 1
        check(f"no false 'amended' on the graded sample (FP={fp})", fp == 0)
        check(f"recall on the graded sample is at least 0.85 (TP={tp} FN={fn})",
              tp / max(tp + fn, 1) >= 0.85)

        print("\n== FALSIFIABILITY: restore the bare keyword and confirm this goes red ==")
        import re as _re
        saved = det.state_rules["amended"]
        det.state_rules["amended"] = [_re.compile(
            r"\b(amend(ed|ment)|revised|modified|extended till|deadline extended)\b", _re.I)]
        saved_v = det.state_vetoes.get("amended", ())
        det.state_vetoes["amended"] = ()
        # detect_state() compiles the rules into per-state tables on first use and keeps them, so a
        # rule changed after that is invisible until the tables are rebuilt. Without this rebuild
        # the break-it silently tested the FIXED rule and read 0 false positives (after 1d6ec10).
        det._build_state_tables()
        bare_fp = sum(1 for cid, lab in labels.items()
                      if lab["label"] != "AMENDED"
                      and det.detect_state(cases[cid]["excerpt"]) == "amended")
        det.state_rules["amended"] = saved
        det.state_vetoes["amended"] = saved_v
        det._build_state_tables()
        restored_fp = sum(1 for cid, lab in labels.items()
                          if lab["label"] != "AMENDED"
                          and det.detect_state(cases[cid]["excerpt"]) == "amended")
        check(f"the bare keyword reintroduces false positives ({bare_fp} of 15), "
              "so this suite can fail", bare_fp > 0)
        check(f"and the restored rule has none again ({restored_fp})", restored_fp == 0)

    print(f"\n{len(PASS)} passed, {len(FAIL)} failed, {len(_skip.SKIPPED)} skipped, "
          f"{len(OPEN_BUGS)} known open bug(s)")
    if FAIL:
        print("failed: " + ", ".join(FAIL))
    if OPEN_BUGS:
        print("KNOWN OPEN BUGS (tracked, not yet fixed):")
        for b in OPEN_BUGS:
            print(f"  - {b.split(' -- ')[0]}")
    # Known bugs do not fail the build; unexpected failures do.
    return _skip.exit_code(FAIL)


if __name__ == "__main__":
    sys.exit(_summary.run(main, PASS, FAIL))
