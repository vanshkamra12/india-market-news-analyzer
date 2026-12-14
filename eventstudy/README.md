# eventstudy — how Indian markets move around scheduled macro events

A separate module from the ingestion daemon, with three hard boundaries:

1. **It runs on the Mac, never on the VM.** `scripts/deploy_vm.sh` syncs an explicit file list and
   `eventstudy/` is not on it, so this code cannot reach the ingestion host.
2. **It never writes to the news database.** It opens a *snapshot* read-only. Its own data lives in
   `eventstudy/data/eventstudy.db`.
3. **It is measurement, not prediction.** No signals, no forecasts, no surprise-vs-consensus.

The news corpus is not used at all in v1. Event times come from official calendars, because a
scheduled event's t0 is known exactly and does not depend on the t0-trust work still open.

## Why the event calendar lives here and not in `scheduled_events`

The news DB's `scheduled_events` is the linker's forward-looking calendar and has no outcome
columns. Backfilling a decade of history into the live corpus would be a write to the news DB,
which this module is forbidden to make, and would change the linker's calendar-matching inputs in
the same move — two changes at once, in the table the linker reads. So history lives here, in
`macro_events`, which reuses `scheduled_events`' provenance discipline and adds the outcome.

Exporting these rows into `scheduled_events` later is a separate, deliberate change with its own
rebuild, if it is ever wanted.

## Hypotheses are pre-registered

`HYPOTHESES.md` at the repo root declares the two primary hypotheses (both about India VIX) as of 2026-10-08, and declares the rest of the grid exploratory and reportable only under a Benjamini-Hochberg correction. Read it before reading any result.
