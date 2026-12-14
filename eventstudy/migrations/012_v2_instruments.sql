-- v2 (unscheduled corpus events -> sector indices) needs sectors v1 never held. Every one of them is
-- already in the stored official daily files (raw_snapshots): ind_close_all_*.csv lists every NSE
-- index, so this adds instruments and re-derives prices from bytes already on disk -- no new source.
--
-- in_v1 = 0 on all of them. study.run and study.aggregate read only in_v1 = 1, so the v1 grid and
-- its Benjamini-Hochberg family are unchanged by this migration.
--
-- History starts where the index first appears in our files, not at its launch date. Indices that
-- appear in 2026 (Cement, Telecommunications, Capital Goods) are held anyway; the estimation window's
-- 150-clean-return minimum decides per event whether they are usable, as it does for every series.
INSERT INTO instruments (canonical, kind, in_v1) VALUES
    ('Nifty Oil & Gas',                 'sector', 0),
    ('Nifty Media',                     'sector', 0),
    ('Nifty Infrastructure',            'sector', 0),
    ('Nifty Capital Markets',           'sector', 0),
    ('Nifty India Defence',             'sector', 0),
    ('Nifty Commodities',               'sector', 0),
    ('Nifty PSE',                       'sector', 0),
    ('Nifty CPSE',                      'sector', 0),
    ('Nifty Private Bank',              'sector', 0),
    ('Nifty Healthcare Index',          'sector', 0),
    ('Nifty Consumer Durables',         'sector', 0),
    ('Nifty Chemicals',                 'sector', 0),
    ('Nifty Transportation & Logistics','sector', 0),
    ('Nifty Cement',                    'sector', 0),
    ('Nifty Telecommunications',        'sector', 0),
    ('Nifty Capital Goods',             'sector', 0);

-- The November 2015 rename, for the four of these that existed under CNX names. Continuity across
-- each handover is checked empirically by validate_prices.rename_continuity, not trusted.
INSERT INTO instrument_aliases (alias, instrument_id, note)
SELECT 'CNX Infrastructure', id, 'Nov 2015 rename' FROM instruments WHERE canonical = 'Nifty Infrastructure';
INSERT INTO instrument_aliases (alias, instrument_id, note)
SELECT 'CNX Media', id, 'Nov 2015 rename' FROM instruments WHERE canonical = 'Nifty Media';
INSERT INTO instrument_aliases (alias, instrument_id, note)
SELECT 'CNX Commodities', id, 'Nov 2015 rename' FROM instruments WHERE canonical = 'Nifty Commodities';
INSERT INTO instrument_aliases (alias, instrument_id, note)
SELECT 'CNX PSE', id, 'Nov 2015 rename' FROM instruments WHERE canonical = 'Nifty PSE';
INSERT INTO instrument_aliases (alias, instrument_id, note)
SELECT 'CPSE', id, 'Nov 2015 rename' FROM instruments WHERE canonical = 'Nifty CPSE';
