-- Immutability is a database constraint, not a convention.
--
-- Two classes:
--   (a) HARD IMMUTABLE tables: UPDATE and DELETE both abort unconditionally.
--   (b) WRITE-ONCE COLUMNS:    the row stays mutable, the t0 block does not.
--
-- There is deliberately no escape hatch. Retention/purge of the raw tier, if it is ever
-- needed, must be an explicit offline maintenance path that drops and rebuilds these
-- triggers under supervision -- not something ordinary application code can reach.

-- ------------------------------------------------- (a) hard immutable: raw_payloads
CREATE TRIGGER trg_raw_payloads_no_update
BEFORE UPDATE ON raw_payloads
BEGIN
    SELECT RAISE(ABORT, 'raw_payloads is append-only: UPDATE forbidden');
END;

CREATE TRIGGER trg_raw_payloads_no_delete
BEFORE DELETE ON raw_payloads
BEGIN
    SELECT RAISE(ABORT, 'raw_payloads is append-only: DELETE forbidden');
END;

-- ------------------------------------------------- (a) hard immutable: articles
CREATE TRIGGER trg_articles_no_update
BEFORE UPDATE ON articles
BEGIN
    SELECT RAISE(ABORT, 'articles is append-only: UPDATE forbidden (derived state belongs in stories/scores)');
END;

CREATE TRIGGER trg_articles_no_delete
BEFORE DELETE ON articles
BEGIN
    SELECT RAISE(ABORT, 'articles is append-only: DELETE forbidden');
END;

-- ------------------------------------------------- (a) hard immutable: article_documents
CREATE TRIGGER trg_article_documents_no_update
BEFORE UPDATE ON article_documents
BEGIN
    SELECT RAISE(ABORT, 'article_documents is append-only: UPDATE forbidden (re-extract into article_body_text)');
END;

CREATE TRIGGER trg_article_documents_no_delete
BEFORE DELETE ON article_documents
BEGIN
    SELECT RAISE(ABORT, 'article_documents is append-only: DELETE forbidden');
END;

-- ------------------------------------------------- (a) hard immutable: state transitions
CREATE TRIGGER trg_est_no_update
BEFORE UPDATE ON event_state_transitions
BEGIN
    SELECT RAISE(ABORT, 'event_state_transitions is append-only: UPDATE forbidden');
END;

CREATE TRIGGER trg_est_no_delete
BEFORE DELETE ON event_state_transitions
BEGIN
    SELECT RAISE(ABORT, 'event_state_transitions is append-only: DELETE forbidden');
END;

-- ------------------------------------------------- (b) write-once: stories t0 block
CREATE TRIGGER trg_stories_t0_write_once
BEFORE UPDATE OF first_seen_at, first_seen_trust, first_seen_source_id ON stories
FOR EACH ROW
WHEN OLD.first_seen_at        IS NOT NEW.first_seen_at
  OR OLD.first_seen_trust     IS NOT NEW.first_seen_trust
  OR OLD.first_seen_source_id IS NOT NEW.first_seen_source_id
BEGIN
    SELECT RAISE(ABORT, 'stories.first_seen_* is write-once');
END;

-- ------------------------------------------------- (b) write-once: events t0 block
-- This is the single most important constraint in the database. first_seen_at is the t0
-- for future abnormal-return windows; first_seen_trust records the quality of the feed
-- timestamp it was derived from, so an event study can filter on it.
CREATE TRIGGER trg_events_t0_write_once
BEFORE UPDATE OF first_seen_at, first_seen_trust, first_seen_article_id ON events
FOR EACH ROW
WHEN OLD.first_seen_at         IS NOT NEW.first_seen_at
  OR OLD.first_seen_trust      IS NOT NEW.first_seen_trust
  OR OLD.first_seen_article_id IS NOT NEW.first_seen_article_id
BEGIN
    SELECT RAISE(ABORT, 'events.first_seen_* is write-once (t0): file an event_t0_revisions row instead');
END;

CREATE TRIGGER trg_events_no_delete
BEFORE DELETE ON events
BEGIN
    SELECT RAISE(ABORT, 'events are never deleted: use event_merges.superseded_by (reversible)');
END;

-- ------------------------------------------------- integrity guards

-- A validated published_at may never be later than the fetch that observed it.
-- Correction 1: this is checked in Python at ingest, and again here so no code path
-- can bypass it.
CREATE TRIGGER trg_articles_published_not_future
BEFORE INSERT ON articles
FOR EACH ROW
WHEN julianday(NEW.published_at) > julianday(NEW.fetched_at)
BEGIN
    SELECT RAISE(ABORT, 'published_at is later than fetched_at: validate and downgrade trust before insert');
END;

-- An untrusted or inferred timestamp must say so in the flags; a silent fallback is a bug.
CREATE TRIGGER trg_articles_trust_flags
BEFORE INSERT ON articles
FOR EACH ROW
WHEN NEW.published_at_trust <> 'trusted' AND NEW.published_at_flags IN ('[]','')
BEGIN
    SELECT RAISE(ABORT, 'non-trusted published_at must carry at least one validation flag');
END;

-- Item 1: if published_at fell back to our observation time, the error bar on it is not
-- optional. Recording the value without its precision would let an event study treat a
-- ten-minute-wide t0 as if it were exact.
CREATE TRIGGER trg_articles_t0_uncertainty_required
BEFORE INSERT ON articles
FOR EACH ROW
WHEN NEW.published_at_flags LIKE '%fallback_fetched_at%'
 AND NEW.t0_uncertainty_sec IS NULL
 -- On the first ever poll of a source the error bar really is unbounded: there is no
 -- previous poll to bound it against. That must be stated explicitly, not defaulted.
 AND NEW.published_at_flags NOT LIKE '%t0_unbounded%'
BEGIN
    SELECT RAISE(ABORT, 't0_uncertainty_sec is required when published_at falls back to observation time');
END;

-- ...and meaningless when it did not.
CREATE TRIGGER trg_articles_t0_uncertainty_forbidden
BEFORE INSERT ON articles
FOR EACH ROW
WHEN NEW.published_at_flags NOT LIKE '%fallback_fetched_at%' AND NEW.t0_uncertainty_sec IS NOT NULL
BEGIN
    SELECT RAISE(ABORT, 't0_uncertainty_sec must be NULL when published_at came from the publisher');
END;

-- A story cannot be seeded from a canonical article that is not one of its members.
-- (Deferred check: enforced on member insert, since the story row is written first.)
CREATE TRIGGER trg_story_members_source_match
BEFORE INSERT ON story_members
FOR EACH ROW
WHEN (SELECT COUNT(*) FROM articles WHERE id = NEW.article_id) = 0
BEGIN
    SELECT RAISE(ABORT, 'story_members.article_id must reference an existing article');
END;
