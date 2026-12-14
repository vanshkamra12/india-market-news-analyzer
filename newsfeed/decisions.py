"""Human verdicts on article pairs, and the contamination guard that protects the eval set.

A decision the linker consumes becomes an input to the system. If that pair is also one of the
blind evaluation pairs, the EVENT grade stops measuring the linker and starts measuring answers we
handed it -- and because blind labels are non-renewable, the damage would not be repairable by
re-labelling. So a decision on an eval pair is REFUSED, not warned about.
"""
from __future__ import annotations

import json
import os
import sqlite3

from .db import utcnow

EVAL_KEYS = ("eval/pairs_key_v2.json",)


class EvalKeyMissing(RuntimeError):
    """Raised when no blind eval key can be read, so contamination cannot be ruled out."""


def eval_pairs(root: str = ".") -> set[tuple[int, int]]:
    """Every (a, b) article pair appearing in a blind eval key, canonically ordered.

    Fails CLOSED. The first version skipped a key file it could not find, so running anywhere
    without eval/ -- the Oracle VM, a restored snapshot, a scratch checkout -- returned an empty
    set and accepted every decision, with the guard reporting nothing. A protection that quietly
    switches itself off when its evidence is absent is worse than none, because it is still
    believed. Blind labels cannot be regenerated, so the only safe default is to refuse to decide.
    """
    pairs: set[tuple[int, int]] = set()
    found: list[str] = []
    for rel in EVAL_KEYS:
        path = os.path.join(root, rel)
        if not os.path.exists(path):
            continue
        found.append(rel)
        with open(path) as fh:
            blob = json.load(fh)
        for entry in (blob.get("pairs") or {}).values():
            a, b = entry.get("a"), entry.get("b")
            if a and b:
                pairs.add((min(a, b), max(a, b)))
    if not found:
        raise EvalKeyMissing(
            "no blind eval key found under " + os.path.abspath(root) + " (looked for "
            + ", ".join(EVAL_KEYS) + "). Contamination cannot be ruled out, so no decision is "
            "recorded. Run this where eval/ is present -- decisions belong on the analysis host, "
            "not the ingestion host.")
    if not pairs:
        raise EvalKeyMissing(
            f"{', '.join(found)} parsed but yielded no pairs. An empty eval set would make the "
            "contamination guard vacuous, so no decision is recorded.")
    return pairs


class ContaminationError(ValueError):
    """Raised when a decision would overlap the blind eval set."""


def record(conn: sqlite3.Connection, article_a: int, article_b: int, verdict: str,
           decided_by: str, note: str | None = None, root: str = ".") -> dict:
    """Store one verdict. Refuses eval pairs and self-pairs."""
    if verdict not in ("SAME_EVENT", "DIFFERENT"):
        raise ValueError(f"verdict must be SAME_EVENT or DIFFERENT, got {verdict!r}")
    if article_a == article_b:
        raise ValueError("a decision needs two different articles")
    a, b = min(article_a, article_b), max(article_a, article_b)

    if (a, b) in eval_pairs(root):
        raise ContaminationError(
            f"({a}, {b}) is a blind eval pair. Recording a verdict on it would make the EVENT "
            f"grade measure answers we supplied. Blind labels cannot be regenerated, so this is "
            f"refused rather than warned about.")

    conn.execute(
        "INSERT OR REPLACE INTO candidate_decisions"
        "(article_a,article_b,verdict,decided_by,decided_at,note) VALUES (?,?,?,?,?,?)",
        (a, b, verdict, decided_by, utcnow(), note))
    conn.commit()
    return {"article_a": a, "article_b": b, "verdict": verdict}


def load(conn: sqlite3.Connection) -> tuple[dict, dict]:
    """Return (must_link, cannot_link) as {(a, b): decision_id}."""
    must, cannot = {}, {}
    for row in conn.execute(
            "SELECT id, article_a, article_b, verdict FROM candidate_decisions"):
        key = (row[1], row[2])
        (must if row[3] == "SAME_EVENT" else cannot)[key] = row[0]
    return must, cannot
