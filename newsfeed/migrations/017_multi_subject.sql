-- Two separate failures in the week-38 report turned out to be one object: an article that
-- is not about one thing. 41% of the company-derived sector tagger's failures were
-- "Stocks to Watch" round-ups, where six companies are named and six sector claims are
-- asserted; and all five of the EVENT layer's false positives were daily "Rupee falls N
-- paise" reports merged across different days into a single event. A round-up is not six
-- sector claims and a daily rate report is not a multi-day event.
--
-- The flag is recorded, never used to drop an article: ARTICLE stays raw and append-only,
-- and a later change of mind about the threshold must be a reprocess, not a refetch. It
-- therefore lives in its own derived table rather than as a column on `articles`, which is
-- immutable by trigger, and it carries the tagger version that produced it so that
-- changing the patterns is a versioned reprocess like every other derived value.
--
-- `reason` is stored because the two consumers need to be reported on separately: the
-- suppression of sector tags and the reduction of event-link eligibility are different
-- claims and will move different numbers.
CREATE TABLE article_subjects (
    article_id      INTEGER PRIMARY KEY REFERENCES articles(id),
    multi_subject   INTEGER NOT NULL DEFAULT 0 CHECK (multi_subject IN (0, 1)),
    reason          TEXT,
    entity_count    INTEGER NOT NULL DEFAULT 0,
    tagger_version  TEXT NOT NULL,
    created_at      TEXT NOT NULL,
    CHECK ((multi_subject = 0 AND reason IS NULL) OR (multi_subject = 1 AND reason IS NOT NULL))
);

CREATE INDEX idx_article_subjects_flag ON article_subjects(multi_subject) WHERE multi_subject = 1;
CREATE INDEX idx_article_subjects_reason ON article_subjects(reason);
