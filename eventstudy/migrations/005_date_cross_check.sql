-- Whether the row's DATE was confirmed against the source independently of the collector.
--
-- Distinct from quote_verbatim, which is about the quote. For US CPI the two separate: bls.gov
-- refuses direct download, so 115 of 128 quotes came through a summarising fetch tool and cannot be
-- called verbatim -- but every one of those 115 dates WAS confirmed, because BLS archive URLs
-- encode the release date (cpi_MMDDYYYY.htm) and each page's embargo line names that same date.
-- A probe of 10 neighbouring dates (+/-1 day on five releases) returned 404 for all ten, which is
-- what establishes that the URL pattern pins the date rather than merely existing.
--
-- The date is what the day-0 mapping depends on, so confirming it matters more here than
-- confirming the wording of the quote.
ALTER TABLE macro_events ADD COLUMN date_cross_checked INTEGER NOT NULL DEFAULT 0
    CHECK (date_cross_checked IN (0, 1));
