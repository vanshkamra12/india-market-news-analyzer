-- newsfeed:foreign_keys=off
--
-- Per-item publisher attribution, for aggregator feeds.
--
-- Migration 011 split publisher from feed, but an article still got its publisher through its
-- SOURCE: one feed, one publisher. An aggregator breaks that. A Google News query feed carries
-- 21-56 outlets per query, each item naming its original in <source url="...">. Crediting all of
-- them to the feed would make every Google copy of an ET story count as a second publisher next
-- to our direct ET article -- corroboration that is one newsroom agreeing with itself (L106).
--
-- article_publishers records the item-level attribution, written once at ingest, for sources
-- configured `attribution: item_source`. Every other article keeps its feed's publisher, so the
-- effective publisher is COALESCE(item, feed) and nothing existing changes.
--
-- stories is rebuilt because CHECK (corroboration_publishers <= corroboration_feeds) is no longer
-- true by construction: one aggregator feed carrying Mint, BS and Moneycontrol copies of a story is
-- one feed and three publishers. The bound that still holds is publishers <= member_count.

CREATE TABLE article_publishers (
    id            INTEGER PRIMARY KEY,
    article_id    INTEGER NOT NULL UNIQUE REFERENCES articles(id),
    publisher_id  INTEGER NOT NULL REFERENCES publishers(id),
    basis         TEXT    NOT NULL CHECK (basis IN ('item_source')),
    source_title  TEXT,
    source_url    TEXT    NOT NULL,
    attributed_at TEXT    NOT NULL
);
CREATE INDEX idx_article_publishers_publisher ON article_publishers(publisher_id);

CREATE TRIGGER trg_article_publishers_no_update
BEFORE UPDATE ON article_publishers
BEGIN
    SELECT RAISE(ABORT, 'article_publishers is write-once');
END;

CREATE TRIGGER trg_article_publishers_no_delete
BEFORE DELETE ON article_publishers
BEGIN
    SELECT RAISE(ABORT, 'article_publishers is write-once');
END;

-- An attribution arriving after the article joined a story would leave that story's counts
-- stale, because the corroboration triggers fire on story_members only.
CREATE TRIGGER trg_article_publishers_before_membership
BEFORE INSERT ON article_publishers
WHEN EXISTS (SELECT 1 FROM story_members WHERE article_id = NEW.article_id)
BEGIN
    SELECT RAISE(ABORT, 'article_publishers must be written before the article joins a story');
END;

CREATE VIEW v_article_publisher AS
SELECT a.id                                   AS article_id,
       COALESCE(ap.publisher_id, s.publisher_id) AS publisher_id,
       COALESCE(ap.basis, 'feed')             AS basis,
       ap.source_title                        AS source_title
  FROM articles a
  JOIN sources s ON s.id = a.source_id
  LEFT JOIN article_publishers ap ON ap.article_id = a.id;

DROP TRIGGER IF EXISTS trg_story_corroboration_insert;
DROP TRIGGER IF EXISTS trg_story_corroboration_delete;
DROP TRIGGER IF EXISTS trg_stories_t0_write_once;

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
    CHECK (corroboration_publishers <= member_count),
    CHECK (corroboration_feeds <= member_count)
);
INSERT INTO stories_new SELECT id, story_key, canonical_article_id, first_seen_at, first_seen_trust,
    first_seen_source_id, corroboration_feeds, corroboration_publishers, member_count,
    wire_copy_suspected, wire_copy_max_similarity, last_activity_at, dedup_version, created_at
  FROM stories;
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

-- Publishers are counted through the effective attribution, never the feed alone.
CREATE TRIGGER trg_story_corroboration_insert
AFTER INSERT ON story_members
FOR EACH ROW
BEGIN
    UPDATE stories SET
        corroboration_feeds = (SELECT COUNT(DISTINCT a.source_id) FROM story_members m
                                JOIN articles a ON a.id = m.article_id
                               WHERE m.story_id = NEW.story_id),
        corroboration_publishers = (SELECT COUNT(DISTINCT p.publisher_id) FROM story_members m
                                     JOIN v_article_publisher p ON p.article_id = m.article_id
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
        corroboration_publishers = (SELECT COUNT(DISTINCT p.publisher_id) FROM story_members m
                                     JOIN v_article_publisher p ON p.article_id = m.article_id
                                    WHERE m.story_id = OLD.story_id),
        member_count = (SELECT COUNT(*) FROM story_members WHERE story_id = OLD.story_id)
    WHERE id = OLD.story_id;
END;
