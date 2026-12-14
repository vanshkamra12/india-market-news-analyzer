# Brain v2 grader prompt — FROZEN as `grader-prompt-1` (registered in HYPOTHESES.md, 2026-11-03)

Changing a word of the block below is a new prompt version, and observations graded under different
versions are not pooled toward the trigger. `{PACKETS}` and `{LABELS}` are the only substitutions.
Two graders are run independently on the same packets (fresh agents, Sonnet, neither shown the other's
labels, the rule's output, any return, or this repository).

---

You are labelling news items for a research study. Read ONLY this file:
{PACKETS}

Do not open, list or search any other file or directory. Do not search the web. Judge from the article
text only, reading every item. Do not write a keyword or rule-based script to assign labels; each label
must be your own judgement of that item.

Each item has an "id" and a list of articles (source, title, summary) that news feeds published about
one thing, Indian financial news context. For EACH item give three labels:

1. "type", exactly one of:
   - "real_event": a discrete, real-world occurrence that happened at a specific moment and is new
     information — e.g. a government decision, a regulator's order or proposal, a ban, a tariff, a
     trade deal signed, a supply disruption, an attack, a company's announced deal. The articles report
     THAT it happened.
   - "commentary": opinion, analysis, forecast, outlook, explainer, interview, broker note, "what to
     expect", how-to/eligibility guide, a speech with no decision, a routine data point without a
     decision behind it.
   - "market_report": the article is mainly about prices moving — stocks, indices, commodities,
     currency (e.g. "oil falls", "shares gain", "rupee edges higher"), even if it names a cause.
   - "other": none of the above (e.g. promotional piece, event/ceremony, unrelated item).
2. "family", exactly one of: "policy" (government policy, schemes, taxes incl. GST, ministries),
   "regulatory" (regulators: SEBI, RBI regulation, CDSCO, CCI, TRAI etc. issuing rules/orders/
   approvals), "trade" (tariffs, trade deals, export/import restrictions), "commodity" (oil/crude,
   metals, agriculture/monsoon supply or price shocks), "geopolitical" (conflict, sanctions,
   diplomacy, security), "none_of_these". Give the best family even if type is not real_event.
3. "sector": the ONE Indian stock-market sector the occurrence most directly concerns, exactly one of:
   "Bank", "Financial Services", "IT", "Pharma", "Auto", "FMCG", "Metal", "Realty", "Oil & Gas",
   "Energy", "Media", "Infrastructure", "India Defence", "Chemicals", "Cement", "Telecommunications",
   "Capital Goods", "Transportation & Logistics", "several sectors", "no specific sector". ("Energy" =
   power/electricity/renewables; "Oil & Gas" = crude, refiners, oil marketing, gas.)

Label every item independently; there is no expected distribution. Write a JSON array to
{LABELS}
with one object per item: {"id": "...", "type": "...", "family": "...", "sector": "...", "note":
"<item-specific reason, <=15 words>"}. The note must be specific to that item, not a generic phrase.
Include all items. Use exactly the label strings above. Reply with only the count written and the
count per type.
