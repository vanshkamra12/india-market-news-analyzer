# Acceptance criteria

Current status of each criterion, and what it now measures. Amended criteria say what
changed and why; nothing is quietly restated to make it easier to pass.

---

### 1. `newsfeed run` operates for 60 minutes with zero unhandled exceptions
**Status: partially demonstrated.** Two runs of ~30 minutes each completed with zero
unhandled exceptions. A continuous 60-minute run has not yet been done.

### 2. At least 25 distinct feeds configured and verified live by `sources check`
**Status: met on count (as of 2026-12-28).** 50 feeds are configured and 45 are enabled, all 45
with `status = 'active'` in the `sources` table; the other five are switched off in config or
were disabled by the circuit breaker (both EIA feeds, since 2026-12-18, after HTTP 403).
`./newsfeed.sh sources check` prints the health table, and `sources discover <url>` finds and
validates feeds. No URL is written to config unverified. "Active" is the daemon's own health
state, not an independent probe of each feed.

### 3. Detection latency — AMENDED
**Original:** "Median detection latency for Tier 0 sources is under 120 seconds."

**Why it was wrong:** it measured the publisher's infrastructure, not ours. PIB's own
lag between publishing a release page and that release appearing in its RSS is ~447
seconds; RBI's is ~492 seconds. No polling interval we choose can go below those floors,
so the criterion was unachievable for reasons that say nothing about this system. Worse,
it was also unreliable in the other direction: a feed that happened to be freshly updated
at first contact would have *passed* it for equally meaningless reasons.

**Restated as three numbers, always reported together and never collapsed into one:**

| number | meaning | target |
|---|---|---|
| `publisher_floor_sec` | their delay: publication to feed appearance | **reported and tracked over time, explicitly not pass/fail.** A moving floor is a finding about the publisher and we want to see it |
| `our_detection_sec` | ours: feed appearance to stored by us | **p50 under 120s for Tier 0** — this is the criterion |
| `total_latency_sec` | the sum: what the desk actually experiences | reported |

Exposed by `v_latency_decomposition`. `our_detection_sec` is bounded by the gap since the
previous successful poll of that source, so a Tier 0 poll ceiling of 60s satisfies it by
construction — which is exactly why that ceiling is a correctness requirement rather than
a performance preference.

### 4. Deduplication collapses a real multi-source story
**Status: met, with an important qualification about what it does NOT do.**

Demonstrated across multiple publishers. Corroboration is reported as two numbers:
`corroboration_publishers` (the real signal) and `corroboration_feeds` (a weak prominence
signal). Feed-level collapse is 17.1%; true cross-publisher collapse is 5.5%.

**READ THIS BEFORE "FIXING" THE LOW COLLAPSE RATE.** The near-duplicate threshold is 0.60,
chosen from a population-weighted precision/recall curve over 148 cross-publisher pairs
labelled by an LLM agent (blind to the scores; not human ground truth). At that cut:

```
precision 0.934    recall 0.251
```

*(Updated after the measurement instrument was verified bit-identical against the real
code path and the curve recomputed on fresh blind labels. Threshold 0.60.)*

**The STORY layer deliberately misses roughly 75% of the pairs the labeller called the same
story.** That is not a defect and it is not awaiting tuning. F1 peaks far lower, at 0.35
with precision 0.784 — but F1 weights both errors equally and this project does not. A
wrong merge permanently corrupts the corroboration signal, which is one of the few signals
available for free; a missed merge costs nothing and can be recovered later. Under that
asymmetry the correct cut is precision-first.

Lowering the threshold to raise the collapse rate means accepting a wrong merge roughly
one time in five. Do not do it without re-running the labelling exercise and deciding that
trade deliberately.

### 5. Sector tagging accuracy — NOT MET. Restated, with the original target recorded as failed.

**Original target: above 90% on 50 hand-checked articles. NOT MET.** Measured 72% on a
fresh disjoint sample after two full rounds of corpus-grounded curation. The number is
recorded as failed rather than lowered and marked passed.

```
tuned set, before fixes                          78%
tuned set, after fixes                           88%   <- measured the tuning, not the tagger
disjoint holdout                                 78%
fresh disjoint sample, after two curation rounds 72%
```

