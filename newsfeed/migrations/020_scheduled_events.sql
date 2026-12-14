-- Event 815 (the Fed rate hike) exposed a design gap larger than the regex it was blamed on.
--
-- The state machine was built for UNSCHEDULED policy -- the ethanol case, where nobody knows
-- the announcement is coming, it is rumoured, then announced. A Fed decision is SCHEDULED: the
-- date was public weeks ahead and the uncertainty was the OUTCOME, not the occurrence. So the
-- pre-decision articles on 14 September were previews, not rumours, and `warning_lead_sec`
-- measured against them would report when the first preview was written -- not information
-- leakage, which is the only thing that number is for.
--
-- Three consequences, all implemented here:
--   1. An event matched to a calendar entry takes t0_official FROM THE CALENDAR, with the
--      provenance recorded, rather than from whichever regex happened to fire.
--   2. Pre-announcement coverage of a scheduled event is `anticipated`, a new state. It does
--      NOT reuse `rumoured`, because rumoured asserts the occurrence itself was uncertain,
--      which is false here and would corrupt the one distinction the state machine exists to
--      draw.
--   3. `warning_lead_sec` is not computed for scheduled events at all. It is meaningful only
--      where the occurrence was not publicly known in advance.
--
-- Dates are sourced from official calendars and verified by fetching them, never from recall.
-- `source_url` and `verified_at` are NOT NULL precisely so an unsourced row cannot be added:
-- a calendar that is wrong is worse than no calendar, because it would silently overwrite a
-- correct regex-derived t0 with a confident wrong one.
CREATE TABLE scheduled_events (
    id              INTEGER PRIMARY KEY,
    series          TEXT NOT NULL,          -- fomc | rbi_mpc | us_cpi | india_cpi | india_gdp | union_budget
    label           TEXT NOT NULL,          -- the release name as the official source words it
    reference_period TEXT,                  -- e.g. "August 2026", "Q1 FY2026-27"; NULL where n/a
    scheduled_at_utc TEXT NOT NULL,         -- the official announcement instant, UTC
    -- 'exact' when the source published a time; 'date_only' when only a date was published and
    -- the time is a stated convention. A date_only entry must carry its uncertainty, the same
    -- rule the timestamp trust classes follow.
    time_precision  TEXT NOT NULL CHECK (time_precision IN ('exact', 'date_only')),
    uncertainty_sec INTEGER,
    tentative       INTEGER NOT NULL DEFAULT 0 CHECK (tentative IN (0, 1)),
    source_url      TEXT NOT NULL,
    source_quote    TEXT,
    verified_at     TEXT NOT NULL,
    created_at      TEXT NOT NULL,
    UNIQUE (series, scheduled_at_utc, label),
    -- A date-only entry without an error bar would be a false precision claim; an exact entry
    -- with one would be meaningless. Paired-value discipline, as with t0_uncertainty_sec.
    CHECK ((time_precision = 'date_only' AND uncertainty_sec IS NOT NULL)
        OR (time_precision = 'exact'     AND uncertainty_sec IS NULL))
);

CREATE INDEX idx_scheduled_events_at ON scheduled_events(scheduled_at_utc);
CREATE INDEX idx_scheduled_events_series ON scheduled_events(series);

-- Which events were matched to which calendar entry, and how. Separate table so the match is
-- reversible and auditable rather than a column mutated on `events`.
CREATE TABLE event_schedule_links (
    event_id        INTEGER NOT NULL REFERENCES events(id),
    scheduled_id    INTEGER NOT NULL REFERENCES scheduled_events(id),
    match_method    TEXT NOT NULL,          -- how it was matched, e.g. family_window
    matcher_version TEXT NOT NULL,
    created_at      TEXT NOT NULL,
    PRIMARY KEY (event_id, scheduled_id)
);

-- t0_official provenance. Previously t0_official could only come from a state rule firing, so
-- there was no way to say "this came from the official calendar" -- and no way to tell a
-- calendar-derived t0 from a regex-derived one when auditing.
ALTER TABLE events ADD COLUMN t0_official_source TEXT
    CHECK (t0_official_source IS NULL OR t0_official_source IN ('state_rule', 'calendar'));
-- Scheduled events do not get a warning lead. Recording the reason keeps the absence
-- interpretable instead of looking like a missing computation.
ALTER TABLE events ADD COLUMN warning_lead_suppressed_reason TEXT;
