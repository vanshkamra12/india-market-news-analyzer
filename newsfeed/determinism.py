"""Determinism helpers.

Acceptance criterion 8 requires a reprocess over stored raw payloads to reproduce
byte-identical derived output. Three things break that in practice and all three are
handled here rather than at each call site:

  1. MinHash permutation seeding -- the seed lives in config, never defaults to random.
  2. Iteration order of sets/dicts -- everything is sorted before it is hashed or stored.
  3. Float repr drift -- floats are formatted through one pinned format string.

Nothing in this module may read the clock, the environment, or PYTHONHASHSEED.
"""

from __future__ import annotations

import hashlib
import json
from typing import Any, Iterable

# Pinned float formatting. Changing this is a version bump for every scorer and tagger.
FLOAT_FORMAT = ".6f"


def fmt_float(value: float) -> str:
    """Format a float deterministically. -0.0 is normalised to 0.0."""
    if value == 0:
        value = 0.0
    return format(float(value), FLOAT_FORMAT)


def round_float(value: float) -> float:
    """Round to the pinned precision so stored REALs compare equal across runs."""
    return float(fmt_float(value))


def _canonical(obj: Any) -> Any:
    """Recursively convert to a canonical, order-stable structure."""
    if isinstance(obj, float):
        return fmt_float(obj)
    if isinstance(obj, dict):
        return {str(k): _canonical(obj[k]) for k in sorted(obj, key=str)}
    if isinstance(obj, (set, frozenset)):
        return [_canonical(v) for v in sorted(obj, key=str)]
    if isinstance(obj, (list, tuple)):
        return [_canonical(v) for v in obj]
    return obj


def stable_json(obj: Any) -> str:
    """JSON with sorted keys, no incidental whitespace, pinned float formatting."""
    return json.dumps(_canonical(obj), sort_keys=True, separators=(",", ":"), ensure_ascii=False)


def sorted_json(items: Iterable[Any]) -> str:
    """JSON array of items, sorted -- for storing matched-term lists in the derived tier."""
    return stable_json(sorted(items, key=str))


def sha256_text(text: str) -> str:
    return hashlib.sha256(text.encode("utf-8")).hexdigest()


def sha256_bytes(data: bytes) -> str:
    return hashlib.sha256(data).hexdigest()


def stable_hash(obj: Any) -> str:
    """Content hash of an arbitrary structure, stable across processes and runs."""
    return sha256_text(stable_json(obj))
