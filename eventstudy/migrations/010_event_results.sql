-- Per-event, per-instrument, per-window results. Stored rather than computed on the fly so that
-- aggregation is a query over data, the default and opposite timing mappings can be compared
-- directly, and a later placebo run can be held against the same rows.
CREATE TABLE event_results (
    id             INTEGER PRIMARY KEY,
    event_id       INTEGER NOT NULL REFERENCES macro_events(id),
    mapping_mode   TEXT NOT NULL CHECK (mapping_mode IN ('default', 'opposite')),
    instrument_id  INTEGER NOT NULL REFERENCES instruments(id),
    window_label   TEXT NOT NULL,
    lo             INTEGER NOT NULL,
    hi             INTEGER NOT NULL,
    day0           TEXT NOT NULL,

    cum_pct        REAL,          -- realised cumulative return over the window
    expected_pct   REAL,          -- estimation-window mean daily return x window length
    sd_cum         REAL,          -- estimation-window daily sd x sqrt(window length)
    z              REAL,          -- (cum - expected) / sd_cum
    est_n          INTEGER,       -- clean daily returns the estimate rests on

    -- Sector relative to Nifty 50: the difference series, z-scored against the DIFFERENCE's own
    -- volatility. z-scoring the two legs separately and subtracting would be wrong, because sector
    -- and benchmark returns are strongly correlated and the difference is far less volatile than
    -- either.
    rel_cum_pct    REAL,
    rel_sd_cum     REAL,
    rel_z          REAL,

    usable         INTEGER NOT NULL CHECK (usable IN (0, 1)),
    reason         TEXT,
    UNIQUE (event_id, mapping_mode, instrument_id, window_label)
);
CREATE INDEX idx_results_lookup ON event_results (mapping_mode, window_label, instrument_id, usable);
