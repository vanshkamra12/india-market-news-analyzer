-- The lag from announcement to day 0, and whether the event is studiable at all.
--
-- niftyindices.com's snapshot archive has holes: 127 weekdays missing in 7 runs across 2015, 2017
-- and 2018, including 42 consecutive weekdays in 2018. The trading calendar is derived from those
-- files, so a hole looks exactly like a holiday, and the day-0 rule happily maps an event inside a
-- hole to the next AVAILABLE day -- 56 days later in the worst case (US CPI 2018-04-11 -> 2018-06-06).
-- Including that silently would attach two months of unrelated market movement to an event window.
--
-- `studiable` is stored rather than filtered at query time so that forgetting the filter is not
-- possible: every analysis selects on it, and the count of excluded events is visible in the data.
ALTER TABLE event_day0 ADD COLUMN lag_days INTEGER;
ALTER TABLE event_day0 ADD COLUMN studiable INTEGER NOT NULL DEFAULT 1
    CHECK (studiable IN (0, 1));
ALTER TABLE event_day0 ADD COLUMN exclusion_reason TEXT;
