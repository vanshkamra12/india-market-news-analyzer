# Brain v2 — sector reaction to unscheduled corpus events

> **Status 2026-11-03: REGISTERED** in `HYPOTHESES.md` ("Brain v2"). Rules frozen as `v2-rules-1`
> (`eventstudy/v2_funnel.py`); clean = both blind graders say real event in the rule's family
> (`eventstudy/v2_grader_prompt.md`, `grader-prompt-1`). The study runs once at 100 clean
> observations. **First count: 8/100 on 6 days** (L109). The design text below is the pre-registration
> reasoning. Where it differs from the registration (e.g. index mapping now includes the 16 indices
> added by eventstudy migration 012; observations are per (index, day 0)), the registration wins.


Drafted 2026-11-03. Mac only. Nothing here touches the VM, the daemon or the live database.
**No return has been computed for any corpus event.** That stays true until the qualification rules
below are frozen, so the Sep–Nov sample can still be analysed once, blind to outcome.

Everything is exploratory, BH-corrected across the whole family of cells, measurement only. No
signals, no direction forecasts, no sentiment (excluded in v1 and still excluded).

## 1. Which events qualify

All rules read only what was known at `t0_as_known_at`. The funnel is applied in this order and every
drop is counted with its reason.

| # | rule | why |
|---|---|---|
| 1 | `primary_family` in policy (`govt_policy`, `gst`), regulatory (`regulatory`), trade (`tariff_trade`), commodity (`crude`, `commodity_shock`, `monsoon_agri`), geopolitical (`geopolitical`) | the requested unscheduled families. Excluded: `rbi`, `fed` (largely scheduled-adjacent), `budget` (scheduled), corporate (stock-level, not sector-level), `fii_dii` (flows are the market, not news about it) |
| 2 | not linked to `scheduled_events` (`event_schedule_links`) | unscheduled only |
| 3 | `first_seen_trust` in `trusted`, `document` (primary arm). `inferred` only in a secondary arm, and only when `day0(t0) == day0(t0_as_known_at)`. `untrusted` never | in this corpus `inferred` t0s are publisher clocks marked suspect (`feed_ts_suspect`, `naive_assumed_ist`), not observation fallbacks: **all 1,453 have a NULL error bar**. The information was public by our fetch at the latest, so an inferred clock is used only when the day-0 mapping does not depend on trusting it |
| 4 | **point-in-time:** `t0_as_known_at` = `fetched_at` of `first_seen_article_id`; require `t0_as_known_at − t0 ≤ 3600s` (4× the slowest poll interval, 900s) | an item first fetched hours after its claimed publish time is a backfill or a stale item, not something we saw as it broke. Median lag measured 969s; 3600s keeps 73% of trusted/document t0s |
| 5 | no global outage overlapping `[t0 − G, t0_as_known_at]` | if we were blind before t0, an earlier report may have been missed and t0 is only an upper bound. G is provisional at 6h: **it must be set from measured feed retention depth** (project rule: thresholds are measured), and the count is sensitive to it (below) |
| 6 | the t0 article is not a market report (`sensex|nifty|stocks?|shares?|equit(y|ies)|markets?|ind(ex|ices)` in the title) | reverse causality: "metal stocks rally on…" is the move, not the news |
| 7 | materiality: `corroboration_publishers ≥ 2` on some linked story (primary); ≥1 reported as a sensitivity | the only importance measure that is structural and not keyword-scored |
| 8 | day 0 inside the price history and not a day 0 of any v1 scheduled series | removes FOMC/RBI/CPI/GDP days as confounders |

Hindsight guard beyond t0: **family and sector are read only from member articles fetched within 2h of
`t0_as_known_at`.** Later coverage is written after the market has moved and names the sector that
moved. A batch-rebuilt event carries all of its members, so mapping from the full membership would be
circular. Reinterpreting stored bytes with a newer timestamp parser (ts-3) is not hindsight; a newly
fetched article is.

## 2. Event → instrument

Indices held (v1 store, 2015-01-02 .. 2026-10-30): Nifty Bank, IT, Pharma, Auto, FMCG, Metal, Realty,
PSU Bank, Financial Services, Energy; benchmark Nifty 50.

| taxonomy sector | index |
|---|---|
| banking | Nifty Bank |
| nbfc, insurance | Nifty Financial Services |
| it / pharma / auto / fmcg / metals / realty | Nifty IT / Pharma / Auto / FMCG / Metal / Realty |
| oil_gas, power | Nifty Energy |
| cement, telecom, infra, agri, sugar, chemicals, defence, textiles, media, capital_goods, aviation, logistics, renewables, psu | **none held → excluded** |

