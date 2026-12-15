# newsfeed: deterministic news ingestion and an event study for Indian markets

## Highlights

- **222,168 articles from 47 public feeds** (regulators, exchanges, central banks, financial
  press), ingested from 2 Sep to 14 Dec 2026 by a daemon on a 1 GB cloud VM.
- **New items on official feeds are stored within about one poll cycle.** The tier-0 feeds
  (government, RBI, SEBI, Fed, ECB) are polled about every 60 s. The median time from our
  previous poll of a feed to storing a new item is 61 s (7,485 items, 91% of them from PIB; two
  independent calculations agree). That figure is bounded by the poll interval; it is not the
  time since publication. Feeds can lag the publisher's own site: PIB's release pages appeared
  about 7.5 minutes (447 s) before we stored the item, and at most 60 s of that was our polling
  (measured early in the project).
- **No LLM or ML in the pipeline.** Every tagger, matcher and linker is a keyword, a regular
  expression or arithmetic, so a rerun gives the same output.
- **23 test suites**, run in CI with no data. A check that needs the private corpus prints
  `[SKIP]` with its reason; it never passes silently.
- **A pre-registered forward test** (registered 2026-10-08, rules frozen, entries write-once)
  stands at 3 of the 25 events needed for its first look. It has no conclusion yet.
- **Headline result: no reliable effect.** Of about 440 cells tested, one survived correction
  for multiple testing (India VIX around RBI decisions), and that effect is underpowered (~40%).

## Why I built this

I started with one question: when news breaks, can you trace how it reaches stock prices? My example was ethanol: raise the blending target, more sugarcane goes into ethanol, less sugar reaches the market, and sugar companies feel it. Building this taught me that the hard part isn't calling a headline bullish or bearish; any model can do that. The hard part is knowing exactly when news became public, and how markets actually reacted in the past. The results surprised me. Indian indices showed no reliable direction on RBI or Fed days, the one promising effect (India VIX falling on those days) is too weak to prove yet, and only about 15% of the "events" my system flagged automatically turned out to be real. So instead of claiming an edge, I pre-registered a forward test and am letting future events decide.

## What it is

A personal research project with two parts:

