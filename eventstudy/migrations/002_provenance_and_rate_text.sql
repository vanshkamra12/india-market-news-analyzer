-- Two additions the first real data load forced.
--
-- 1. quote_verbatim. The US CPI collection could not read bls.gov directly (curl gets 403), so
--    115 of 128 rows carry a source_quote that is a SUMMARY of the official page rather than text
--    copied from it. Thirteen rows were cross-checked against the per-release archive pages and
--    all matched, but that is 10% of the series. Recording the difference as data is the only
--    honest option: a quote that was paraphrased by a tool is weaker evidence than one that was
--    copied, and a column that says so can be filtered, counted and reported. Defaulting to 0
--    means "not proven verbatim" unless a loader asserts otherwise.
ALTER TABLE macro_events ADD COLUMN quote_verbatim INTEGER NOT NULL DEFAULT 0
    CHECK (quote_verbatim IN (0, 1));

-- 2. rate_after_text. The FOMC sets a target RANGE ("3.75-4.00"), not a point. Storing only a
--    midpoint in rate_after would silently discard the range, and the range is what the source
--    actually said.
ALTER TABLE macro_events ADD COLUMN rate_after_text TEXT;
