-- The write-once trigger told anyone who hit it to "file an event_t0_revisions row instead". That
-- row would not persist: event_t0_revisions is in maintenance.EVENT_LAYER_TABLES, so every event
-- rebuild wipes it, and in fact no code ever writes one. The advice pointed at a durable audit
-- trail that does not exist.
--
-- Point-in-time t0 needs no such log. Every article carries a write-once `fetched_at`, so "t0 as
-- known at time T" is the event's earliest article among those with fetched_at <= T. That is
-- deterministic, derives from immutable data, and survives any rebuild -- which a log that a
-- rebuild deletes does not.
DROP TRIGGER IF EXISTS trg_events_t0_write_once;
CREATE TRIGGER trg_events_t0_write_once
BEFORE UPDATE OF first_seen_at, first_seen_trust, first_seen_article_id ON events
FOR EACH ROW
WHEN OLD.first_seen_at         IS NOT NEW.first_seen_at
  OR OLD.first_seen_trust      IS NOT NEW.first_seen_trust
  OR OLD.first_seen_article_id IS NOT NEW.first_seen_article_id
BEGIN
    SELECT RAISE(ABORT, 'events.first_seen_* is write-once (t0). Never overwrite it. Point-in-time t0 is computed from articles.fetched_at, not stored: see NOTES L70.');
END;
