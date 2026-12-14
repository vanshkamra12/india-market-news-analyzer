-- newsfeed:foreign_keys=off
--
-- 'document' became a fourth trust class in migration 001 for articles, but the STORY
-- and EVENT tables were written before it existed and still constrain their trust
-- columns to the original three. A PIB story cannot record that its t0 came from the
-- release page, which is exactly the provenance we went to the trouble of recovering.
--
-- All three tables are empty, so this is a clean rebuild rather than a data migration.

DROP VIEW v_story_t0_corrected;
DROP VIEW v_event_t0;

-- ------------------------------------------------------------------- stories
CREATE TABLE stories_new (
    id                   INTEGER PRIMARY KEY,
    story_key            TEXT    NOT NULL UNIQUE,
    canonical_article_id INTEGER NOT NULL REFERENCES articles(id),
    first_seen_at        TEXT    NOT NULL,
    first_seen_trust     TEXT    NOT NULL
                                 CHECK (first_seen_trust IN
                                       ('trusted','document','inferred','untrusted')),
    first_seen_source_id INTEGER NOT NULL REFERENCES sources(id),
    corroboration_count  INTEGER NOT NULL DEFAULT 1,
    member_count         INTEGER NOT NULL DEFAULT 1,
    last_activity_at     TEXT    NOT NULL,
    dedup_version        TEXT    NOT NULL,
    created_at           TEXT    NOT NULL,
    -- corroboration counts DISTINCT SOURCES and can never exceed the article count
    CHECK (corroboration_count <= member_count)
);
INSERT INTO stories_new SELECT id, story_key, canonical_article_id, first_seen_at,
    first_seen_trust, first_seen_source_id, corroboration_count, member_count,
    last_activity_at, dedup_version, created_at FROM stories;
DROP TABLE stories;
PRAGMA legacy_alter_table = ON;
ALTER TABLE stories_new RENAME TO stories;
PRAGMA legacy_alter_table = OFF;

CREATE INDEX idx_stories_first_seen ON stories(first_seen_at);
CREATE INDEX idx_stories_activity   ON stories(last_activity_at);
CREATE INDEX idx_stories_trust      ON stories(first_seen_trust, first_seen_at);

CREATE TRIGGER trg_stories_t0_write_once
BEFORE UPDATE OF first_seen_at, first_seen_trust, first_seen_source_id ON stories
FOR EACH ROW
WHEN OLD.first_seen_at        IS NOT NEW.first_seen_at
  OR OLD.first_seen_trust     IS NOT NEW.first_seen_trust
  OR OLD.first_seen_source_id IS NOT NEW.first_seen_source_id
BEGIN
    SELECT RAISE(ABORT, 'stories.first_seen_* is write-once');
END;

-- -------------------------------------------------------------------- events
CREATE TABLE events_new (
    id                   INTEGER PRIMARY KEY,
    event_key            TEXT    NOT NULL UNIQUE,
    title                TEXT    NOT NULL,
    supergroup           TEXT    NOT NULL,
    primary_family       TEXT,
    state                TEXT    NOT NULL CHECK (state IN
                                 ('rumoured','reported','official','implemented','amended','reversed')),
    first_seen_at        TEXT    NOT NULL,
    first_seen_trust     TEXT    NOT NULL
                                 CHECK (first_seen_trust IN
                                       ('trusted','document','inferred','untrusted')),
    first_seen_article_id INTEGER NOT NULL REFERENCES articles(id),
    last_activity_at     TEXT    NOT NULL,
    dormant_at           TEXT,
    superseded_by        INTEGER REFERENCES events(id),
    linker_version       TEXT    NOT NULL,
    created_at           TEXT    NOT NULL
);
INSERT INTO events_new SELECT * FROM events;
DROP TABLE events;
PRAGMA legacy_alter_table = ON;
ALTER TABLE events_new RENAME TO events;
PRAGMA legacy_alter_table = OFF;

CREATE INDEX idx_events_first_seen  ON events(first_seen_at);
CREATE INDEX idx_events_activity    ON events(last_activity_at);
CREATE INDEX idx_events_supergroup  ON events(supergroup, state);
CREATE INDEX idx_events_superseded  ON events(superseded_by);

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

-- ------------------------------------------------- event_state_transitions
CREATE TABLE est_new (
    id                   INTEGER PRIMARY KEY,
    event_id             INTEGER NOT NULL REFERENCES events(id),
    from_state           TEXT,
    to_state             TEXT    NOT NULL CHECK (to_state IN
                                 ('rumoured','reported','official','implemented','amended','reversed')),
    at_utc               TEXT    NOT NULL,
    at_trust             TEXT    NOT NULL
                                 CHECK (at_trust IN ('trusted','document','inferred','untrusted')),
    triggering_article_id INTEGER REFERENCES articles(id),
    triggering_story_id  INTEGER REFERENCES stories(id),
    rule_id              TEXT,
    rule_version         TEXT    NOT NULL,
    created_at           TEXT    NOT NULL
);
INSERT INTO est_new SELECT * FROM event_state_transitions;
DROP TABLE event_state_transitions;
PRAGMA legacy_alter_table = ON;
ALTER TABLE est_new RENAME TO event_state_transitions;
PRAGMA legacy_alter_table = OFF;

CREATE INDEX idx_est_event ON event_state_transitions(event_id, at_utc);
CREATE INDEX idx_est_state ON event_state_transitions(to_state, at_utc);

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

-- --------------------------------------------------------------------- views
CREATE VIEW v_event_t0 AS
SELECT
    e.id                          AS event_id,
    e.event_key                   AS event_key,
    e.first_seen_at               AS t0_information,
    e.first_seen_trust            AS t0_information_trust,
    fa.t0_uncertainty_sec         AS t0_information_uncertainty_sec,
    o.at_utc                      AS t0_official,
    o.at_trust                    AS t0_official_trust,
    CASE WHEN o.at_utc IS NULL THEN NULL
         ELSE ROUND((julianday(o.at_utc) - julianday(e.first_seen_at)) * 86400.0, 3)
    END                           AS warning_lead_sec
FROM events e
LEFT JOIN articles fa ON fa.id = e.first_seen_article_id
LEFT JOIN (
    SELECT event_id, MIN(at_utc) AS at_utc, at_trust
    FROM event_state_transitions
    WHERE to_state = 'official'
    GROUP BY event_id
) o ON o.event_id = e.id;

CREATE VIEW v_story_t0_corrected AS
SELECT
    st.id                                   AS story_id,
    st.first_seen_at                        AS stored_first_seen_at,
    st.first_seen_trust                     AS stored_first_seen_trust,
    COALESCE(r.proposed_first_seen_at, st.first_seen_at)  AS corrected_first_seen_at,
    COALESCE(r.proposed_trust, st.first_seen_trust)       AS corrected_first_seen_trust,
    CASE WHEN r.id IS NULL THEN 0 ELSE 1 END AS was_corrected
FROM stories st
LEFT JOIN story_canonical_revisions r
       ON r.story_id = st.id AND r.status = 'open';
