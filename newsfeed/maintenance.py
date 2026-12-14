"""Supervised maintenance operations that ordinary code paths must not reach.

The raw tier and the append-only tables are protected by triggers that refuse UPDATE and
DELETE. That protection is correct and deliberately has no escape hatch in application
code. Migration 002 states the only way past it: an explicit maintenance path that drops
and rebuilds those triggers under supervision.

This module is that path. It lives here rather than in dedup.py or eventlink.py because
both need it and neither may import the other -- tests/separation_test.py enforces that
the STORY and EVENT layers stay independent.

Nothing here touches the raw tier. Everything cleared is derived from articles and is
recomputed by the run that follows.
"""

from __future__ import annotations

import sqlite3

# The definitions are authoritative HERE, not read back from the database.
#
# The first version read each trigger's SQL out of sqlite_master before dropping it and
# replayed that on the way out. That works only while the triggers are present: if a
# previous run left them missing for any reason, the read returns nothing, the restore
# silently has nothing to replay, and the append-only guarantee is gone with no way to
# recover it. That is exactly what happened -- the guard caught it and refused to
# continue, but there was no path back. Holding the definitions in code makes the restore
# unconditional and the operation self-healing.
GUARD_TRIGGER_SQL: dict[str, str] = {
    "trg_est_no_update": """
        CREATE TRIGGER trg_est_no_update
        BEFORE UPDATE ON event_state_transitions
        BEGIN
            SELECT RAISE(ABORT, 'event_state_transitions is append-only: UPDATE forbidden');
        END""",
    "trg_est_no_delete": """
        CREATE TRIGGER trg_est_no_delete
        BEFORE DELETE ON event_state_transitions
        BEGIN
            SELECT RAISE(ABORT, 'event_state_transitions is append-only: DELETE forbidden');
        END""",
    "trg_events_no_delete": """
        CREATE TRIGGER trg_events_no_delete
        BEFORE DELETE ON events
        BEGIN
            SELECT RAISE(ABORT, 'events are never deleted: use event_merges.superseded_by (reversible)');
        END""",
    # NOTE: this definition is duplicated in newsfeed/migrations/ -- a migration that changes a
    # guard must change this copy too, or restore_guards() silently reverts it. That just happened
    # with the t0 message: migration 029 updated the schema and the next restore_guards() call put
    # the old text straight back.
    #
    # t0 write-once. This was NOT in the list originally, and migration 022's rebuild of
    # `events` dropped it along with the table; restore_guards() put back the three it knew
    # about and silently left the most important one missing. The contract suite caught it.
    # The lesson is that this dict must hold EVERY trigger on these tables, not the subset
    # that happened to be relevant when it was written -- which is why the instruments suite
    # now asserts the two sets agree.
    "trg_events_t0_write_once": """
        CREATE TRIGGER trg_events_t0_write_once
        BEFORE UPDATE OF first_seen_at, first_seen_trust, first_seen_article_id ON events
        FOR EACH ROW
        WHEN OLD.first_seen_at         IS NOT NEW.first_seen_at
          OR OLD.first_seen_trust      IS NOT NEW.first_seen_trust
          OR OLD.first_seen_article_id IS NOT NEW.first_seen_article_id
        BEGIN
            SELECT RAISE(ABORT, 'events.first_seen_* is write-once (t0). Never overwrite it. Point-in-time t0 is computed from articles.fetched_at, not stored: see NOTES L70.');
        END""",
}
GUARD_TRIGGERS = tuple(GUARD_TRIGGER_SQL)


def restore_guards(conn: sqlite3.Connection) -> int:
    """(Re)create the append-only guard triggers. Idempotent, and safe to call anytime."""
    for name, sql in GUARD_TRIGGER_SQL.items():
        conn.execute(f"DROP TRIGGER IF EXISTS {name}")
        conn.execute(sql)
    marks = ",".join("?" * len(GUARD_TRIGGERS))
    return conn.execute(
        f"SELECT COUNT(*) FROM sqlite_master WHERE type='trigger' AND name IN ({marks})",
        GUARD_TRIGGERS).fetchone()[0]

# Order matters: children before parents.
EVENT_LAYER_TABLES = (
    # Everything that REFERENCES events must be listed before `events` itself, or the delete
    # fails on a foreign key. This list is the single place that ordering is expressed, so a new
    # table referencing events has to be added here -- `event_schedule_links` was not, and the
    # rebuild aborted half-done with transitions deleted and events still present.
    "gate_rejections",
    "event_schedule_links",
    "event_state_transitions",
    "story_event_links",
    "candidate_links",
    "event_merges",
    "event_t0_revisions",
    "events",
)


def clear_event_layer(conn: sqlite3.Connection) -> dict:
    """Drop the EVENT layer so it can be recomputed from stories.

    Also required before rebuilding the STORY layer: events reference stories through
    story_event_links and through event_state_transitions.triggering_story_id, so
    deleting stories underneath them violates foreign keys.
    """
    for name in GUARD_TRIGGERS:
        conn.execute(f"DROP TRIGGER IF EXISTS {name}")

    counts: dict[str, int] = {}
    try:
        for table in EVENT_LAYER_TABLES:
            counts[table] = conn.execute(f"SELECT COUNT(*) FROM {table}").fetchone()[0]
            conn.execute(f"DELETE FROM {table}")
    finally:
        # Restored even if a delete fails, and restored from code rather than from
        # whatever happened to be in the database a moment ago.
        restored = restore_guards(conn)
    if restored != len(GUARD_TRIGGERS):
        raise RuntimeError(
            f"immutability triggers not restored ({restored}/{len(GUARD_TRIGGERS)}); "
            "the append-only guarantee is broken -- do not continue")
    counts["triggers_restored"] = restored
    return counts
