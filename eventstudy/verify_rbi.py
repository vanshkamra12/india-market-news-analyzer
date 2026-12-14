"""Independent extraction of the RBI MPC decision from each saved resolution page.

Run over the raw pages, not over the collector's output, so the collector's reading is checked
rather than echoed. Three traps, all present in real RBI text:

  1. **The previous rate in the same sentence.** "...to 6.0 per cent from 6.25 per cent" -- the
     collector's own first parser took 6.25. Only the value after "to"/"at" is the decision.
  2. **Other instruments.** The same page sets the reverse repo, SDF, MSF and Bank Rate. None of
     them is the policy repo rate.
  3. **Minority votes.** "Dr Dholakia voted for a reduction of 40 basis points." The equivalent
     US check was initially wrong in exactly this way, reading a dissenter's preference as the
     committee's decision.
"""
from __future__ import annotations

import re

from .verify_quotes import plain_text

# Exclusions are about WHO is speaking and WHICH instrument, never about the verb.
#
# "voted to" was originally excluded to filter dissents like "Dr Dholakia voted to keep the rate
# unchanged" -- and it silently discarded "the MPC unanimously voted to increase the policy repo
# rate by 25 basis points to 5.50 per cent", which is the committee's actual decision. Ten of the
# most recent twelve resolutions were thrown out by that one phrase, and they looked like missing
# data rather than a filter that was too blunt.
#
# RBI always attributes a minority view to a NAMED member with a title, so the title is the
# discriminator. Belt and braces: the clause must also name the committee.
_PERSONAL = re.compile(r"\b(?:Dr|Prof|Shri|Smt|Ms|Mr)\b\.?\s+[A-Z]", re.I)
_COMMITTEE = re.compile(r"\b(?:MPC|Monetary Policy Committee|the Committee)\b", re.I)
_EXCLUDE = ("reverse repo", "marginal standing facility", "standing deposit facility",
            "bank rate", "cash reserve ratio", "voted against", "was of the view")

# Not `[^.]`: a character class excluding "." cannot span a DECIMAL POINT, so
# "from 6.5 per cent to 6.25 per cent" never matched and 40 of 62 pages came back as "no decision
# sentence" -- a false negative that looked like missing data. Clauses are split before matching, so
# allowing "." inside the gap cannot cross a clause boundary.
_GAP = r"[^;\u2022]"

_DECIDE = re.compile(
    r"(?:\w+ly\s+)?(?:decided|voted|resolved)\s+(?:\w+ly\s+)?to\s*:?\s*"
    r"(?:\u2022|\u00b7|-|\*)?\s*"
    r"(?P<verb>reduce|cut|lower|increase|raise|hike|keep|maintain|retain)\b"
    + _GAP + r"{0,140}?policy\s+repo\s+rate\b"
    r"(?P<mid>" + _GAP + r"{0,200}?)"
    r"\b(?:to|at)\s+(?P<rate>\d+(?:\.\d+)?)\s*per\s*cent", re.I)
_ALT = re.compile(
    r"policy\s+repo\s+rate\b" + _GAP + r"{0,100}?(?:\w+ly\s+)?(?:decided|voted|resolved)\s+(?:\w+ly\s+)?to\s*:?\s*"
    r"(?P<verb>reduce|cut|lower|increase|raise|hike|keep|maintain|retain)\b"
    r"(?P<mid>" + _GAP + r"{0,200}?)\b(?:to|at)\s+(?P<rate>\d+(?:\.\d+)?)\s*per\s*cent", re.I)
_BPS = re.compile(r"by\s+(\d+)\s*(?:basis\s*points?|bps)", re.I)

_HOLD = {"keep", "maintain", "retain"}
_DOWN = {"reduce", "cut", "lower"}
_UP = {"increase", "raise", "hike"}


def extract(markup: str) -> dict:
    """What the page itself says the committee decided about the policy repo rate."""
    body = plain_text(markup)
    hits = []
    # Split on semicolons as well as periods. The 2020 off-cycle releases put the repo decision
    # and the MSF/Bank Rate changes in ONE semicolon-joined sentence, so sentence-level exclusion
    # discarded the repo decision along with the instruments it was meant to filter out.
    for sent in re.split(r"(?<=[.;])\s+", body):
        low = sent.lower()
        if any(x in low for x in _EXCLUDE):
            continue
        if _PERSONAL.search(sent):          # a named member's view, not the committee's
            continue
        if not _COMMITTEE.search(sent):     # must be attributed to the committee
            continue
        m = _DECIDE.search(sent) or _ALT.search(sent)
        if not m:
            continue
        verb = m.group("verb").lower()
        rate = float(m.group("rate"))
        bm = _BPS.search(m.group("mid") or "") or _BPS.search(sent)
        bps = int(bm.group(1)) if bm else None
        if verb in _HOLD:
            decision, bps = "hold", 0
        elif verb in _DOWN:
            decision, bps = "cut", -(bps if bps is not None else 0)
        else:
            decision, bps = "hike", (bps if bps is not None else 0)
        hits.append({"decision": decision, "bps": bps, "rate_after": rate,
                     "sentence": sent[:260]})
    if not hits:
        return {"ok": False, "reason": "no committee decision sentence found"}
    # Clauses that CONTRADICT each other make the page ambiguous and nothing is returned. Clauses
    # that merely differ in specificity do not contradict: the 2025-12-05 resolution says
    # "reduce the policy repo rate under the LAF to 5.25 per cent" in one clause and "reduce the
    # policy repo rate by 25 bps to 5.25 per cent" in another. Same decision, same resulting rate,
    # one of them states the bps. Combining compatible claims is not choosing between rival ones,
    # so the more specific clause wins -- but only when decision and rate_after already agree.
    distinct = {(h["decision"], h["bps"], h["rate_after"]) for h in hits}
    if len(distinct) > 1:
        core = {(h["decision"], h["rate_after"]) for h in hits}
        specific = [h for h in hits if h["bps"]]
        if len(core) == 1 and specific and len({h["bps"] for h in specific}) == 1:
            hits = specific
        else:
            return {"ok": False, "reason": f"ambiguous: {sorted(distinct)}", "hits": hits}
    h = hits[0]
    return {"ok": True, **h}
