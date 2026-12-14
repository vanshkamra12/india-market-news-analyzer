-- Scheduled macro events with their outcomes, from official sources only.
--
-- Provenance discipline is inherited from scheduled_events: every row names the URL it came from
-- and carries a verbatim quote, and a row whose announcement time was never published must say so
-- rather than silently adopt a convention. The whole point of restricting v1 to SCHEDULED events
-- is that t0 is known exactly; a guessed time would throw that away.

CREATE TABLE macro_events (
    id               INTEGER PRIMARY KEY,
    series           TEXT NOT NULL CHECK (series IN
                        ('rbi_mpc', 'fomc', 'us_cpi', 'india_cpi', 'india_gdp')),
    label            TEXT NOT NULL,
    reference_period TEXT,

    -- The announcement instant in UTC, derived from the local time and tz_label below with real
    -- zoneinfo, never by adding a fixed offset. A fixed offset is wrong for half of every US year
    -- and would shift FOMC and US CPI events across the Indian date boundary -- which is exactly
    -- the day-0 mapping this module depends on.
    announced_at_utc TEXT NOT NULL,

    -- Kept as the source stated them, so the conversion can be re-derived and audited.
    announce_date_local TEXT NOT NULL,
    announce_time_local TEXT,
    tz_label         TEXT NOT NULL,

    -- 'exact' when the source published a time; 'date_only' when it did not. A date_only event
    -- cannot be mapped to an Indian trading day without an assumption, so step 3 reports it as
    -- ambiguous instead of guessing.
    time_precision   TEXT NOT NULL CHECK (time_precision IN ('exact', 'date_only')),
    uncertainty_sec  INTEGER,

    off_cycle        INTEGER NOT NULL DEFAULT 0 CHECK (off_cycle IN (0, 1)),
    rescheduled      INTEGER NOT NULL DEFAULT 0 CHECK (rescheduled IN (0, 1)),

    -- Outcome, for the rate-decision series. NULL for data releases.
    decision         TEXT CHECK (decision IS NULL OR decision IN ('hike', 'cut', 'hold')),
    bps              INTEGER,
    rate_after       REAL,
    stance           TEXT,
    release_kind     TEXT,

    source_url       TEXT NOT NULL,
    source_quote     TEXT,
    verified_at      TEXT NOT NULL,
    created_at       TEXT NOT NULL,

    UNIQUE (series, announced_at_utc, label),

    -- Paired-value discipline, as with t0_uncertainty_sec: a date-only row without an error bar is
    -- a false precision claim, and an exact row with one is meaningless.
    CHECK ((time_precision = 'date_only' AND uncertainty_sec IS NOT NULL AND announce_time_local IS NULL)
        OR (time_precision = 'exact'     AND uncertainty_sec IS NULL     AND announce_time_local IS NOT NULL)),

    -- A decision without a bps figure, or a bps figure without a decision, is half a fact.
    CHECK ((decision IS NULL AND bps IS NULL) OR (decision IS NOT NULL AND bps IS NOT NULL)),
    -- A hold that moved rates, or a hike that did not, is a data error and must not be storable.
    CHECK (decision IS NULL
        OR (decision = 'hold' AND bps = 0)
        OR (decision = 'hike' AND bps > 0)
        OR (decision = 'cut'  AND bps < 0))
);

CREATE INDEX idx_macro_events_series_utc ON macro_events (series, announced_at_utc);

-- Every row's origin, kept so a later correction can be told from an original load.
CREATE TABLE macro_event_loads (
    id            INTEGER PRIMARY KEY,
    loaded_at     TEXT NOT NULL,
    source_file   TEXT NOT NULL,
    series        TEXT NOT NULL,
    rows_offered  INTEGER NOT NULL,
    rows_inserted INTEGER NOT NULL,
    rows_rejected INTEGER NOT NULL,
    reject_detail TEXT
);
