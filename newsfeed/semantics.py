"""Semantic identity: the derived, versioned view of an article's text.

Everything here is an output of a revisable algorithm, which is exactly why none of it
lives on the immutable article row. `articles.fetch_identity` answers "have I stored
these exact bytes before" and is algorithm-free; this module answers "is this the same
story" and is expected to change.

Changing the normaliser is therefore a reprocess, not a rebuild: article rows are
untouched and only (article_id, normaliser_version) rows are added.
"""

from __future__ import annotations

import sqlite3
import unicodedata

from . import normalize
from .db import utcnow

# Item 4: deterministic script detection. Devanagari and Latin ranges are enough to tell
# a Hindi PIB release from an English one, and nothing here needs a model.
_SCRIPTS = {
    "hi": (0x0900, 0x097F),      # Devanagari
    "bn": (0x0980, 0x09FF),      # Bengali
    "ta": (0x0B80, 0x0BFF),      # Tamil
    "te": (0x0C00, 0x0C7F),      # Telugu
    "gu": (0x0A80, 0x0AFF),      # Gujarati
    "kn": (0x0C80, 0x0CFF),      # Kannada
    "ml": (0x0D00, 0x0D7F),      # Malayalam
    "pa": (0x0A00, 0x0A7F),      # Gurmukhi
}


def detect_language(text: str) -> str:
    """Script-based language guess. Returns an ISO-ish code, or 'und' when unclear.

    This is script detection, not language identification: it cannot tell Hindi from
    Marathi (both Devanagari). That is sufficient for the job it has, which is making
    PIB's Hindi releases visible so story counts can be made language-aware.
    """
    counts: dict[str, int] = {}
    latin = 0
    for ch in text or "":
        if not unicodedata.category(ch).startswith("L"):
            continue
        code = ord(ch)
        if code < 0x0250:
            latin += 1
            continue
        for lang, (lo, hi) in _SCRIPTS.items():
            if lo <= code <= hi:
                counts[lang] = counts.get(lang, 0) + 1
                break

    total = latin + sum(counts.values())
    if total == 0:
        return "und"
    if counts:
        best = max(sorted(counts), key=lambda k: counts[k])
        if counts[best] / total >= 0.3:      # a minority of Indic script still decides it
            return best
    return "en" if latin / total >= 0.5 else "und"


def compute(title: str, summary: str | None, url: str, cfg) -> dict:
    """The full derived-identity record for one article."""
    stopwords = frozenset(cfg.get("dedup.stopwords"))
    canonical = normalize.canonical_url(url)
    return {
        "url_canonical": canonical,
        "url_hash": normalize.url_hash(canonical),
        "content_hash": normalize.content_hash(title, summary),
        "title_hash": normalize.title_hash(title, stopwords),
        "language": detect_language(f"{title} {summary or ''}"),
    }


def store(conn: sqlite3.Connection, article_id: int, title: str, summary: str | None,
          url: str, cfg) -> None:
    values = compute(title, summary, url, cfg)
    conn.execute(
        "INSERT OR IGNORE INTO article_semantics(article_id,normaliser_version,"
        "url_canonical,url_hash,content_hash,title_hash,language,created_at) "
        "VALUES (?,?,?,?,?,?,?,?)",
        (article_id, cfg.version_of("normalisation"), values["url_canonical"],
         values["url_hash"], values["content_hash"], values["title_hash"],
         values["language"], utcnow()),
    )


def reprocess(conn: sqlite3.Connection, cfg, *, verbose=None) -> dict:
    """Rebuild semantic identity for every article under the current normaliser.

    Reads only stored article text -- no network, no refetch. Article rows are not
    touched: this is the operation that makes a normaliser change safe.
    """
    version = cfg.version_of("normalisation")
    before_articles = conn.execute("SELECT COUNT(*) FROM articles").fetchone()[0]
    before_rows = conn.execute(
        "SELECT COUNT(*) FROM article_semantics WHERE normaliser_version=?", (version,)
    ).fetchone()[0]

    # `store()` writes with INSERT OR IGNORE, which is right on the INGEST path -- re-offering
    # an article already seen must be harmless. It is wrong here: a reprocess that cannot
    # correct an existing row at the current version is not a reprocess, and a wrong
    # `content_hash` or `title_hash` feeds straight into dedup. Clearing THIS version's rows
    # only leaves every superseded version intact, which is the whole point of keying
    # article_semantics by (article_id, normaliser_version) -- changing the normaliser stays a
    # reprocess, not a rebuild.
    #
    # Found by the idempotency instrument, which is the third stage this same bug family
    # appeared in after tagging and scoring.
    conn.execute("DELETE FROM article_semantics WHERE normaliser_version=?", (version,))

    written = 0
    for row in conn.execute(
        "SELECT id, title_raw, summary_raw, url FROM articles ORDER BY id"
    ).fetchall():
        store(conn, row["id"], row["title_raw"], row["summary_raw"], row["url"], cfg)
        written += 1

    after_articles = conn.execute("SELECT COUNT(*) FROM articles").fetchone()[0]
    after_rows = conn.execute(
        "SELECT COUNT(*) FROM article_semantics WHERE normaliser_version=?", (version,)
    ).fetchone()[0]
    return {
        "normaliser_version": version,
        "articles_before": before_articles,
        "articles_after": after_articles,
        "semantics_before": before_rows,
        "semantics_after": after_rows,
        "processed": written,
        "versions_present": [
            r["normaliser_version"] for r in conn.execute(
                "SELECT DISTINCT normaliser_version FROM article_semantics "
                "ORDER BY normaliser_version")
        ],
    }