**Why curation cannot close it.** False negatives outnumber false positives two to one
(12 vs 6) and nearly all are companies no rule covers. There are 2,304 listed companies;
hand-written keywords cannot enumerate them and each one added is one of two thousand.
`capital_goods` and `media` scored 0% recall in the fresh sample.

**Restated as two criteria with different mechanisms and different ceilings:**

*5a. Keyword-derived sector tags.* Ceiling is approximately 75% and accepted as such. These
tags come from keyword, regex and negative-keyword rules over headline and summary text.
Their failure mode is recall against unenumerable company names, which is structural.

*5b. Company-derived sector tags.* Accuracy depends on entity matching, which is measured
separately and is precision-first. An entity match is not by itself a sector claim — a
story mentioning HDFC Bank in passing is not a banking story — so these tags are weighted
by the entity's prominence in the article rather than asserted flat.

**Both figures are English-only.** PIB contributes 0.0% sector coverage and is excluded
from every accuracy measurement in this criterion. See NOTES L28.

### 6. Killing the process and restarting creates no duplicate rows
**Status: met, repeatedly.** Demonstrated across SIGINT, SIGTERM and clean-timeout
shutdowns: 135 → 135, 173 → 173, and 233 → 235 articles (the 2 being genuinely new),
with zero duplicate identity keys and zero duplicate raw payloads each time.

### 7. Detection latency percentiles and the dedup collapse rate are reported
**Status: partially met. There is no `stats` command:** it was planned (Step 9) and never
built. What exists instead:
- the report at the end of `./newsfeed.sh run` prints, per source, the publisher floor and the
  p50 and p90 of total publish-to-detection latency;
- `our_detection_sec` percentiles are printed by no command; query the `v_latency_sample` and
  `v_latency_decomposition` views;
- `./newsfeed.sh dedup --rebuild` prints the collapse rate;
- p99 is not reported anywhere.

---

## Added criteria

These came out of the build and are tracked alongside the originals.

### 8. Byte-identical reprocess from stored raw payloads with the network off
**Status: not yet demonstrated.** Step 12. Note the open risk in the Step 4 report:
`content_hash` and `title_hash` are derived values living on an immutable row, so a
change to the normaliser changes identity. This bit us once already.

### 9. No `first_seen_at` value changes across a full reprocess
**Status: enforced by trigger, not yet demonstrated end-to-end.**

### 10. A demonstrated multi-day event with a visible state timeline
**Status: not started.** Step 5.

### 11. Every timestamp carries an honest provenance
**Status: met.** Four trust classes (`trusted`, `document`, `inferred`, `untrusted`),
trigger-enforced so an observation-time fallback cannot be recorded without its error bar
and a publisher-supplied timestamp cannot carry a spurious one.


---

### 12. Importance score — UNVALIDATED. Do not treat the top 20 as evidence.

**Status: built, deliberately not validated. Read this before tuning anything.**

Every other component in this build has a reference behind it. Deduplication has 150
LLM-labelled pairs (blind to the scores, not human ground truth). Latency has measured
publisher floors. Entity matching has spot-checks against the live NSE list. Sector tagging
has a disjoint-holdout grade (also LLM-labelled).

**Importance has none.** There is no ground truth for "important", and none is
constructed here.

Worse, two of its five components are structurally inert on the current corpus:

```
component        mean   stdev   distinct values
corroboration   0.013   0.047        11      <- almost nothing is multi-publisher
freshness       0.001   0.013       640      <- 6h half-life against a 10-day corpus
severity        0.099   0.184         4      <- doing most of the actual ranking
```

So in its present state **the score ranks by keyword severity with a tier tiebreak.** It
is not fit to put in front of a desk, and the top 20 it produces contains items like
"Reframing India-North Asia economic ties" and a building-collapse story.

**Do not tune the weights until corroboration and freshness actually fire.** Tuning them
against this corpus would fit them to an artefact of its size — encoding our priors and
calling it a score. The weights are currently reasoned, not fitted, and that is the
correct state for them to be in.

**The intended validation path**, so nobody substitutes a plausible-looking top 20 for it:
importance is validated when there is enough history to test whether high-scoring events
were followed by abnormal returns in the affected securities, measured from
`events.first_seen_at` — which is why that field is write-once and carries its trust
class. That test needs months of corpus and price data this system deliberately does not
yet collect. Until then the score is a sorting convenience with no claim to accuracy.
