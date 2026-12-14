-- Daily index levels, stored the same way the news corpus stores articles: an append-only record
-- of what was fetched, and a derived table parsed from it that can be rebuilt at will.

CREATE TABLE instruments (
    id        INTEGER PRIMARY KEY,
    canonical TEXT NOT NULL UNIQUE,
    kind      TEXT NOT NULL CHECK (kind IN ('broad', 'sector', 'volatility')),
    in_v1     INTEGER NOT NULL DEFAULT 1 CHECK (in_v1 IN (0, 1))
);

-- NSE renamed its indices in November 2015: the 2015 files say "CNX Nifty" and the 2016+ files say
-- "Nifty 50". A loader that matched only the modern names would silently return an empty 2015
-- rather than an error, so the old names are data, not a special case in code.
CREATE TABLE instrument_aliases (
    alias         TEXT PRIMARY KEY,
    instrument_id INTEGER NOT NULL REFERENCES instruments(id),
    note          TEXT
);

-- One row per calendar date REQUESTED, whether or not it turned out to be a trading day. That is
-- what makes the trading calendar derivable from evidence: a date is a trading day because a file
-- for it parsed, not because a holiday list said so.
--
-- http_status is recorded but is NOT the test. niftyindices.com returns HTTP 200 with a 78,910-byte
-- HTML error page for every non-trading day, byte-identical each time
-- (sha256 66cb37969a6c38c0...). A loader that trusted the status code would store error pages as
-- prices. The test is that the file parses as CSV AND its inner Index Date equals the date asked
-- for.
CREATE TABLE raw_snapshots (
    id             INTEGER PRIMARY KEY,
    requested_date TEXT NOT NULL UNIQUE,
    url            TEXT NOT NULL,
    http_status    INTEGER NOT NULL,
    bytes          INTEGER NOT NULL,
    sha256         TEXT NOT NULL,
    is_trading_day INTEGER NOT NULL CHECK (is_trading_day IN (0, 1)),
    inner_date     TEXT,
    index_rows     INTEGER,
    stored_path    TEXT,
    fetched_at     TEXT NOT NULL,
    CHECK ((is_trading_day = 1 AND inner_date IS NOT NULL AND stored_path IS NOT NULL)
        OR (is_trading_day = 0 AND inner_date IS NULL     AND stored_path IS NULL))
);

-- Append-only, enforced, not by convention. A re-fetch that disagreed with what we already stored
-- would be a finding to investigate, not an update to apply silently.
CREATE TRIGGER trg_raw_snapshots_no_update BEFORE UPDATE ON raw_snapshots
BEGIN
    SELECT RAISE(ABORT, 'raw_snapshots is append-only: UPDATE forbidden');
END;
CREATE TRIGGER trg_raw_snapshots_no_delete BEFORE DELETE ON raw_snapshots
BEGIN
    SELECT RAISE(ABORT, 'raw_snapshots is append-only: DELETE forbidden');
END;

-- Derived from raw_snapshots; safe to rebuild.
CREATE TABLE prices (
    id              INTEGER PRIMARY KEY,
    instrument_id   INTEGER NOT NULL REFERENCES instruments(id),
    trade_date      TEXT NOT NULL,
    open            REAL,
    high            REAL,
    low             REAL,
    close           REAL NOT NULL,
    volume          REAL,
    turnover_cr     REAL,
    source_name     TEXT NOT NULL,     -- the name as printed that day, e.g. "CNX Nifty"
    raw_snapshot_id INTEGER NOT NULL REFERENCES raw_snapshots(id),
    UNIQUE (instrument_id, trade_date),
    -- An index level of zero or less is not a level; a high below a low is a parse error.
    CHECK (close > 0),
    CHECK (high IS NULL OR low IS NULL OR high >= low)
);
CREATE INDEX idx_prices_date ON prices (trade_date);

INSERT INTO instruments (canonical, kind) VALUES
    ('Nifty 50', 'broad'),
    ('Nifty Bank', 'sector'),
    ('Nifty IT', 'sector'),
    ('Nifty Pharma', 'sector'),
    ('Nifty Auto', 'sector'),
    ('Nifty FMCG', 'sector'),
    ('Nifty Metal', 'sector'),
    ('Nifty Realty', 'sector'),
    ('Nifty PSU Bank', 'sector'),
    ('Nifty Financial Services', 'sector'),
    ('Nifty Energy', 'sector'),
    ('India VIX', 'volatility');

INSERT INTO instrument_aliases (alias, instrument_id, note)
SELECT a.alias, i.id, a.note FROM instruments i JOIN (
    SELECT 'CNX Nifty'    AS alias, 'Nifty 50'                 AS canon, 'pre-Nov-2015 name' AS note UNION ALL
    SELECT 'CNX Bank',          'Nifty Bank',               'pre-Nov-2015 name' UNION ALL
    SELECT 'CNX IT',            'Nifty IT',                 'pre-Nov-2015 name' UNION ALL
    SELECT 'CNX Pharma',        'Nifty Pharma',             'pre-Nov-2015 name' UNION ALL
    SELECT 'CNX Auto',          'Nifty Auto',               'pre-Nov-2015 name' UNION ALL
    SELECT 'CNX FMCG',          'Nifty FMCG',               'pre-Nov-2015 name' UNION ALL
    SELECT 'CNX Metal',         'Nifty Metal',              'pre-Nov-2015 name' UNION ALL
    SELECT 'CNX Realty',        'Nifty Realty',             'pre-Nov-2015 name' UNION ALL
    SELECT 'CNX PSU Bank',      'Nifty PSU Bank',           'pre-Nov-2015 name' UNION ALL
    SELECT 'CNX Finance',       'Nifty Financial Services', 'pre-Nov-2015 name; mapping checked by level continuity across the rename' UNION ALL
    SELECT 'CNX Energy',        'Nifty Energy',             'pre-Nov-2015 name'
) a ON a.canon = i.canonical;