1. **`newsfeed/`** is a terminal-only daemon that polls about 47 public RSS/Atom feeds: Indian
   and global regulators, exchanges, central banks, and the financial press. It stores every
   item immutably, deduplicates items into stories, and links stories into real-world events.
   There is no LLM, no ML and no model inference anywhere in it. Every tagger, matcher, linker
   and scorer is a keyword, a regular expression or arithmetic, so a second run over the same
   input gives the same output. LLMs were used only offline, to label evaluation samples (see
   [Who produced the evaluation labels](#who-produced-the-evaluation-labels)), never in the
   pipeline.
2. **`eventstudy/`** measures how Indian indices (the Nifty 50, sector indices and India VIX)
   moved around scheduled macro events: RBI MPC decisions, FOMC decisions, and US and Indian
   CPI and GDP releases. The hypotheses were registered before testing.

It produces **no trading signals, predictions or advice**, and no sentiment scores.

## Architecture

```mermaid
flowchart LR
    subgraph VM["Ingestion host (cloud VM, 1 GB RAM, systemd)"]
        F["~47 public feeds"] -->|poll, per-source cadence| D["daemon"]
        D --> A[("ARTICLE<br/>raw bytes, immutable,<br/>append-only")]
        A --> S[("STORY<br/>dedup: text similarity,<br/>hours-scale window")]
        S --> E[("EVENT<br/>entity + supergroup +<br/>continuity, never text")]
        D --> L[("fetch_log, outages,<br/>source health")]
        AL["alerts (5 min)"] -.reads.-> L
        AL -->|push| N(["phone"])
        D --> B["hourly verified backups"]
    end
    subgraph MAC["Analysis host (laptop)"]
        P["pull_archive: base + deltas"] --> R["rebuild + verify<br/>(digest vs VM)"]
        R --> T["tests, reprocessing,<br/>grading, rebuilds"]
        ES["eventstudy"] --> PR[("index prices,<br/>macro calendar")]
        W["mac_watch (30 min)"] -.probes.-> D
    end
    B -->|ssh| P
    HC(["external dead-man"]) -.no ping, alert.-> N
```

Three layers, never collapsed:
- **ARTICLE** holds the bytes as fetched.
- **STORY** groups copies of the same report.
- **EVENT** groups stories about the same real-world occurrence. It is linked by entities and
  continuity, never by text similarity.

The ingestion host is the only writer. All heavy work runs on the analysis host, against a
verified copy of the corpus.

## Design principles

- **Deterministic and reproducible.** No inference. A second run over the same input gives the
  same output, and changing a normaliser is a reprocess, not a rebuild.
- **Invariants live in the schema, not in convention.** Immutability and write-once columns are
  SQLite triggers, derived counts are maintained by triggers, and categorical fields have CHECK
  constraints. The config loader rejects a file that parses but cannot be correct.
- **Two identities.** `fetch_identity` is a plain SHA-256 of the stored bytes and is the only
  idempotency guard. Everything normalised lives in a separate, versioned table.
- **Error asymmetry.** Wrongly merging two events cannot be undone; failing to merge them is
  cheap. Uncertain links are recorded as candidates with a confidence and left unresolved.
- **Timestamps carry provenance:** `trusted` / `document` / `inferred` / `untrusted`.
  Interpreted times are versioned, never overwritten. Latency is reported as three numbers:
  the publisher's floor, our detection time, and the total.
- **Corroboration is counted in publishers, not feeds.** One newsroom filing the same story
  under four feeds is not four confirmations (see docs/FINDINGS.md §4).
- **No instrument is trusted until it has been shown to fail.** The rule is to break what a test,
  audit query, coverage metric or null model guards, confirm it goes red, restore it, and confirm
  it goes green. docs/FINDINGS.md §2 lists the instruments that looked valid but could not fail.
- **A claim that something is broken needs a second, independent method** before it is reported.
- **Pre-registration and blind grading.** Hypotheses are fixed before the data is examined.
  Graders never see the score they grade, and accuracy is never reported on the sample the rules
  were tuned against. The graders are LLM agents, not people (see below).

## Results

**There is no reliable directional effect.** Index reactions to RBI and FOMC decisions are
essentially nil. About 440 exploratory cells were tested; 6 were significant before correction,
and 1 survived Benjamini–Hochberg. With that many tests, one survivor is weak evidence.

**The India VIX effect is underpowered.** The two pre-registered hypotheses say India VIX falls
on FOMC day 0 (H1) and on RBI MPC day 0 (H2).

| | n | observed effect | minimum detectable effect (80% power) | power at the observed effect |
|---|---|---|---|---|
| H1 FOMC | 85 | −0.87 pp | 1.86 pp | ~35% |
| H2 RBI | 62 | −1.27 pp | 2.16 pp | ~40% |

Both effects are below what this sample can reliably detect. At 35–40% power a detected effect
is overestimated, and a replication would more likely than not miss it. The RBI result also
depends on assumed announcement times: RBI published none for most meetings, and under the
opposite timing mapping the result disappears. The pre-2020 RBI null is uninformative, with a
minimum detectable effect of 3.91 pp against an observed 0.36 pp.

**A forward test is running and has no conclusion.**
- **Registration:** filed on 2026-10-08, before any of its events. The statistic, test (a
  one-sided Wilcoxon), alphas and stopping rules are frozen, and entries are write-once.
- **Stopping points:** an interim look at n = 25 events (α = 0.001) and a final test at
  n = 50 (α = 0.05).
- **Status as of 2026-12-14:** n = 3 of 25. Two values of the statistic d are negative and one
  is positive. Three events are not evidence in either direction, and none is claimed.
- **Pace:** at about 14 scheduled events a year, the interim look falls around 2028.

The details are in [`HYPOTHESES.md`](HYPOTHESES.md) and [`docs/FINDINGS.md`](docs/FINDINGS.md).
FINDINGS also records the corrections of earlier claims, which are some of the most useful
results in the project.

### Who produced the evaluation labels

**Every label set in this project's records was produced by LLM agents (Claude subagents), not by
a person.** That covers the deduplication pairs behind the precision/recall curve, the sector-tag
and state-detection grades, and the v2 event grade. The agents saw the items but not the system's
scores or outputs, so the labels are blind to the system. They are still one model's judgements,
**not human ground truth**, and every accuracy or precision figure here inherits that limitation.

- **The v2 event grade** (`eventstudy/v2_grade.py`) uses two independent Claude Sonnet agents with
  a frozen prompt (`eventstudy/v2_grader_prompt.md`) and article text only. They agreed well
  (κ = 0.89 on type), but both are the same model, so agreement shows consistency between runs,
  not freedom from a bias they share.
- **The deduplication pair set** was relabelled by an agent working inside this project after the
  original key was lost. The scores were withheld, but the purpose of the exercise could not be,
  so figures from it may favour the system by an unknown amount.

## Running it

```sh
python3 -m venv .venv
./.venv/bin/pip install -r requirements.txt        # requirements-mac.txt adds pyarrow for exports
./.venv/bin/python -m tests.run_all                 # the test suite; needs no data
./newsfeed.sh config check                          # validate config.yaml
./newsfeed.sh db init                               # create an empty corpus at data/newsfeed.db
./newsfeed.sh run --duration 30m                    # poll the configured feeds
./newsfeed.sh dedup --rebuild                       # STORY layer
```

`tests/run_all.py` runs every suite in its own process and reports PASS, FAIL or SKIP per suite.
A check that needs data the repository does not ship prints `[SKIP]` with the reason, and its
suite exits 77 (the conventional "skipped" code). It never passes silently. On the analysis host,
`--require-data` turns any skip into a failure. The same command runs in GitHub Actions on every
push.

The VM scripts (`scripts/deploy_vm.sh`, `pull_archive.py`, `mac_watch.py`, `recover_vm.sh`) read
the host from `.vm_host` and the SSH key path from `.vm_key`. Both files are git-ignored; see
`scripts/vm_target.py`. Without them, the scripts stop with an error that names the missing file.

## What is not included, and how to get it yourself

None of the data is in this repository:

| Not included | Why | How to get it yourself |
|---|---|---|
| The article corpus, raw payloads, snapshots and archives (~220k articles) | Publisher content is copyrighted, and feed terms allow reading, not redistribution | Run the daemon. It polls the public feeds listed in `config.yaml`. Check each publisher's terms for your use. |
| Index and India VIX prices | NSE Indices data is subject to its terms of use | `eventstudy/prices.py` downloads the public daily snapshot files (`niftyindices.com/Daily_Snapshot/ind_close_all_DDMMYYYY.csv`) |
| Macro calendar evidence (RBI and FOMC release times, outcomes) | Derived from official pages and kept with per-row provenance in the local database | `eventstudy/calendar.py`, `eventstudy/verify_rbi.py`, from the RBI and Federal Reserve sites |
| Blind grading samples and labels (`eval/`) | They contain article text, and publishing them would end their usefulness as blind holdouts | Not reproducible by design; build your own holdout |
| Operational logs, alert state, host addresses | Operational, not research | n/a |

The NSE corporate-actions test uses a **synthetic** fixture with the same shape as the production
capture: 61 regenerations, 55 items, 475 rows and 3 face-value updates, with every company name
and date invented (`tests/fixtures/make_nse_ca_synthetic.py`).

## Layout

```
newsfeed/        daemon, fetch, ingest, dedup (STORY), eventlink (EVENT), tagging, migrations
eventstudy/      calendar, prices, returns, study, report, forward-test support
tests/           23 suites + run_all.py; fixtures are synthetic
scripts/         deploy, archive pull/verify, alerts, Mac-side watcher, disaster recovery
deploy/          systemd units and sshd hardening for the ingestion host
docs/            FINDINGS.md
HYPOTHESES.md    pre-registration and the forward test's frozen rules
ACCEPTANCE.md    acceptance criteria and their status
RECOVERY.md      bare-VM-to-ingesting runbook (measured at 2 min 52 s)
```

## How it was built

I built this with Claude Code as the coding agent. I came up with the idea and set the goals and constraints (measurement first, no AI inside the product, no trade signals), made the design decisions, set up and run the cloud server, backups and alerts, and directed and reviewed the testing. Most of the code was written by the agent under that direction.

## License

MIT. See [LICENSE](LICENSE).
