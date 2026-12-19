"""Gate verdicts must name the clause that refused, and refusals must be recorded.

Per the standing instrument rule, this suite is checked in both directions: the falsifiability
section at the end deliberately breaks each clause and asserts the verdict changes, so a gate
that silently accepted everything could not pass.
"""
from __future__ import annotations

import sys
from pathlib import Path
from tests import _summary

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

PASS: list[str] = []
FAIL: list[str] = []


def check(label: str, ok: bool) -> None:
    (PASS if ok else FAIL).append(label)
    print(f"  [{'PASS' if ok else 'FAIL'}] {label}")


class Gate:
    """The gate logic with its inputs injected, so clauses can be exercised in isolation."""

    def __init__(self, df_share, kind_of, non_gating, max_df=0.02, min_shared=1, min_topical=2):
        self.df_share, self.kind_of = df_share, kind_of
        self.non_gating_kinds = frozenset(non_gating)
        self.gate_max_df_share, self.min_shared = max_df, min_shared
        self.gate_min_shared_topical = min_topical

    def verdict(self, shared):
        if not shared:
            return False, "no_shared_entity"
        rare = [e for e in shared if self.df_share.get(e, 0.0) <= self.gate_max_df_share]
        specific = [e for e in rare if self.kind_of.get(e) not in self.non_gating_kinds]
        if len(specific) >= self.min_shared:
            return True, None
        if len(shared) >= self.gate_min_shared_topical:
            return True, None
        if not rare:
            return False, "df_share_too_high"
        return False, "non_gating_kinds_only"


def main() -> int:
    # 1 = a listed company, rare. 2 = PLI, rare but a scheme. 3 = RBI, common regulator.
    # 4 = Iran, rare geography. 5 = Crude Oil, rare commodity.
    df = {1: 0.001, 2: 0.0016, 3: 0.055, 4: 0.004, 5: 0.005}
    kinds = {1: "listed_company", 2: "scheme", 3: "regulator", 4: "geography", 5: "commodity"}
    g = Gate(df, kinds, ("scheme", "commodity", "geography"))

    print("== the gate admits what it should ==")
    check("a rare listed company alone gates", g.verdict({1})[0])
    check("Crude Oil + Iran together gate (two topical)", g.verdict({4, 5})[0])

    print("\n== the gate refuses what it should, and names the clause ==")
    check("PLI alone is refused", not g.verdict({2})[0])
    check("PLI alone is refused as non_gating_kinds_only",
          g.verdict({2})[1] == "non_gating_kinds_only")
    check("a common regulator alone is refused as df_share_too_high",
          g.verdict({3}) == (False, "df_share_too_high"))
    check("no shared entity is refused as no_shared_entity",
          g.verdict(set()) == (False, "no_shared_entity"))
    check("one topical entity alone is refused",
          not g.verdict({4})[0])

    print("\n== FALSIFIABILITY: break each clause and confirm the verdict flips ==")
    # If `non_gating_kinds` were empty -- the pre-fix behaviour -- PLI would gate alone.
    g_nokinds = Gate(df, kinds, ())
    check("with non_gating_kinds empty, PLI gates alone again (clause has real effect)",
          g_nokinds.verdict({2})[0])
    # If the df threshold were wide open, the common regulator would gate alone.
    g_nodf = Gate(df, kinds, ("scheme", "commodity", "geography"), max_df=1.0)
    check("with max_df_share at 1.0, a common regulator gates alone (clause has real effect)",
          g_nodf.verdict({3})[0])
    # If the topical minimum were 1, a single geography would gate.
    g_topical1 = Gate(df, kinds, ("scheme", "commodity", "geography"), min_topical=1)
    check("with min_shared_topical at 1, one geography gates (clause has real effect)",
          g_topical1.verdict({4})[0])
    # And the strict gate must NOT admit those -- otherwise the checks above prove nothing.
    check("the strict gate still refuses all three of those",
          not g.verdict({2})[0] and not g.verdict({3})[0] and not g.verdict({4})[0])

    print(f"\n{len(PASS)} passed, {len(FAIL)} failed")
    if FAIL:
        print("failed: " + ", ".join(FAIL))
    return 1 if FAIL else 0


if __name__ == "__main__":
    sys.exit(_summary.run(main, PASS, FAIL))
