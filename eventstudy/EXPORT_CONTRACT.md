# F&O data export — contract v1 (`schema_version` 1.0.0)

Producer: `eventstudy/fo_export.py`. It runs on the Mac only, from snapshots, and is read-only on
every input. The consumer gets files only, with no database or VM access.
Verified by `tests/fo_export_test.py`.

## Delivery

One directory holding these four files:
- `scheduled_events.parquet`
- `outages.parquet`
- `daily_indices.parquet`
- `manifest.json`

Parquet details:
- zstd compression;
- every timestamp is Arrow `timestamp[ms, tz=UTC]`;
- dates are `date32`;
- IST appears only in columns named `*_ist_display`, as text for humans.

`manifest.json` holds:
- `schema_version`;
- `export_id`: derived from the file hashes, so the same content gives the same id;
- `created_at`: the only wall-clock field;
- `as_of`: the outage watermark, the last price date and the last calendar verification;
- per file, its `rows` and `sha256`.

**Reproducible:** the same inputs give byte-identical files and the same `export_id`.

**Any change to a column is a new `schema_version`.** Additive changes bump the minor version;
renames and removals bump the major version.

## scheduled_events — one row per official macro event

`event_id` is `<family>:<scheduled_date_local>`. For example, `rbi_mpc:2024-02-08`.
- It is stable for released events.
- For `status = tentative` it is provisional, because a tentative date can move.

Families:
- `rbi_mpc`
- `fomc`
- `us_cpi`
- `india_cpi`
- `india_gdp`

