"""Verify that each macro_event's source_quote really appears in its own source page.

A collector's claim that it quoted a page is not evidence that it did. Where the raw pages were
saved, the claim is checkable here, independently of the collector: strip the HTML, normalise
unicode and whitespace, and look for the quote. This is what upgrades a row from
quote_verbatim=0 (unproven) to 1 (proven).

Shown to fail: perturb a quote by one word and the check must reject it. Without that, "87/87
verified" says nothing, because a matcher that always returns true would print the same thing.
"""
from __future__ import annotations

import html
import re
import unicodedata
from pathlib import Path

# No fragment allowance. Permitting a leading-prefix match let 36 of 87 one-word-perturbed quotes
# pass, because the untouched prefix still matched. A verifier that accepts a quote with a word
# changed is not verifying the quote.


def plain_text(markup: str) -> str:
    s = re.sub(r"<script.*?</script>|<style.*?</style>", " ", markup, flags=re.S | re.I)
    s = re.sub(r"<[^>]+>", " ", s)
    s = html.unescape(s)
    s = unicodedata.normalize("NFKD", s)
    # U+2010 HYPHEN is the one that actually matters: federalreserve.gov writes rate figures
    # as "1‐1/2", and missing that single character made 12 of 87 verbatim quotes fail and
    # 16 rate phrases unparseable -- every one of them a false negative.
    for dash in ("‐", "‑", "‒", "–", "—", "−"):
        s = s.replace(dash, "-")
    s = s.replace(" ", " ")
    return re.sub(r"\s+", " ", s).strip()


def quote_in_page(quote: str, markup: str) -> bool:
    """True only when the whole quote appears in the page, modulo whitespace, unicode and a
    trailing period a collector may have added to close a clause."""
    body = plain_text(markup)
    q = plain_text(quote).rstrip(".")
    return bool(q) and q in body


# Spelled-out eighths as the Fed writes them: "3-3/4", "1/4", "5-1/2".
_FRAC = {"1/8": .125, "1/4": .25, "3/8": .375, "1/2": .5, "5/8": .625, "3/4": .75, "7/8": .875}


def _fed_number(tok: str) -> float | None:
    tok = tok.strip().rstrip(".,;")
    if tok in _FRAC:
        return _FRAC[tok]
    m = re.fullmatch(r"(\d+)-(\d/\d)", tok)
    if m:
        return int(m.group(1)) + _FRAC.get(m.group(2), 0.0)
    try:
        return float(tok)
    except ValueError:
        return None


def target_range_in_page(markup: str) -> tuple[float, float] | None:
    """The federal funds target range the page states AS THE COMMITTEE'S DECISION.

    This is the check that actually discriminates between meetings -- "does the quote appear in the
    page" cannot, because FOMC statements are templated and a quote lifted from the adjacent
    meeting matched 65 of 87 neighbouring pages.

    Two traps, both hit on the first run:

    1. **The dissent sentence.** On 2024-12-18 a naive first-match read
       "...preferred to maintain the target range for the federal funds rate at 4-1/2 to 4-3/4
       percent" -- the dissenting governor's preference -- and reported it as the decision, which
       is the PREVIOUS meeting's rate. A verifier that silently prefers a dissent is worse than
       none. Sentences containing "preferred", "voting against" or "voted against" are excluded.
    2. **Forward-looking sentences.** "...some further gradual increases in the target range will
       be consistent with..." names no decided level. Sentences with "will be" or "judges that"
       and no "decided" are excluded.

    Where several decision sentences survive and disagree, None is returned rather than a guess.
    """
    body = plain_text(markup)
    sentences = re.split(r"(?<=[.])\s+", body)
    pat = re.compile(
        r"target range for the federal funds rate\b"
        r"(?:\s+by\s+[0-9/\- ]+percentage point[s]?)?[,]?\s*"
        r"(?:at|to)\s+"
        r"([0-9]+(?:-[0-9]/[0-9])?|[0-9]/[0-9])\s+to\s+([0-9]+(?:-[0-9]/[0-9])?|[0-9]/[0-9])"
        r"\s+percent", re.I)
    EXCLUDE = ("preferred", "voting against", "voted against", "would have", "favored")
    FORWARD = ("will be", "judges that", "anticipates", "expects")

    found: list[tuple[float, float]] = []
    for sent in sentences:
        low = sent.lower()
        if any(x in low for x in EXCLUDE):
            continue
        if any(x in low for x in FORWARD) and "decided" not in low:
            continue
        m = pat.search(sent)
        if not m:
            continue
        lo, hi = _fed_number(m.group(1)), _fed_number(m.group(2))
        if lo is not None and hi is not None:
            found.append((lo, hi))
    if not found:
        return None
    if len({f for f in found}) > 1:
        return None          # genuinely ambiguous: say nothing rather than pick
    return found[0]


def verify_dir(rows: list[dict], pages_dir: str | Path, *,
               check_range_key: str | None = None) -> dict:
    """rows: dicts with source_url and source_quote. Returns per-row verdicts.

    With check_range_key, also compares that row field (e.g. "target_range_after") against the
    target range the page itself states -- the meeting-specific check.
    """
    pages = Path(pages_dir)
    verified, failed, no_page, range_ok, range_bad, range_unparsed = [], [], [], [], [], []
    for r in rows:
        fn = pages / r["source_url"].rsplit("/", 1)[-1]
        if not fn.exists():
            no_page.append(r)
            continue
        markup = fn.read_text(errors="replace")
        (verified if quote_in_page(r.get("source_quote") or "", markup) else failed).append(r)
        if check_range_key:
            page_rng = target_range_in_page(markup)
            claimed = r.get(check_range_key)
            if page_rng is None or not claimed:
                range_unparsed.append(r)
            else:
                try:
                    lo, hi = (float(x) for x in str(claimed).split("-", 1))
                except ValueError:
                    range_unparsed.append(r); continue
                near = abs(lo - page_rng[0]) < 0.005 and abs(hi - page_rng[1]) < 0.005
                (range_ok if near else range_bad).append((r, page_rng, (lo, hi)))
    return {"verified": verified, "failed": failed, "no_page": no_page,
            "range_ok": range_ok, "range_bad": range_bad, "range_unparsed": range_unparsed}
