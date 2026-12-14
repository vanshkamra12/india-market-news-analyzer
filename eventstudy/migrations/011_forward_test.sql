-- The forward test. Out-of-sample data is the only clean way to settle an underpowered result, so
-- these tables are append-only in spirit and the method that reads them is frozen by HYPOTHESES.md.

CREATE TABLE forward_events (
    id            INTEGER PRIMARY KEY,
    series        TEXT NOT NULL CHECK (series IN ('rbi_mpc', 'fomc')),
    announce_date_local TEXT NOT NULL,
    announce_time_local TEXT,            -- NULL where the source publishes none
    tz_label      TEXT NOT NULL,
    tentative     INTEGER NOT NULL DEFAULT 0 CHECK (tentative IN (0, 1)),
    source_url    TEXT NOT NULL,
    source_quote  TEXT,
    added_at      TEXT NOT NULL,
    UNIQUE (series, announce_date_local)
);

-- One row per event once its day 0 has prices. Written once and never revised: a forward test whose
-- entries can be edited after the fact is not a forward test.
CREATE TABLE forward_log (
    id             INTEGER PRIMARY KEY,
    forward_event_id INTEGER NOT NULL REFERENCES forward_events(id),
    series         TEXT NOT NULL,
    announce_date_local TEXT NOT NULL,
    day0           TEXT NOT NULL,
    timing_basis   TEXT NOT NULL,
    vix_prev       REAL NOT NULL,
    vix_day0       REAL NOT NULL,
    vix_change_pct REAL NOT NULL,
    baseline_median_pct REAL NOT NULL,   -- median non-event change over the prior 250 trading days
    baseline_n     INTEGER NOT NULL,
    d_pp           REAL NOT NULL,        -- the registered statistic: change - baseline median
    logged_at      TEXT NOT NULL,
    UNIQUE (forward_event_id)
);
CREATE TRIGGER trg_forward_log_no_update BEFORE UPDATE ON forward_log
BEGIN
    SELECT RAISE(ABORT, 'forward_log is write-once: a forward test whose entries can be revised after the fact is not a forward test');
END;
CREATE TRIGGER trg_forward_log_no_delete BEFORE DELETE ON forward_log
BEGIN
    SELECT RAISE(ABORT, 'forward_log is write-once: DELETE forbidden');
END;
