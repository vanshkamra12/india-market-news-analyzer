-- newsfeed:foreign_keys=off
--
-- ITEM 1: source_id was identifying a FEED and standing in for a PUBLISHER at the same
-- time. Those coincided until discovery added four Business Standard feeds and four
-- CNBC-TV18 feeds, after which 78% of apparent corroboration was one newsroom's feeds
-- agreeing with themselves. The Step 4 constraint was faithful to its specification;
-- the entity it counted was the wrong one.
--
-- Both counts are kept and always reported together:
--   corroboration_feeds       -- weak prominence signal: how many sections a publication
--                                filed the story under. Real, but not corroboration.
--   corroboration_publishers  -- the actual signal: how many distinct outlets carried it.

-- The corroboration triggers are defined on story_members, which this migration does not
-- rebuild, so the old definitions survive the stories swap and must be dropped explicitly.
DROP TRIGGER IF EXISTS trg_story_corroboration_insert;
DROP TRIGGER IF EXISTS trg_story_corroboration_delete;

CREATE TABLE publishers (
    id                 INTEGER PRIMARY KEY,
    key                TEXT    NOT NULL UNIQUE,
    name               TEXT    NOT NULL,
    registrable_domain TEXT,
    created_at         TEXT    NOT NULL
);

ALTER TABLE sources ADD COLUMN publisher_id INTEGER REFERENCES publishers(id);
CREATE INDEX idx_sources_publisher ON sources(publisher_id);

CREATE TABLE stories_new (
    id                       INTEGER PRIMARY KEY,
    story_key                TEXT    NOT NULL UNIQUE,
    canonical_article_id     INTEGER NOT NULL REFERENCES articles(id),
    first_seen_at            TEXT    NOT NULL,
    first_seen_trust         TEXT    NOT NULL
                                     CHECK (first_seen_trust IN
                                           ('trusted','document','inferred','untrusted')),
    first_seen_source_id     INTEGER NOT NULL REFERENCES sources(id),
    corroboration_feeds      INTEGER NOT NULL DEFAULT 1,
    corroboration_publishers INTEGER NOT NULL DEFAULT 1,
    member_count             INTEGER NOT NULL DEFAULT 1,
    -- Item 2: independent reporting of the same event does not produce near-identical
    -- prose. Cross-publisher members above the wire-copy threshold are one agency's copy
    -- reprinted under several mastheads, which reads as strong corroboration and is not.
    -- Recorded, not yet acted on.
    wire_copy_suspected      INTEGER NOT NULL DEFAULT 0 CHECK (wire_copy_suspected IN (0,1)),
    wire_copy_max_similarity REAL,
    last_activity_at         TEXT    NOT NULL,
    dedup_version            TEXT    NOT NULL,
    created_at               TEXT    NOT NULL,
    CHECK (corroboration_publishers <= corroboration_feeds),
    CHECK (corroboration_feeds <= member_count)
);
INSERT INTO stories_new (id, story_key, canonical_article_id, first_seen_at,
    first_seen_trust, first_seen_source_id, corroboration_feeds, corroboration_publishers,
    member_count, last_activity_at, dedup_version, created_at)
SELECT id, story_key, canonical_article_id, first_seen_at, first_seen_trust,
    first_seen_source_id, corroboration_count, 1, member_count, last_activity_at,
    dedup_version, created_at FROM stories;
DROP TABLE stories;
PRAGMA legacy_alter_table = ON;
ALTER TABLE stories_new RENAME TO stories;
PRAGMA legacy_alter_table = OFF;

CREATE INDEX idx_stories_first_seen ON stories(first_seen_at);
CREATE INDEX idx_stories_activity   ON stories(last_activity_at);
CREATE INDEX idx_stories_trust      ON stories(first_seen_trust, first_seen_at);
CREATE INDEX idx_stories_pub_corrob ON stories(corroboration_publishers DESC);

CREATE TRIGGER trg_stories_t0_write_once
BEFORE UPDATE OF first_seen_at, first_seen_trust, first_seen_source_id ON stories
FOR EACH ROW
WHEN OLD.first_seen_at        IS NOT NEW.first_seen_at
  OR OLD.first_seen_trust     IS NOT NEW.first_seen_trust
  OR OLD.first_seen_source_id IS NOT NEW.first_seen_source_id
BEGIN
    SELECT RAISE(ABORT, 'stories.first_seen_* is write-once');
END;

-- Both counts are maintained by trigger so neither can be supplied wrongly by code.
CREATE TRIGGER trg_story_corroboration_insert
AFTER INSERT ON story_members
FOR EACH ROW
BEGIN
    UPDATE stories SET
        corroboration_feeds = (SELECT COUNT(DISTINCT a.source_id) FROM story_members m
                                JOIN articles a ON a.id = m.article_id
                               WHERE m.story_id = NEW.story_id),
        corroboration_publishers = (SELECT COUNT(DISTINCT s.publisher_id) FROM story_members m
                                     JOIN articles a ON a.id = m.article_id
                                     JOIN sources  s ON s.id = a.source_id
                                    WHERE m.story_id = NEW.story_id),
        member_count = (SELECT COUNT(*) FROM story_members WHERE story_id = NEW.story_id)
    WHERE id = NEW.story_id;
END;

CREATE TRIGGER trg_story_corroboration_delete
AFTER DELETE ON story_members
FOR EACH ROW
BEGIN
    UPDATE stories SET
        corroboration_feeds = (SELECT COUNT(DISTINCT a.source_id) FROM story_members m
                                JOIN articles a ON a.id = m.article_id
                               WHERE m.story_id = OLD.story_id),
        corroboration_publishers = (SELECT COUNT(DISTINCT s.publisher_id) FROM story_members m
                                     JOIN articles a ON a.id = m.article_id
                                     JOIN sources  s ON s.id = a.source_id
                                    WHERE m.story_id = OLD.story_id),
        member_count = (SELECT COUNT(*) FROM story_members WHERE story_id = OLD.story_id)
    WHERE id = OLD.story_id;
END;
