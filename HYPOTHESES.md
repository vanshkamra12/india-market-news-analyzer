# Pre-registered hypotheses — event study v1

**Declared 2026-10-08, before any further analysis.**

This file exists so that the difference between a hypothesis and a discovery is on the record rather
than in memory. Everything in `eventstudy/` that produced numbers before this date did so to show the
machinery worked; none of it was reported as a finding, and the numbers already seen do not promote
anything here to confirmed.

## Primary hypotheses

Two, both about India VIX, both two-sided, both tested at alpha = 0.05 with no correction between
them beyond what is stated below.

- **H1 — India VIX change on FOMC day 0 differs from non-event days.**
  Statistic: percentage change in the India VIX close from trading day −1 to day 0, where day 0 is
  the Indian trading day assigned by the standing mapping rule. Compared against the same statistic
  on all non-event trading days. Tests: Welch t-test and Mann–Whitney U; both are reported and a
  result is called significant only if both clear 0.05.
  FOMC has a published announcement time for all 87 events, so H1 carries **no timing assumption**.

- **H2 — India VIX change on RBI MPC day 0 differs from non-event days.**
  Same statistic and tests.
  H2 **does** rest on a timing assumption for 43 of 62 meetings, and it is additionally confounded by
  era (41 of those 43 fall after the last meeting with a published time). H2 is therefore tested by
  era, with H1's effect in the same eras as a control. A post-2020 strengthening in both is evidence
  of a market-wide change in option pricing around scheduled events, not an RBI-specific effect.

Two primary tests means a Bonferroni-equivalent threshold of 0.025 would be defensible; both p-values
and the count of primary tests are reported so the reader can apply their own.

## Everything else is exploratory

The full grid — 11 equity indices x 4 event windows x 5 event series, plus sector-relative versions
and the RBI hike/cut/hold splits — is **exploratory**. It is roughly 240 cells per timing mapping, and
at alpha = 0.05 about 12 of them are expected to "reach significance" with no effect present at all.

Exploratory results are therefore reported **only** with a **Benjamini–Hochberg** false-discovery-rate
correction across the whole family, never as standalone p-values. An uncorrected exploratory p-value
is not a finding and will not be presented as one. Where BH leaves nothing, that is the result.

## The RBI timing alternative is not symmetric

The sensitivity run maps every inferred-time event both ways and keeps doing so. But the two mappings
are **not equally plausible for RBI**, and treating them as if they were overstates the uncertainty:

- Every RBI announcement time for which any evidence exists falls **inside** the 09:15–15:30 session:
  14:30 for Oct 2016–Aug 2018 and 11:45 for Oct 2018–Feb 2020, both from RBI pre-announcement
  notices. Current practice is reported to be ~10:00 IST, also in-session; **no clock time appears on
  any of the 62 resolution pages themselves**, so that last figure has no page-level evidence here.
- Not one piece of evidence places an RBI resolution after 15:30.

So for `rbi_mpc` the **same-trading-day mapping is the realistic one**, and the "next trading day"
arm is labelled **implausible on the evidence** wherever it appears. It is retained as a stress test,
not offered as a rival interpretation.

The opposite does not hold for `india_cpi` and `india_gdp`: their published times (16:00 and 17:30
IST) are all **after** the close, so next-trading-day is the realistic mapping there, and the
same-day arm is the implausible one for those series.

## What is explicitly out of scope for v1

Surprise versus consensus, individual stocks, intraday data, news-corpus events, and any trade signal
or prediction. This is measurement.

---

# Forward test — registered 2026-10-08

H1 and H2 are significant but **underpowered**: the observed effects (−0.87pp and −1.27pp) sit below
the 1.86pp and 2.16pp this sample can detect at 80% power. Out-of-sample data is the only clean way
to settle that, so the prediction below is registered now, for **future events only**, and the method
is frozen as of this date.

## The prediction

**On each upcoming RBI MPC and FOMC day 0, India VIX falls relative to the contemporaneous non-event
baseline.**

### The statistic, frozen

For each future event:

```
d = (India VIX % change, trading day -1 to day 0)
    - (median non-event India VIX % change over the prior 250 trading days)
```

- Day 0 is assigned by the standing mapping rule: first trading day whose 15:30 IST close falls at or
  after the announcement.
