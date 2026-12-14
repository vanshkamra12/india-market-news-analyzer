-- Content identity for feeds whose items have none of their own.
--
-- NSE's corporate-actions feed gives every item the same <link> and no <guid>, and rewrites every
-- <pubDate> each time it regenerates. fetch_identity (SHA-256 over the stored bytes) therefore
-- changed on every regeneration and each one re-ingested every item: 475 rows for 55 real items,
-- 474 of them filed as "revisions" of the first because revision linkage keys on the shared URL
-- (L106, L107).
--
-- fetch_identity stays exactly what it is. For a source configured `identity: <rule>`, a versioned
-- rule derives an item_key from the item's content (company + series + purpose + ex-date + record
-- date for NSE) and a content_sig over the entry minus its volatile fields. Same key and same sig is
-- a regeneration and is not stored again; same key with changed content is a revision of that item.

CREATE TABLE article_item_keys (
    id                     INTEGER PRIMARY KEY,
    article_id             INTEGER NOT NULL UNIQUE REFERENCES articles(id),
    source_id              INTEGER NOT NULL REFERENCES sources(id),
    rule_version           TEXT    NOT NULL,
    item_key               TEXT    NOT NULL,
    content_sig            TEXT    NOT NULL,
    -- Set when this article changes an item whose earliest row cannot be a revision target
    -- (it is itself a legacy mis-filed revision). The link is kept here instead of being forced.
    supersedes_article_id  INTEGER REFERENCES articles(id),
    created_at             TEXT    NOT NULL
);
CREATE INDEX idx_article_item_keys_lookup
    ON article_item_keys(source_id, rule_version, item_key, content_sig);

CREATE TRIGGER trg_article_item_keys_no_update
BEFORE UPDATE ON article_item_keys
BEGIN
    SELECT RAISE(ABORT, 'article_item_keys is write-once');
END;

CREATE TRIGGER trg_article_item_keys_no_delete
BEFORE DELETE ON article_item_keys
BEGIN
    SELECT RAISE(ABORT, 'article_item_keys is write-once');
END;

CREATE TRIGGER trg_article_item_keys_same_source
BEFORE INSERT ON article_item_keys
WHEN (SELECT source_id FROM articles WHERE id = NEW.article_id) IS NOT NEW.source_id
BEGIN
    SELECT RAISE(ABORT, 'article_item_keys.source_id must be the article''s own source');
END;
