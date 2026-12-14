# Findings

A curated summary of the project's working log (about 110 dated entries, kept privately).
The selection favours what was learned over what was built, and it includes the mistakes,
because several of the most useful results are corrections of earlier claims. Numbers are as
measured at the time; entry numbers (L*n*) refer to the private log.

**On the labels behind every accuracy figure below.** As far as the project's records show, every
label set (deduplication pairs, sector tags, state detection, the v2 event grade) was produced by
LLM agents (Claude subagents), not by a person. The agents were blind to the system's scores and
outputs, but their labels are one model's judgements, not human ground truth. The v2 grade used
two independent Claude Sonnet agents with a frozen prompt (κ = 0.89 on type); because they are the
same model, that agreement shows consistency, not freedom from a shared bias.

## 1. Event study: what the data does and does not show

**There is no reliable directional effect of scheduled macro events on Indian equity indices.**

- About 440 exploratory cells (instrument × event series × window) were tested. 6 were
  significant uncorrected, and **1 survived Benjamini–Hochberg**: India VIX over the RBI MPC
  window [−1, +1]. Under the opposite timing mapping nothing survives at all. With that many
  tests, one survivor is weak evidence. (L92, L95)
- Equity index reaction to RBI and FOMC decisions is essentially nil. RBI day 0 on the Nifty 50:
  mean z = +0.006, p = 0.97. No cell for any of the 11 equity indices clears 5% on both the
  parametric and the non-parametric test. (L92)
- Conditioning RBI on the decision is too thin to read: 8 hikes, 13 cuts and 39 holds. A
  negative mean on cuts has p = 0.18 at n = 13, and its sign is not interpretable. (L92)

**The two pre-registered hypotheses are underpowered.** India VIX tends to fall on FOMC day 0
(H1) and on RBI MPC day 0 (H2):

| | n | observed effect | minimum detectable effect (80% power) | power at the observed effect |
|---|---|---|---|---|
| H1 FOMC | 85 | −0.87 pp | 1.86 pp | ~35% |
| H2 RBI | 62 | −1.27 pp | 2.16 pp | ~40% |

The p-values are real and the direction is consistent. But at 35–40% power a detected effect is
systematically overestimated, and a replication would be expected to miss it more often than
not. Both are reported as limits of the sample, not as findings. (L94)

- **The RBI result is timing-sensitive.** RBI did not publish decision times for most meetings.
  Under the opposite timing mapping, p moves from 0.0008 to 0.79. Splitting by whether the time
  was published is confounded with era: 41 of the 43 inferred-time events fall after the last
  published-time meeting. (L92)
- **FOMC is the only series immune to the timing question,** because all FOMC times are
  published. It is also the weaker result. (L92)
- **The pre-2020 RBI null is uninformative.** At n = 20 the minimum detectable effect is
  3.91 pp, against an observed 0.36 pp. The data cannot say "no effect before 2020". (L94)
- FOMC also strengthens after 2020. That points, if anywhere, to a market-wide change in how
  Indian index options are priced around scheduled events, rather than to something specific to
  RBI. This is recorded as a hypothesis and has not been tested. (L93)

**The method was checked before its results were used.** On placebo dates the false-positive
rate was measured and found calibrated. When the effect was injected into the comparison set
instead of the events, detection moved from 2.2% to 35.8% at −1 pp and to 92.8% at −2 pp. So the
test responds to whichever side is shifted, and it is not passing for a trivial reason. A
look-ahead estimation window was also shown to produce better-behaved but wrong z-scores: the
z-score sd shrank from 1.364 to 1.052, because each event contributed to its own denominator.
(L94)

**A forward test is running** (`HYPOTHESES.md`, registered 2026-10-08, before any of its
events).
- **Rules:** the statistic, a one-sided Wilcoxon test, two alphas (0.001 at the n = 25 interim,
  0.05 at the n = 50 final) and the stopping rules are frozen. Entries are write-once in the
  database.
- **Status as of 2026-12-14:** n = 3 of the 25 needed for the interim look. Two values of d are
  negative and one is positive. No conclusion is drawn from three events.

## 2. Measurement discipline: instruments that could not fail

The most repeated lesson is that a measurement can look valid while being unable to fail.

- **A coverage figure that was 100% by construction.** Price coverage read 100.00% for all 12
  instruments. The trading calendar was derived from the same files, so a missing date became a
  "holiday". Measured against an independent calendar, the real gap is 127 weekdays, recorded as
  unrecoverable. (L87)
- **A null model that returned 0% at every setting.** The null for PIB release-ID adjacency
  shifted the ID while holding time fixed. That destroyed both alignments, so it returned 0.00%
  by construction and would have discarded a real signal. (L40)
- **An entity match rate that flattered the system.** One source showed a 67.2% match rate
  against 62.9% for the rest of the corpus. Every match was release-footer boilerplate or a
  three-letter-alias false positive; genuine coverage was about zero. (L28, L29)
