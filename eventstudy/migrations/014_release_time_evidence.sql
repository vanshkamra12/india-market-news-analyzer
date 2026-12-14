-- Official evidence of WHEN a scheduled release became public, gathered after the calendar
-- (macro_events) was built. Kept separate so macro_events, which v1's registered study reads, is
-- untouched: this table feeds the F&O export only (eventstudy/fo_export.py).
--
-- First use (2026-11-03, NOTES L110): RBI MPC Aug 2023 - Aug 2026. No official source states the
-- decision's release to the minute. RBI's own YouTube livestream of the Governor's statement gives a
-- start and end to the second for 17 of 19 meetings; the decision is announced in that statement,
-- so it was public inside [stream start, stream end]. That is a WINDOW, not a t0.
--
-- precision: 'exact_minute' -> release_time_local set (an official source states the minute)
--            'window'       -> window_start_utc / window_end_utc set, release_time_local NULL
--            'date_only'    -> neither
CREATE TABLE release_time_evidence (
    id                  INTEGER PRIMARY KEY,
    series              TEXT    NOT NULL,
    decision_date_local TEXT    NOT NULL,
    precision           TEXT    NOT NULL CHECK (precision IN ('exact_minute', 'window', 'date_only')),
    release_time_local  TEXT,
    window_start_utc    TEXT,
    window_end_utc      TEXT,
    evidence_type       TEXT    NOT NULL,
    evidence_url        TEXT,
    evidence_quote      TEXT,
    verification        TEXT    NOT NULL,   -- how it was checked, in words
    verified            INTEGER NOT NULL CHECK (verified IN (0, 1)),
    notes               TEXT,
    recorded_at         TEXT    NOT NULL,
    UNIQUE (series, decision_date_local, evidence_type),
    CHECK ((precision = 'exact_minute' AND release_time_local IS NOT NULL AND window_start_utc IS NULL)
        OR (precision = 'window' AND release_time_local IS NULL AND window_start_utc IS NOT NULL
            AND window_end_utc IS NOT NULL AND window_end_utc > window_start_utc)
        OR (precision = 'date_only' AND release_time_local IS NULL AND window_start_utc IS NULL))
);
CREATE TRIGGER trg_release_time_evidence_no_update BEFORE UPDATE ON release_time_evidence
BEGIN
    SELECT RAISE(ABORT, 'release_time_evidence is append-only');
END;
CREATE TRIGGER trg_release_time_evidence_no_delete BEFORE DELETE ON release_time_evidence
BEGIN
    SELECT RAISE(ABORT, 'release_time_evidence is append-only');
END;
