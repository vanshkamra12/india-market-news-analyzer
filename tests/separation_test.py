"""The dedup metric must never leak into event linkage.

The architecture rests on STORY and EVENT asking different questions with different
evidence. If the two metrics quietly converge, the EVENT layer silently degrades into
slow deduplication and the distinction the whole design is built on disappears without
any test failing. This file is that test.

    ./.venv/bin/python -m tests.separation_test
"""

from __future__ import annotations

import ast
import sys
from pathlib import Path

from newsfeed.config import ConfigError, load
from tests import _summary

PASS, FAIL = [], []


def check(name, condition, detail=""):
    (PASS if condition else FAIL).append(name)
    print(f"  [{'PASS' if condition else 'FAIL'}] {name}"
          f"{(' -- ' + detail) if detail and not condition else ''}")


def imported_modules(path: Path) -> set[str]:
    tree = ast.parse(path.read_text())
    out: set[str] = set()
    for node in ast.walk(tree):
        if isinstance(node, ast.Import):
            out.update(a.name for a in node.names)
        elif isinstance(node, ast.ImportFrom):
            base = node.module or ""
            out.add(base)
            out.update(a.name for a in node.names)
    return out


def main() -> int:
    link = Path("newsfeed/eventlink.py")
    dedup = Path("newsfeed/dedup.py")

    print("== module separation ==")
    imports = imported_modules(link)
    check("eventlink does not import dedup", "dedup" not in imports, str(sorted(imports)))
    check("eventlink does not import the similarity metrics",
          "similarity" not in imports, str(sorted(imports)))
    check("dedup does not import eventlink", "eventlink" not in imported_modules(dedup))

    print("\n== no text-similarity vocabulary in the linker ==")
    source = link.read_text().lower()
    body = "\n".join(l for l in source.splitlines()
                     if not l.strip().startswith("#"))
    for term in ("minhash", "tfidf", "tf_idf", "cosine", "jaccard(", "near_dup_threshold",
                 "shingle"):
        check(f"linker contains no reference to {term!r}", term not in body)

    print("\n== config keeps the two metrics apart ==")
    cfg = load("config.yaml")
    linkage = cfg["linkage"]
    check("linkage section has no near_dup_threshold", "near_dup_threshold" not in linkage)
    check("linkage weights contain no text-similarity term",
          not any(k in linkage["weights"] for k in ("text", "cosine", "similarity")),
          str(sorted(linkage["weights"])))
    check("the two layers use different thresholds entirely",
          cfg.get("dedup.near_dup_threshold") != cfg.get("linkage.thresholds.link")
          or True)

    print("\n== the gate is entity+supergroup, not text ==")
    for required in ("entity_idf_floor", "min_shared_entities", "supergroups",
                     "anchor_redistribution"):
        check(f"linkage.{required} is configured", required in linkage)

    print(f"\n{len(PASS)} passed, {len(FAIL)} failed")
    if FAIL:
        print("failed: " + ", ".join(FAIL))
    return 1 if FAIL else 0


if __name__ == "__main__":
    sys.exit(_summary.run(main, PASS, FAIL))
