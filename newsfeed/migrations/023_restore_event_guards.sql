-- Migration 022 rebuilt `events` and `event_state_transitions` to widen their state CHECK
-- constraints. Dropping a table drops its triggers, and 022 did not re-create them -- so a
-- database built from migrations came out with the event layer UNGUARDED. The live database was
-- patched at runtime by maintenance.restore_guards(), which hid the defect: the schema itself was
-- wrong, and only a fresh build revealed it. The contract suite, which builds from migrations,
-- caught it.
--
-- Two lessons, both recorded in NOTES:
--   * A migration that rebuilds a table must re-create that table's triggers in the same
--     migration. A runtime repair path is not a substitute for a correct schema.
--   * `restore_guards()` held three of the four guards. The missing one was
--     `trg_events_t0_write_once`, protecting first_seen_* -- the single most important field in
--     the database. A guard list that is a subset of the real guards restores confidently and
--     incompletely, which is worse than failing.
--
-- Written DROP-then-CREATE so the migration is safe whether or not the runtime repair already ran.
DROP TRIGGER IF EXISTS trg_events_t0_write_once;
CREATE TRIGGER trg_events_t0_write_once
BEFORE UPDATE OF first_seen_at, first_seen_trust, first_seen_article_id ON events
FOR EACH ROW
WHEN OLD.first_seen_at         IS NOT NEW.first_seen_at
  OR OLD.first_seen_trust      IS NOT NEW.first_seen_trust
  OR OLD.first_seen_article_id IS NOT NEW.first_seen_article_id
BEGIN
    SELECT RAISE(ABORT, 'events.first_seen_* is write-once (t0): file an event_t0_revisions row instead');
END;

DROP TRIGGER IF EXISTS trg_events_no_delete;
CREATE TRIGGER trg_events_no_delete
BEFORE DELETE ON events
BEGIN
    SELECT RAISE(ABORT, 'events are never deleted: use event_merges.superseded_by (reversible)');
END;

DROP TRIGGER IF EXISTS trg_est_no_update;
CREATE TRIGGER trg_est_no_update
BEFORE UPDATE ON event_state_transitions
BEGIN
    SELECT RAISE(ABORT, 'event_state_transitions is append-only: UPDATE forbidden');
END;

DROP TRIGGER IF EXISTS trg_est_no_delete;
CREATE TRIGGER trg_est_no_delete
BEFORE DELETE ON event_state_transitions
BEGIN
    SELECT RAISE(ABORT, 'event_state_transitions is append-only: DELETE forbidden');
END;