- **An idempotency property that was never tested.** Reprocessing had been proven
  *deterministic* (byte-identical from empty) but never *idempotent*. It was not idempotent:
  derived rows that a re-run no longer produced survived forever, so every exclusion rule was
  additive in effect. The fix needed a test with a deliberate perturbation, because two paths
  that both start from correct data cannot detect retained incorrect data. (L37, L41)
- **An external dead-man switch that returned HTTP 200 and did not alert.** The end-to-end test
  failed: the integration held a placeholder instead of the real destination. It was fixed and
  re-verified by actually stopping the pings. (L89, L91)

The standing rule that came out of these: break the thing an instrument guards, confirm it goes
red, restore it, confirm it goes green, and report both directions.

## 3. Corrections of my own earlier claims

- **"PIB ingestion is silently dead."** It wasn't, and the weekly report was wrong on four
  counts. The causes:
  - One sampled log row was read as the feed's behaviour.
  - A counter was read before the work it counts had committed.
  - Two URLs were compared after stripping the parameter that distinguishes them.
  - A backfill conclusion inherited the first error.

  Since then, any claim that something is broken needs a second, independent method before it
  is reported. (L60, L62)
- **"Bundled changes reduced events."** Three changes were measured in one rebuild, and the
  apparent effect had the wrong sign. Re-run one variable at a time against the same snapshot,
  the attribution changed. Since then, every change whose effect is reported gets its own
  rebuild. (L54)
- **"Normal poll spacing."** An outage threshold of 2 hours, chosen without reference to the
  60-second poll interval, hid 85 hours of blind time; 219 gaps had been dismissed as normal.
  The threshold is now 15 minutes of global silence, and outages are recorded as facts. (L66)
- **A state-detection grade that was mis-specified.** The labeller saw less text than the rule
  did, so the grade measured the labelling, not the rule. (L51)

## 4. Data and sources

- **Corroboration needs publishers, not feeds.** After the corpus grew to 24 feeds, 228 stories
  had more than one source, but only 50 had more than one publisher. 78% of apparent
  corroboration was one newsroom's feeds agreeing with themselves. The schema now keeps the two
  counts separate. (L9)
- **Feed timestamps vary widely in quality.** Some government feeds carry no item timestamps at
  all, and the time is recovered from the linked release page. One publisher's release page
  leads its own RSS by about 6.5 minutes (447 s floor, polled every 60 s). An exchange feed's
  naive local times were silently misparsed by 5.5 hours in two successive parser bugs.
  - **Response:** every timestamp carries a trust level (`trusted` / `document` / `inferred` /
    `untrusted`).
  - Interpreted timestamps are versioned rather than overwritten.
  - 111 affected rows were corrected without deleting anything. (L1, L102)
- **Some feeds have no identity of their own.** One exchange feed gives every item the same
  link, no guid, and rewrites every pubDate on each regeneration. With byte-level identity
  alone it stored 475 rows for 55 real items. A versioned content-identity rule collapses them
  correctly and treats a face-value change after a stock split as an update, not a new item. The
  test replays a synthetic feed of the same shape. (L107)
- **Rule-based text layers are blind to a language they have no vocabulary for.** One major
  government source is 100% Hindi. Every keyword layer is English, so that source is invisible
  to tagging and state detection. This is stated beside every coverage figure, not fixed by
  assumption. (L28)

## 5. Deduplication and event linking

- The STORY layer deliberately under-merges. The precision/recall curve was measured on 148
  cross-publisher pairs labelled by an LLM agent, with the labeller blind to the similarity
  scores, a stratified sample, and reweighting by band population. When the original pair key
  was lost, the set was relabelled by an agent that could not be kept from knowing the purpose,
  so figures from the replacement may favour the system by an unknown amount. The threshold moved from 0.58 to 0.60
  on that evidence. (L20)
- A gated-out pair left no trace at all. That contradicts the design principle that an
  uncertain link should be recorded as a candidate, not dropped. It was found and documented
  as a known gap. (L44)

## 6. Operations

- **Host choice.** A months-long run on a laptop failed in two ways:
  - The project folder was in iCloud-synced storage, which evicted 68 source files to
    cloud-only stubs. (L57)
  - The daemon was a child of a shell that was reaped under memory pressure, and ingestion
    stopped for 6.4 days.

  The daemon now runs under systemd on a small cloud VM (1 GB RAM, 1/8 OCPU). A second machine
  holds the archive and does all heavy work. (L65, L72)
- **Reboot survival** was proven two ways: the unit is active, and the database received a poll
  row within 300 s. Kernel-update reboots since then have each cost a few minutes of ingestion
  with no crash restarts. (L72)
- **Backups and restore.**
  - The VM keeps hourly verified snapshots.
  - The archive machine pulls append-only deltas and rebuilds and verifies the corpus weekly.
  - A deliberate "drop one delta" mode must turn the check red. (L75, L98, L103)
- **Disaster recovery** from a bare host to ingesting was measured at 2 min 52 s on a scratch
  VM; running it found seven faults. The real exposure is noticing the failure, not recovering
  from it. (L79)
- **Alarm thresholds** are measured rather than guessed. Each one cites the distribution it came
  from. An earlier guessed threshold flagged three healthy feeds as degraded. (L74, project rules)
