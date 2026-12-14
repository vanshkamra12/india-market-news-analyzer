-- Daily returns, derived, with cross-gap returns marked rather than removed.
--
-- The archive is missing 127 weekdays in 7 runs (2015, 2017, 2018; worst 42 consecutive weekdays
-- 2018-04-09..2018-06-05). A "daily return" computed from the last close before such a run to the
-- first close after it is not a daily return -- it is up to two months of movement wearing a one-day
-- label. There are exactly 7 of them per instrument, 84 in all, and each would be a large outlier
-- landing in whatever estimation window contains it, inflating the volatility denominator that every
-- z-score in this study divides by.
--
-- They are marked, not deleted, so the count is visible and no analysis can silently assume they
-- were handled.
CREATE TABLE returns (
    id            INTEGER PRIMARY KEY,
    instrument_id INTEGER NOT NULL REFERENCES instruments(id),
    trade_date    TEXT NOT NULL,
    prev_date     TEXT NOT NULL,
    span_days     INTEGER NOT NULL,       -- calendar days between the two observations
    ret_pct       REAL NOT NULL,
    log_ret       REAL NOT NULL,
    crosses_gap   INTEGER NOT NULL CHECK (crosses_gap IN (0, 1)),
    UNIQUE (instrument_id, trade_date)
);
CREATE INDEX idx_returns_inst_date ON returns (instrument_id, trade_date);
CREATE INDEX idx_returns_clean ON returns (instrument_id, crosses_gap, trade_date);