PSU Bank is not a mapping target (a sub-index of Bank; `psu` alone does not name a sector).

Ambiguity is excluded, never guessed. Over the early member articles, count the articles carrying each
index (via `article_tags` sector tags, both keyword and company derivation, which is recorded so a
keyword-only sensitivity can be run). Among the articles with any sector tag:

- no sector tag → excluded "unmappable";
- the top sector has no index held → excluded, even when a held one is second;
- the top index carries fewer than 2/3 of tagged articles, or ties → excluded "ambiguous";
- otherwise the event maps to exactly one index.

Several events on the same (index, day 0) are **one observation**.

## 3. Day 0 and outages

Day 0 uses v1's standing rule: the first trading day whose 15:30 IST close is at or after t0. Trading
days come from the price table, so holidays and Saturday special sessions fall out automatically. So:

- before 09:15 IST on a trading day: that day (close-to-close includes the opening gap);
- in session: that day;
- after 15:30, or on a non-trading day: the next trading day.

News inside the last 30 minutes reaches the market partly on day +1, which is why `[0,+1]` is a
window alongside `[0,0]`.

Outages: rule 5 above, plus every retained event is joined to `v_event_t0_coverage` as a second check,
and `v_coverage_by_day` must show polling on t0's day. **The outage table itself must be checked:**
`ingestion_outages` reads 270 rows in both the Oct 7 base and the 2026-11-02 marks, so either there
has been no global outage since Oct 7 or the backfill is not running. This needs confirming by a
second method (gaps in `fetch_log` directly) before rule 5 is trusted for October.

## 4. Method (v1 machinery, Mac snapshot only)

Per observation, per window (`pre[-5,-1]`, `day0[0,0]`, `[0,+1]`, `post[0,+5]`):
`rel = sector − Nifty 50` cumulative return, z-scored against the **difference series'** own
volatility over `[-250,-30]` (`study._diff_estimation`, `returns.window`, unchanged, ≥150 clean
returns).

- **Primary statistic: unsigned, mean z².** Without sentiment or a surprise measure there is no
  predicted direction. Good and bad news in one family would cancel a signed mean, so a signed null
  would be uninformative by construction. The question that can be asked is "does the mapped sector
  move abnormally *much*?".
- **Secondary statistic: signed mean z** (t and Wilcoxon, both must clear, as v1). It is expected to
  be null and is reported as a check.
- **Null by placebo, not by textbook distribution.** Sector-relative z has excess kurtosis 4.1 and
  variance 1.14 on 14,814 non-event sector-days since 2018. **A chi-square critical value gives a
  false-positive rate of 19.4% at n=30 and 30.6% at n=100. The placebo-calibrated one gives 5.2%.**
  The placebo draws random non-event days *for the same index*. Breakage tests, as v1:
  - a placebo biased to days adjacent to events must inflate the rate;
  - injecting into the baseline must collapse power to the rate;
  - an estimation window ending at day 0 must change z.
- **Power/MDE** from injections into null-pool draws (v1 `null_pool` mode), anchored so that an
  effect of 0 reproduces the placebo rate.
- **Clustering.** Observations on the same day are correlated across indices. Inference is at
  (index, day 0), with a day-block bootstrap as a check. The number of distinct days is reported next
  to every n.
- **Cells.** 5 families × 4 windows × 2 statistics = 40, plus pooled. BH at q=0.05 over all of them.
  Pre-registered in a v2 section of `HYPOTHESES.md` *before* any return is computed.

## 5. Sample size today — honest answer: too few to say anything

