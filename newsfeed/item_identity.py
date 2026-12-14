"""Content identity for feed items that carry none of their own.

A rule maps a parsed feed entry to (item_key, content_sig), or None when the entry does not have the
shape the rule was written for. Rules are versioned: changing what a rule extracts is a new version,
and old article_item_keys rows keep the version that produced them.

Nothing here touches fetch_identity, which stays a plain hash of stored bytes (migration 034).
"""

from __future__ import annotations

import json
import re
from typing import Any, Callable

from .determinism import sha256_text

# Fields a feed regenerates without the item changing. Excluded from content_sig only.
_VOLATILE = ("published", "published_parsed", "updated", "updated_parsed")

_NSE_TITLE = re.compile(r"^(?P<company>.+?) - Ex-Date: (?P<ex>\d{2}-[A-Za-z]{3}-\d{4})$")


def _fields(summary: str) -> dict[str, str]:
    out: dict[str, str] = {}
    for part in summary.split("|"):
        if ":" in part:
            k, v = part.split(":", 1)
            out[k.strip().upper()] = v.strip()
    return out


def nse_corporate_action(entry: dict[str, Any]) -> str | None:
    """Company + series + purpose + ex-date + record date.

    Measured on the 475 stored rows (L107): these collapse them to 55 items. FACE VALUE is left out
    on purpose -- after a split takes effect NSE rewrites it (5 -> 1) on the same action, which is
    an update to one item, not a second item.
    """
    m = _NSE_TITLE.match((entry.get("title") or "").strip())
    f = _fields(entry.get("summary") or "")
    if not m or not f.get("PURPOSE") or not f.get("RECORD DATE"):
        return None
    parts = (m["company"].strip(), f.get("SERIES", ""), f["PURPOSE"], m["ex"], f["RECORD DATE"])
    return "|".join(" ".join(p.split()).upper() for p in parts)


RULES: dict[str, tuple[str, Callable[[dict[str, Any]], str | None]]] = {
    "nse_corporate_action": ("nse-ca-1", nse_corporate_action),
}


def content_sig(entry: dict[str, Any]) -> str:
    stable = {k: v for k, v in entry.items() if k not in _VOLATILE}
    return sha256_text(json.dumps(stable, sort_keys=True, ensure_ascii=False, default=str))


def identify(rule: str, entry: dict[str, Any]) -> tuple[str, str, str] | None:
    """(rule_version, item_key, content_sig), or None if the entry does not fit the rule."""
    version, fn = RULES[rule]
    key = fn(entry)
    if key is None:
        return None
    return version, sha256_text(key), content_sig(entry)