Status: `released`, `scheduled` or `tentative`. It is set against the export's own watermark
(`as_of.outages_watermark_utc`, the last poll in the news snapshot), never the wall clock, so the same
inputs give the same status:
- `released`: a calendar row whose announcement instant is at or before the watermark;
- `scheduled`: a date after the watermark;
- `tentative`: a date after the watermark that the issuer calls tentative (the Fed's "tentative until
  confirmed"). `tentative` is then true as well.

A date that is both on the calendar and on the forward schedule is one row: the calendar's, carrying
the schedule's tentative flag. `event_id` is unique; the producer refuses to write a duplicate.

| column | meaning |
|---|---|
| `official_source`, `doc_url`, `doc_id`, `source_quote` | the issuer, the official page, and its id where the URL carries one (e.g. `prid=57275`) |
| `scheduled_date_local`, `tz_label` | the issuer's own date and time zone |
| `public_t0_utc` | **the moment the release was public, as stated by an official source.** NULL unless the time is evidenced. |
| `t0_precision` | `exact_minute`, `window` (official bounds, no point time) or `date_only` |
| `t0_trust` | `trusted` (an official stated time) or `inferred` (the date only) |
| `timing_provenance` | `published` or `inferred` |
| `t0_basis` | `official_stated_time` (released), `official_schedule` (not yet released at the watermark) or `official_release_evidence` (verified research); NULL when there is no t0 |
| `t0_evidence_url` | the official page that states the time |
| `t0_note` | why a known-but-unevidenced time was not exported |
| `t0_lower_utc`, `t0_upper_utc`, `t0_uncertainty_sec` | the interval in which the release happened. Exact: [t0, t0+60s), 60s. Window: the evidenced bounds. Date only: the whole local day, 86400s. |
| `decision`, `bps`, `rate_after_pct` | `hike`/`cut`/`hold` and the signed change; for rbi_mpc and fomc only |
| `decision_available_at_utc` | equals `public_t0_utc`, because the decision is in that release. NULL whenever `public_t0_utc` is NULL. |
| `off_cycle`, `rescheduled`, `tentative`, `revision_note` | revisions and cancellations as recorded. No cancellation is on record in v1. |
| `schedule_published_at_utc`, `schedule_published_provenance`, `schedule_published_null_reason` | when the schedule itself first became public. **NULL on every row in v1**, because the calendar was backfilled in 2026 and the first-public date is not evidenced. The reason is given on each row. |

**Rules the producer enforces, and the check fails if broken:**
- A t0 is never taken from when *we* observed something.
- `check` fails if any exported t0 equals, to the millisecond, any of these:
  - an article's `fetched_at`;
  - a poll time;
  - a price-file download time;
  - a calendar row's `verified_at`.
- `check` also fails on:
  - a t0 whose basis is not official;
  - a t0 whose URL is not an official host;
  - a t0 on a date-only row;
  - a t0 that falls off its scheduled local date;
  - a window bound that equals an observation instant, falls off the date, or lacks official evidence.
- **RBI Aug 2023 – Aug 2026 is `window` for 17 of 19 meetings.** No official source states the release
  to the minute. RBI's own YouTube livestream of the Governor's statement gives a start and end to
  the second, about 09:45–10:00 to 10:23–10:41 IST. The decision is announced in that statement, so
  it was public inside the window. The stream start is not the speech start, so there is **no
  `public_t0_utc`**. 2024-02-08 and 2024-06-07 are date-only because the search was rate-limited.
  Evidence is in `release_time_evidence` (eventstudy migration 014) and
  `eventstudy/raw/release_evidence/`.
- The 19 RBI meetings from 2016–2020 carry a scheduled time (11:45 or 14:30 IST) in our records. It
  came from pre-announcement notices whose URLs were not recorded. They are exported as date-only,
  with that fact in `t0_note`.

## outages — recorded ingestion outages of the news corpus

| column | meaning |
|---|---|
| `outage_id` | a stable hash of (scope, start) |
| `scope`, `source_id` | `global` with NULL source, or `source` with the source key. v1 holds global outages only. |
| `start_utc`, `end_utc`, `duration_sec` | the last poll before the gap and the first poll after it |
| `detection_status` | `closed`, or `open_at_watermark` |
| `detected_from`, `cause` | the evidence is `fetch_log`, meaning silences of 15 minutes or more with no poll |
| `export_watermark_utc` | the last poll in the snapshot. Nothing after it is known. |

An outage still in progress at the watermark cannot be seen, because a daemon cannot record its own
silence. Treat time after `export_watermark_utc` as unknown.

## daily_indices — official NSE index closes

| column | meaning |
|---|---|
| `index_id`, `index_name`, `kind` | e.g. `NIFTY_BANK`. `kind` is `broad`, `sector` or `volatility` (INDIA_VIX). |
| `trade_date`, `official_close` | the closing value from NSE Indices Ltd's daily file |
| `source`, `source_name_printed`, `source_file_sha256` | the official file and the name printed in it (e.g. `CNX Nifty` before Nov 2015) |
| `is_missing`, `missing_reason` | **missing stays missing.** The close is NULL, never filled. |

Rows exist for every day the official archive has a file, within each index's first-to-last span.
Missing values appear in two forms:
- **An index absent from an existing file:** `missing_reason = index absent from that day's official file`. Healthcare has 5 such days in 2021.
- **A hole in the official archive:** 127 weekdays in 2015–2018, falling in runs longer than 3 weekdays. `missing_reason = official archive hole`.

A weekday with no file in a run of 3 or fewer is treated as an NSE holiday and gets no row. That is
not checked against an NSE holiday list.

**Closing-time facts the consumer needs** (verified from NSE circulars; see NOTES L110):
- The cash index close is computed from constituents' closing prices.
- **Up to 2026-07-31:** continuous trading ended at 15:30. The closing price used NSE's existing
  mechanism, NSE/CMTR/67774 §3.4, which is cited by 73362 but not fetched here. It is widely
  described as a VWAP of the last 30 minutes, but that description is not verified in this export's
  evidence.
- **From 2026-08-03:** stocks that have derivatives set their close in a Closing Auction Session
  (NSE/CMTR/73362):
  - the auction price is the close (circular §5.1.1), and its reference price is the 15:00–15:15
    VWAP (§2.1);
  - per NSE's CAS product page, continuous trading for those stocks ends at 15:15, the auction runs
    15:15–15:35, and order entry ends with a random close in its last two minutes, at about
    15:28–15:30. **These figures were read from a search excerpt of that page; fetching the page
    directly was blocked.**
- F&O normal trading ends at 15:40 from 2026-08-03 (NSE/FAOP/75472).
- India VIX is computed from NIFTY option prices. Its close plausibly follows the F&O session rather
  than the cash one. **That is an inference, not verified from NSE.**

**Out of scope:** expiry, strike and lot-size conventions. They belong to the consumer.
