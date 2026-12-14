"""Rare high-specificity tokens: the operationalisation of "narrative continuity".

Two stories about one real-world occurrence often share almost no wording — a rumour and
the eventual gazette notification are written differently — but they tend to share rare
identifiers: a notification number, a scheme name, a quantity with units, a docket
reference. Those are what carries identity across weeks, where text similarity carries it
across hours.

Correction from Checkpoint 1 that governs the whole design: anchors appear at the OFFICIAL
stage and are absent at the RUMOUR stage. Scoring their absence as evidence of non-match
would fail the rumour->official link specifically, biasing every recorded t0 late in the
same direction. So absence is recorded, never penalised; the scoring in eventlink.py only
weights anchors when both sides have them.
"""

from __future__ import annotations

import re
import sqlite3

from . import normalize
from .db import utcnow

VERSION = "anchors-1"

# Ordered: the first pattern to claim a span wins, so "RC No. 9101 of 2026" is a docket
# rather than a bare quantity.
PATTERNS: list[tuple[str, re.Pattern]] = [
    ("circular_no", re.compile(
        r"\b(?:RBI|SEBI|DGFT|CBDT|CBIC)[/\s-]{0,2}(?:[A-Z0-9./-]{4,40})\b")),
    ("notification_no", re.compile(
        r"\b(?:notification|gazette)\s+no\.?\s*([A-Z0-9./()-]{2,30})\b", re.I)),
    ("notification_no", re.compile(r"\bS\.?O\.?\s*\d{2,6}\s*\(\s*E\s*\)", re.I)),
    ("docket", re.compile(
        r"\b(?:RC|WTM|Appeal|Case|Petition|Order)\s+No\.?\s*([A-Z0-9./-]{2,30})", re.I)),
    ("date_ref", re.compile(
        r"\b(?:ESY|FY|CY|AY)\s?\d{2,4}(?:-\d{2,4})?\b", re.I)),
    ("date_ref", re.compile(
        r"\bwith effect from\s+(\d{1,2}\s+\w{3,9}\s+\d{4})", re.I)),
    ("quantity", re.compile(
        r"(?:₹|Rs\.?)\s?[\d,]+(?:\.\d+)?\s*(?:crore|lakh|billion|million|bn|mn)(?!\w)", re.I)),
    ("quantity", re.compile(r"\b\d{1,4}(?:\.\d+)?\s*(?:MW|GW|MMT|MT|TMT|bcm|bpd|tonnes?)\b", re.I)),
    ("quantity", re.compile(r"\b\d{1,3}(?:\.\d+)?\s?(?:%|per cent|percent)(?!\w)", re.I)),
    ("quantity", re.compile(r"\b\d{1,4}\s?(?:bps|basis points)\b", re.I)),
]

# Single-digit percentages are daily price moves and carry no identity ("up 2%").
# Larger ones usually are the identifier -- the ethanol blending target is 25%, a GST
# slab is 18% -- so the filter is deliberately narrow.
_GENERIC_QUANTITY = re.compile(r"^\d(\.\d)?\s?(%|per cent|percent)$", re.I)


def _norm_anchor(raw: str) -> str:
    """Normalise while KEEPING the unit.

    Plain normalisation strips punctuation, so "25%" and "25 bps" both collapse to "25"
    and stop being distinguishable -- which destroys exactly the property that makes a
    quantity an identifier. Units are spelled out before normalising.
    """
    text = raw.replace("%", " pct ")
    text = re.sub(r"(?:₹|\bRs\.?)", " inr ", text, flags=re.I)
    text = re.sub(r"\bper cent\b|\bpercent\b", " pct ", text, flags=re.I)
    return normalize.normalize_text(text)


def extract(title: str, summary: str | None = None,
            body: str | None = None) -> list[tuple[str, str, str]]:
    """Return (anchor_type, normalised, raw) triples, deduplicated and sorted."""
    text = " ".join(filter(None, (title, summary, body)))
    if not text:
        return []

    found: dict[tuple[str, str], str] = {}
    claimed: list[tuple[int, int]] = []
    for anchor_type, pattern in PATTERNS:
        for match in pattern.finditer(text):
            span = match.span()
            if any(span[0] < end and start < span[1] for start, end in claimed):
                continue                       # a more specific pattern already took it
            raw = match.group(0).strip()
            norm = _norm_anchor(raw)
            if not norm or len(norm) < 2:
                continue
            if anchor_type == "quantity" and _GENERIC_QUANTITY.match(raw.strip()):
                continue                       # "up 2%" is not an identifier
            claimed.append(span)
            found[(anchor_type, norm)] = raw
    return sorted((t, n, raw) for (t, n), raw in found.items())


def reprocess(conn: sqlite3.Connection, cfg) -> dict:
    """Extract anchors for every article from stored text. No network."""
    extractor = cfg.get("documents.extractor_version")
    articles = anchors = 0
    for row in conn.execute(
        "SELECT a.id, a.title_raw, a.summary_raw, b.body_text FROM articles a "
        "LEFT JOIN article_body_text b ON b.article_id=a.id AND b.extractor_version=? "
        "WHERE a.revision_of IS NULL ORDER BY a.id", (extractor,)
    ).fetchall():
        found = extract(row["title_raw"], row["summary_raw"], row["body_text"])
        if not found:
            continue
        articles += 1
        for anchor_type, norm, raw in found:
            conn.execute(
                "INSERT OR IGNORE INTO article_anchors(article_id,anchor_type,anchor_norm,"
                "anchor_raw,extractor_version) VALUES (?,?,?,?,?)",
                (row["id"], anchor_type, norm, raw[:200], VERSION))
            anchors += 1
    return {"extractor_version": VERSION, "articles_with_anchors": articles,
            "anchors_written": anchors, "at": utcnow()}
