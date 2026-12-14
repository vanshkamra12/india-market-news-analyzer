"""Field normalisation: URLs, text, and the hashes that identify an article.

Nothing here is dedup logic -- these are the deterministic projections of a raw feed
item that the STORY layer will later compare. Kept separate so the dedup metric has one
definition and one place to change.
"""

from __future__ import annotations

import re
import unicodedata
from functools import lru_cache
from html import unescape
from urllib.parse import parse_qsl, urlsplit, urlunsplit, urlencode

from .determinism import sha256_text

# Tracking parameters stripped during canonicalisation. Prefix match on utm_ handles the
# whole family; the rest are the ones Indian publishers and aggregators actually emit.
TRACKING_PREFIXES = ("utm_", "pk_", "mtm_")
TRACKING_PARAMS = frozenset({
    "from", "ref", "referrer", "source", "src", "fbclid", "gclid", "igshid", "mc_cid",
    "mc_eid", "yclid", "msclkid", "amp", "output", "feature", "share", "cid", "ncid",
    "sourceurl", "utm", "_ga", "wt_mc", "at_medium", "at_campaign",
})

_TAG_RE = re.compile(r"<[^>]+>")
_WS_RE = re.compile(r"\s+")


@lru_cache(maxsize=None)
def _replacement(ch: str) -> str:
    r"""What a character becomes during normalisation.

    The obvious regex for this, [^\w\s], is wrong for Indic scripts. Python's \w matches
    Unicode *letters* but not combining marks (category Mn), so every matra and virama in
    Devanagari counted as punctuation and was stripped -- shattering each word at its
    vowel signs. A 47-character PIB headline reduced to two garbage fragments, and since
    content_hash and title_hash are computed downstream of this, the identity of every
    Hindi article was computed over mangled text.

    Kept as-is: L (letter), M (combining mark), N (number).
    Deleted outright: Cf (format) -- ZWJ and ZWNJ sit *inside* Indic words, so replacing
      them with a space splits one word into two.
    Replaced with a space: everything else (punctuation, symbols, controls, separators).
    """
    category = unicodedata.category(ch)
    if category[0] in ("L", "M", "N"):
        return ch
    if category == "Cf":
        return ""
    return " "


def _strip_punct(text: str) -> str:
    return "".join(_replacement(ch) for ch in text)


def canonical_url(url: str) -> str:
    """Strip tracking parameters and fragments; produce a stable comparable URL.

    Query parameters that survive are sorted, so two orderings of the same link
    canonicalise identically.
    """
    url = (url or "").strip()
    if not url:
        return ""
    parts = urlsplit(url)
    scheme = parts.scheme.lower() or "https"
    host = parts.netloc.lower()
    # drop default ports
    if scheme == "https" and host.endswith(":443"):
        host = host[:-4]
    elif scheme == "http" and host.endswith(":80"):
        host = host[:-3]

    kept = [
        (k, v) for k, v in parse_qsl(parts.query, keep_blank_values=True)
        if k.lower() not in TRACKING_PARAMS
        and not any(k.lower().startswith(p) for p in TRACKING_PREFIXES)
    ]
    query = urlencode(sorted(kept), doseq=True)
    return urlunsplit((scheme, host, parts.path, query, ""))  # fragment dropped


def strip_html(text: str) -> str:
    """Feed summaries routinely carry markup and entities. Remove both."""
    if not text:
        return ""
    return unescape(_TAG_RE.sub(" ", text))


def normalize_text(text: str) -> str:
    """Lowercase, de-markup, strip punctuation, collapse whitespace."""
    return _WS_RE.sub(" ", _strip_punct(strip_html(text).lower())).strip()


def tokens(text: str, stopwords: frozenset[str]) -> list[str]:
    return [t for t in normalize_text(text).split() if t and t not in stopwords]


def content_hash(title: str, summary: str | None) -> str:
    """Identity of the item's text. Order-sensitive: this is not the dedup metric."""
    return sha256_text(normalize_text(title) + "\x1f" + normalize_text(summary or ""))


def title_hash(title: str, stopwords: frozenset[str]) -> str:
    """Token-sorted title hash: catches syndicated reprints with identical headlines."""
    return sha256_text(" ".join(sorted(set(tokens(title, stopwords)))))


def url_hash(canonical: str) -> str:
    return sha256_text(canonical)