Counted on the Oct 7 archive base (the newest event layer that exists: events Aug 14 – Sep 27; the
VM's STORY/EVENT is frozen at Sep 27). Of 3,370 events, the five families hold 2,180.

| arm | events | (index, day0) obs | distinct days | by family (obs) |
|---|---|---|---|---|
| trusted/document, ≥1 publisher | 46 | 30 | 8 | policy 14, commodity 7, trade 4, regulatory 3, geo 2 |
| **trusted/document, ≥2 publishers (primary)** | **10** | **8** | **5** | policy 3, regulatory 2, trade 2, commodity 1 |
| + inferred arm, ≥1 publisher | 76 | 41 | 8 | policy 19, commodity 9, trade 5, regulatory 5, geo 3 |
| + inferred arm, ≥2 publishers | 13 | 11 | 5 | policy 4, regulatory 3, commodity 2, trade 2 |

Sensitivity to the outage guard G (trusted/document, ≥1 publisher): 1h → 46 obs on 9 days; 6h → 30
on 8; 24h → 5 on 2.

Main drops for the five families combined (≥1 publisher):

| reason | events dropped |
|---|---|
| inferred trust | 847 |
| outage near t0 | 426 |
| not seen as it broke | 350 |
| no sector tag | 341 |
| sector we hold no index for | 59 |
| market report | 86 |

**Why so few:** the Sep 2–14 period is almost entirely outage (147h + 54h + 15h + 81h), so the event
layer has about **two clean weeks** (Sep 14–28).

**Quality, by inspection (all 46 read by hand; unblinded, so this is not a grade):** most survivors
are not discrete events.

- Crude-price commentary is filed as `commodity`: "Oil prices fall as…", "Crude oil price: MCX
  futures fall…".
- Off-topic items are filed as `policy`: a Crisil rating upgrade, a health-minister event, "Delhi's
  DURGA e-auto scheme: who can apply".
- Some mappings are wrong: SEBI exchange-resilience norms map to Nifty Bank.
- A few are real: "Trump backs diesel export ban", "Indian refiners may cut Russian cargoes", "Draft
  National Electricity Policy sent to Cabinet".

Qualification precision must be graded blind before any count is taken as a sample size.

**What it can detect** (simulation on real sector-relative z from the null pool; 80% power):

| n (independent) | signed: shift in z, α=.05 / α=.0025 | unsigned: sd ratio k, α=.05 / α=.0025 |
|---|---|---|
| 8 | 1.30 / not reached | 2.35 / 3.65 |
| 30 | 0.60 / 0.85 | 1.65 / 2.30 |
| 50 | 0.45 / 0.65 | 1.55 / 2.05 |
| 100 | 0.35 / 0.45 | 1.35 / 1.70 |
| 200 | 0.25 / 0.30 | 1.25 / 1.45 |
| 400 | 0.20 / 0.25 | 1.20 / 1.30 |

One z unit ≈ 0.93pp (the median daily sector-relative sd). α=.0025 is roughly what a single BH
survivor among 20 cells must clear.

- **Primary arm today:** 8 observations on 5 days. Only a sector move 2.35× its normal size would be
  seen at α=.05, and nothing at a BH-level α.
- **Best arm:** 41 observations on 8 days. The effective n is nearer 8 than 41 because of same-day
  correlation.
- **Plausible effect:** v1 found one BH survivor in ~440 cells for *scheduled* macro events, which are
  the cleanest shocks available. A realistic unsigned effect for genuine sector news is perhaps k ≈
  1.3–1.5. That needs **100–200 independent, correctly classified observations**, and today has 8.

## What to build or wait for, in order

1. **Rebuild STORY/EVENT through today on the Mac** (archive base + deltas → scratch DB → `dedup
   --rebuild` → `events link --rebuild`). About 70,000 articles (Oct 7 – Nov 2) have never been
   linked, all from the cleaner VM period. Roughly 2.5× the current event corpus; the yield is to be
   counted, not assumed.
2. **Confirm the outage record for October** by a second method, and measure feed retention depth to
   set G.
3. **Blind precision grade of qualification.** Sonnet grader, disjoint holdout, never shown returns.
   The question: "is this a discrete, unscheduled real-world occurrence, and is the mapped index the
   one it concerns?". Expected fixes:
   - commodity price reports excluded (a commodity *price* move is better measured from the price
     than from news about it);
   - family read from early members.
4. **Fetch the missing indices** through the existing `fetch_prices.py` path: Oil & Gas, Media,
   Infrastructure, Commodities, PSE, India Defence, Capital Markets, Healthcare, Private Bank. Their
   history lengths and series codes are to be verified, not assumed. This recovers the 59
   "no index held" drops and would make the `regulatory` → capital-markets mapping possible.
5. **Freeze and pre-register** the funnel, statistic, windows and BH family in `HYPOTHESES.md`. Then
   compute returns once on the Sep–Nov set (exploratory), and accumulate forward.

At the measured rate of about 4 primary-arm observations per clean week (before precision losses),
100 independent observations is **roughly 6 to 12 months** of uninterrupted ingestion. That is the
honest timescale.

Counting script (exploratory, read-only, draft):
`eventstudy/v2_funnel.py` (`python -m eventstudy.v2_funnel <news_snapshot.db>`).
