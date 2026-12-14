"""Multi-subject detection: articles that are not about one thing.

Two failures measured in the week-38 report share a single cause. The company-derived
sector tagger's largest failure class (14 of 34) was "Stocks to Watch" round-ups, where an
article naming six companies had each of their sectors asserted as a claim about the
article. And every one of the EVENT layer's five false positives was a daily currency
report -- "Rupee falls 28 paise", "Rupee falls 25 paise" -- merged across different days
into one event. A round-up is not six sector claims; a daily rate report is not a multi-day
event.

Both are the same object: an article whose subject is a list, a series, or a market
snapshot rather than a single occurrence. This module flags them deterministically -- regex
and counting, no inference -- and records why. Nothing is dropped: the flag is advisory and
its two consumers apply it differently.

Why title patterns and not just entity counts: the round-ups in the graded sample resolved
only two or three entities each, because most of the tickers they name are not in the
entity table at all. An entity-count ceiling alone therefore missed exactly the articles it
was introduced to catch -- `roundup_company_ceiling: 4` never fired on them. The headline
is the reliable signal, because a round-up announces itself in its title.
"""
from __future__ import annotations

import re
import sqlite3

from .db import utcnow

VERSION = "subject-1"

# Ordered: the first match wins, so the reported reason is the most specific one. Each
# pattern is anchored on vocabulary that names the SHAPE of the article, never its topic.
PATTERNS: tuple[tuple[str, str], ...] = (
    # Explicit round-ups and lists.
    ("stocks_to_watch", r"\bstocks?\s+(?:to\s+watch|in\s+focus|to\s+buy|to\s+sell|in\s+news)\b"
                        r"|\bstocks?\s+to\s+watch\b|\bwatchlist\b"),
    ("top_n_list",      r"\btop\s+\d+\b|\btop\s+(?:gainers|losers|picks|buys|performers)\b"
                        r"|\b\d+\s+stocks\b|\bgainers\s+and\s+losers\b"),
    # "Tata Group stocks", "PSU Bank stocks", "auto stocks" -- a sector basket, not a company.
    # Deliberately excludes a bare "IT stocks" because "IT" collides with ordinary prose and
    # the loose form pulled in single-subject analysis pieces ("Infosys derating: ...").
    ("basket_stocks",   r"\b(?:group|railway|defence|psu|bank|pharma|metal|auto|cement|sugar|"
                        r"realty|infra|fmcg)\s+stocks\b"),
    ("recommendation",  r"\b(?:buy|sell|accumulate)\b.*\b(?:target|recommends?)\b"
                        r"|\banalysts?\s+(?:recommend|say|suggest)\b|\bbrokerage\s+(?:calls?|radar)\b"),
    ("tech_query",      r"\btech(?:nical)?\s+(?:query|view|check|picks?)\b|\bf&o\s+cues\b"
                        r"|\bstocks?\s+radar\b|\btrade\s+setup\b"),
    # Recurring series: the same headline shape reissued every day or every few minutes.
    # These are single-subject but not single-EVENT, which is why they break event linkage.
    ("live_updates",    r"\bshare\s+price\s+live\s+updates?\b|\blive\s+updates?\b|\blive\s+blog\b"),
    ("market_wrap",     r"\b(?:closing|opening)\s+bell\b|\bmarket\s+wrap\b|\bsensex\s+today\b"
                        r"|\bmarket\s+live\b|\bstock\s+market\s+(?:live|closing)\b"),
    ("daily_rate",      r"\b(?:rupee|gold|silver|petrol|diesel|crude)\b.*"
                        r"\b(?:today|rates?|paise|prices?)\b"
                        r"|\b(?:gold|silver)\s*,\s*(?:gold|silver)\s+prices?\b"),
)

_COMPILED = tuple((name, re.compile(pat, re.I)) for name, pat in PATTERNS)


def classify(title: str, entity_count: int, ceiling: int) -> tuple[bool, str | None]:
    """Return (is_multi_subject, reason). Deterministic: regex and one integer comparison."""
    for name, rx in _COMPILED:
        if rx.search(title or ""):
            return True, name
    if entity_count > ceiling:
        return True, "entity_count"
    return False, None


def reprocess(conn: sqlite3.Connection, cfg) -> dict:
    """Recompute the flag for every article from stored text. Idempotent."""
    ceiling = int(cfg.get("entities.roundup_company_ceiling"))
    now = utcnow()
    counts: dict[str, int] = {}
    rows = conn.execute(
        """SELECT a.id, a.title_raw,
                  (SELECT COUNT(DISTINCT ae.entity_id) FROM article_entities ae
                    WHERE ae.article_id = a.id) AS n
             FROM articles a""").fetchall()
    conn.execute("DELETE FROM article_subjects")
    payload = []
    for row in rows:
        flag, reason = classify(row["title_raw"] or "", int(row["n"] or 0), ceiling)
        if flag:
            counts[reason] = counts.get(reason, 0) + 1
        payload.append((row["id"], 1 if flag else 0, reason, int(row["n"] or 0), VERSION, now))
    conn.executemany(
        "INSERT INTO article_subjects(article_id,multi_subject,reason,entity_count,"
        "tagger_version,created_at) VALUES (?,?,?,?,?,?)", payload)
    flagged = sum(counts.values())
    return {"subject_version": VERSION, "articles": len(rows), "flagged": flagged,
            "flagged_pct": round(100.0 * flagged / max(len(rows), 1), 2),
            "by_reason": dict(sorted(counts.items(), key=lambda kv: -kv[1]))}
