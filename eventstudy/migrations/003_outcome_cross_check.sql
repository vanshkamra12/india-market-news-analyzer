-- Whether a row's OUTCOME was checked against the source page independently of the collector.
--
-- The collector reported "every row quoted from its statement page". Checking that claim found
-- 87/87 quotes genuinely verbatim -- but only after two bugs in the checker itself were fixed, and
-- the second of those bugs had read a DISSENTING governor's preferred rate as the committee's
-- decision. A row that has been cross-checked against its own source is stronger evidence than one
-- that has not, and the difference belongs in the data rather than in a report nobody re-reads.
ALTER TABLE macro_events ADD COLUMN outcome_cross_checked INTEGER NOT NULL DEFAULT 0
    CHECK (outcome_cross_checked IN (0, 1));