- The baseline uses only data **before** day 0, so it is computable in real time, and requires at
  least 60 qualifying observations.
- "Non-event" excludes the day-0s of all five series and of every previously logged forward event.
- Prediction: **d < 0**.

### The test, frozen

- **Primary: one-sided Wilcoxon signed-rank on pooled RBI + FOMC events**, `alternative="less"`.
  One-sided is legitimate because the direction is now predicted rather than explored.
- Secondary, reported but not determinative: the same test per series, and the mean/median of d
  against the registered expectation.
- Wilcoxon rather than a t-test because the distribution is skewed and its median effect exceeds its
  mean, which gives Wilcoxon materially more power here: **83% at n=50 against n=75 for the t-test**.
  A standardised version of d was also considered and **rejected** — it reduced the effect size
  (Cohen's d −0.269 against −0.291), and it is recorded here so that choice cannot later look like
  the flattering one.

### Expected effect size, from the 2021-onward estimates

```
pooled n=82    median d = -1.81pp    mean d = -1.51pp    sd = 5.19    Cohen's d = -0.291
               fraction d < 0 = 63.4%
RBI   n=36     median d = -1.64pp    mean = -1.86pp      Cohen's d = -0.404
FOMC  n=46     median d = -2.14pp    mean = -1.23pp      Cohen's d = -0.218
```

The true effect is probably **smaller** than this: it was measured in the same sample that selected
it. At 75% of the in-sample effect the required n rises to 132, and at 50% to 295.

### What counts as confirmation or failure, and after how many events

| events | alpha | verdict |
|---|---|---|
| **n = 25** pooled (interim) | 0.001 | p < 0.001 -> **CONFIRMED EARLY**; otherwise continue. A Haybittle–Peto interim at this alpha inflates the overall rate negligibly. |
| **n = 50** pooled (final) | 0.05 | p < 0.05 -> **CONFIRMED**. p >= 0.05 -> **FAILED TO REPLICATE**. |

Additional pre-specified rules:

- **Early failure.** If at n >= 25 the pooled median d is **>= 0** — the wrong sign — the prediction is
  recorded as FAILED and no further inference is drawn, whatever later events do.
- **Confirmed with a smaller effect.** If the final test clears 0.05 but the forward median d is less
  than half the registered −1.81pp, the verdict is recorded as *confirmed, effect smaller than
  estimated*, which is the expected outcome of a winner's curse and is not a failure.
- **No re-tuning.** The statistic, the 250-day lookback, the 60-observation minimum, the test, the
  alphas and the stopping rules are fixed by this document. Changing any of them voids the forward
  test and starts a new one with a new registration date.
- A tentative FOMC date that moves is replaced by the actual date, sourced; the count is unaffected.

### Timeline

RBI meets about 6 times a year and the FOMC 8, so roughly **14 events a year**. The interim look at
n = 25 falls around **mid-2028** and the final at n = 50 around **mid-2030**. That is slow, and it is
the honest cost of settling an effect this size with this much noise. The log accumulates
automatically in the meantime.

## Recorded as a hypothesis only, not tested

The post-2020 strengthening **may** relate to the growth of weekly index options and retail options
participation in India over the same period, which would make it a change in who prices options
around scheduled events rather than a change in the events. **This is not tested here and is not a
finding.** Testing it would need options volume and open-interest data that v1 does not have, and it
is recorded only so that it is not later mistaken for something this study established.

---

# Brain v2 — registered 2026-11-03

**Sector reaction to unscheduled corpus events.** Exploratory throughout, measurement only, no
signals, no direction forecasts. Design and its evidence: `eventstudy/V2_DESIGN.md`, NOTES L108.

**As of this registration no event return has been computed for any corpus event**, including the
Sep–Nov 2026 set. None will be until the trigger below is reached.

## The trigger

The study runs **ONCE**, on the first weekly count at which the main test reaches **100 clean,
independent observations**. It runs on the snapshot of that count, with exactly the observations that
count included. It is not re-run on a larger sample, and it is not run early.

- **Observation:** a distinct (sector index, day 0) pair from the main test. Several events on the
  same index and day share one return and are one observation, whatever their families.
- **Main test:** the `primary` arm of `eventstudy/v2_funnel.py` at `RULES_VERSION = "v2-rules-1"`:
  - an event family in scope: policy (`govt_policy`, `gst`), regulatory, trade (`tariff_trade`),
    commodity (`crude`, `commodity_shock`, `monsoon_agri`) or geopolitical;
  - not linked to a scheduled event;
  - t0 trust trusted or document;
  - t0 article fetched within 3600s of t0;
  - no global outage overlapping [t0 − 6h, t0_as_known_at];
  - at least 2 publishers;
  - the t0 article is not a market report or roundup;
  - one unambiguous held index, from member articles fetched within 2h of t0_as_known_at;
  - day 0 is not a scheduled-series day 0;
  - the window [−5,+5] is complete and gap-free, each return starts from the previous market
    trading day, and both the index and Nifty 50 have at least 150 clean returns in [−250,−30].

  The funnel's code at registration is the definition.
- **Clean:** at least one event on the observation was labelled `real_event` **and** given the rule's
  own family **by both graders**:
  - two independent fresh agents (Sonnet), using the frozen prompt `eventstudy/v2_grader_prompt.md`
    (`grader-prompt-1`);
  - they see article text only: never the rule's family or index, never a return;
  - labels are stored write-once in `v2_grades`, keyed on the seeding article, with the hash of the
    packet the grader saw.

  This definition exists because the blind grade of the mechanical rules found only about 15% of
  qualifying events were real events in the rule's family (two graders, κ = 0.89 on type; L108).
  Counting unclean observations toward 100 would have registered mostly noise.
- **Counter:** `scripts/v2_progress.py`, recorded write-once in `v2_progress`.

## The method, frozen

Per observation, per window — `pre[-5,-1]`, `day0[0,0]`, `around[0,+1]`, `post[0,+5]`:

- **The quantity:** the cumulative sector − Nifty 50 return, z-scored against the difference series'
  own mean and sd over [−250,−30]. This is v1's `study._diff_estimation` and `returns.window`.
- **Primary statistic: mean z² (unsigned).** No direction is predicted, because there is no sentiment
  or surprise measure. The null distribution comes from placebo draws of non-event days for the same
  index, excluding every v1 scheduled day 0 and every v2 candidate day. It is never the chi-square
  distribution, which gives a false-positive rate of 19–31% here (L108).
- **Secondary statistic: signed mean z.** t-test and Wilcoxon, and both must clear. This is expected
  to be null.
- **Cells:** 5 families × 4 windows × 2 statistics = 40, plus all families pooled per window and
  statistic (8 more). That is 48 cells, **Benjamini–Hochberg at q = 0.05 across all 48**. An
  uncorrected p-value is not reported as a finding. Where BH leaves nothing, that is the result.
- **Dependence:** inference treats (index, day 0) as the unit. A day-block bootstrap of the pooled
  primary statistic is reported alongside, and the number of distinct days is reported with every n.
- **Instrument checks, each shown to fail, before any result is read** (all three use the v1
  `validate_method` pattern, with the null anchored so that an effect of 0 reproduces the placebo
  rate):
  - placebo false-positive rate near 5%;
  - a placebo biased to days adjacent to v2 days must inflate the rate;
  - power and minimum detectable effect by injection into the null pool.
- **Pre-specified secondary analyses, labelled secondary:**
  - only observations whose graders' sector matches the mapped index;
  - the `inferred` arm (inferred t0 accepted when day 0 does not depend on its clock), graded the
    same way.

## What can be detected, stated now so a null cannot be over-read later

At n = 100 independent observations the unsigned test detects, with 80% power, a sector move whose
sd is about 1.35× normal at α = .05, or 1.70× at α = .0025 (roughly a lone BH survivor among 20
cells). Below that, a null means "not visible at this n", not "absent". Same-day clustering makes the
effective n smaller than 100, and the distinct-day count shows by how much.

## Rules

- **No re-tuning.** Changing any of the following voids this registration and starts a new one
  with a new date:
  - the funnel (`RULES_VERSION`);
  - the grader prompt or the clean definition;
  - the trigger, the windows, the statistics or the BH family.
- Observations graded under different prompt versions are never pooled.
- If an index named by the funnel lacks prices on a needed day, that observation is unusable. It is
  not repaired.
