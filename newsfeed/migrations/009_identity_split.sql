-- newsfeed:foreign_keys=off
--
-- ITEM 1: fetch identity and semantic identity are two different concepts and must be
-- two different columns.
--
-- Migration 006 dropped UNIQUE(source_id, url_hash) and UNIQUE(source_id, guid) so that
-- revisions could be stored, leaving UNIQUE(source_id, url_canonical, content_hash) as
-- the only idempotency guard. Both of those columns are outputs of the text normaliser --
-- the same normaliser that turned out to be shattering Devanagari. Restart idempotency
-- therefore depended on a versioned algorithm: change it again and every article
-- re-ingests as new. That is a silent duplicate explosion, not a rebuild.
--
--   FETCH IDENTITY  (articles.fetch_identity)
--     "have I stored these exact bytes from this source before"
--     SHA-256 of the verbatim stored payload. No normalisation, no Unicode handling, no
--     tokenisation -- nothing that could ever be revised. This is the uniqueness
--     constraint and the only idempotency guard.
--
--   SEMANTIC IDENTITY  (article_semantics)
--     "is this the same story"
--     Normalised, tokenised, versioned by normaliser. Derived tier, keyed by
--     (article_id, normaliser_version). Never a uniqueness constraint. Fully rebuildable.
--
-- After this, changing the normaliser is a reprocess, not a rebuild.

CREATE TABLE articles_new (
    id                    INTEGER PRIMARY KEY,
    source_id             INTEGER NOT NULL REFERENCES sources(id),
    raw_payload_id        INTEGER NOT NULL REFERENCES raw_payloads(id),
    guid                  TEXT,
    url                   TEXT    NOT NULL,          -- raw, exactly as the feed gave it
    -- Fetch identity. Algorithm-free by construction.
    fetch_identity        TEXT    NOT NULL,
    title_raw             TEXT    NOT NULL,
    summary_raw           TEXT,
    published_at_raw      TEXT,
    published_at          TEXT    NOT NULL,
    published_at_trust    TEXT    NOT NULL
                                  CHECK (published_at_trust IN
                                        ('trusted','document','inferred','untrusted')),
    published_at_flags    TEXT    NOT NULL DEFAULT '[]',
    t0_uncertainty_sec    REAL,
    our_detection_sec     REAL,
    fetched_at            TEXT    NOT NULL,
    detection_latency_sec REAL    GENERATED ALWAYS AS
                                  (ROUND((julianday(fetched_at) - julianday(published_at)) * 86400.0, 3)) STORED,
    -- Revision detection compares the RAW url string for equality, not a canonicalised
    -- form, so it too is free of any revisable algorithm.
    revision_of           INTEGER REFERENCES articles(id),
    revision_seq          INTEGER NOT NULL DEFAULT 0,
    ingested_at           TEXT    NOT NULL,
    UNIQUE (source_id, fetch_identity)
);

INSERT INTO articles_new (
    id, source_id, raw_payload_id, guid, url, fetch_identity, title_raw, summary_raw,
    published_at_raw, published_at, published_at_trust, published_at_flags,
    t0_uncertainty_sec, our_detection_sec, fetched_at, revision_of, revision_seq, ingested_at)
SELECT
    a.id, a.source_id, a.raw_payload_id, a.guid, a.url, r.payload_sha256, a.title_raw,
    a.summary_raw, a.published_at_raw, a.published_at, a.published_at_trust,
    a.published_at_flags, a.t0_uncertainty_sec, a.our_detection_sec, a.fetched_at,
    a.revision_of, a.revision_seq, a.ingested_at
FROM articles a JOIN raw_payloads r ON r.id = a.raw_payload_id;

-- Semantic identity moves to the derived tier, carrying the values the old columns held
-- so nothing is lost in the move. A reprocess will rewrite these under a new version.
CREATE TABLE article_semantics (
    article_id         INTEGER NOT NULL REFERENCES articles(id),
    normaliser_version TEXT    NOT NULL,
    url_canonical      TEXT    NOT NULL,
    url_hash           TEXT    NOT NULL,
    content_hash       TEXT    NOT NULL,
    title_hash         TEXT    NOT NULL,
    -- Item 4: deterministic script detection, so PIB's Hindi releases are visible as
    -- Hindi rather than silently inflating coverage counts.
    language           TEXT    NOT NULL,
    created_at         TEXT    NOT NULL,
    PRIMARY KEY (article_id, normaliser_version)
) WITHOUT ROWID;

INSERT INTO article_semantics (article_id, normaliser_version, url_canonical, url_hash,
                               content_hash, title_hash, language, created_at)
SELECT id, 'pre-split', url_canonical, url_hash, content_hash, title_hash, 'und',
       datetime('now')
FROM articles;

DROP TABLE articles;
PRAGMA legacy_alter_table = ON;
ALTER TABLE articles_new RENAME TO articles;
PRAGMA legacy_alter_table = OFF;

CREATE INDEX idx_articles_published   ON articles(published_at);
CREATE INDEX idx_articles_fetched     ON articles(fetched_at);
CREATE INDEX idx_articles_source_url  ON articles(source_id, url);
CREATE INDEX idx_articles_trust_time  ON articles(published_at_trust, fetched_at);
CREATE INDEX idx_articles_revision    ON articles(revision_of);
CREATE INDEX idx_articles_dedup_window ON articles(published_at, revision_of);

CREATE INDEX idx_semantics_content ON article_semantics(content_hash, normaliser_version);
CREATE INDEX idx_semantics_title   ON article_semantics(title_hash, normaliser_version);
CREATE INDEX idx_semantics_url     ON article_semantics(url_hash, normaliser_version);
CREATE INDEX idx_semantics_lang    ON article_semantics(language, normaliser_version);

CREATE TRIGGER trg_articles_no_update
BEFORE UPDATE ON articles
BEGIN
    SELECT RAISE(ABORT, 'articles is append-only: UPDATE forbidden (derived state belongs in article_semantics/stories/scores)');
END;

CREATE TRIGGER trg_articles_no_delete
BEFORE DELETE ON articles
BEGIN
    SELECT RAISE(ABORT, 'articles is append-only: DELETE forbidden');
END;

CREATE TRIGGER trg_articles_published_not_future
BEFORE INSERT ON articles
FOR EACH ROW
WHEN julianday(NEW.published_at) > julianday(NEW.fetched_at)
BEGIN
    SELECT RAISE(ABORT, 'published_at is later than fetched_at: validate and downgrade trust before insert');
END;

CREATE TRIGGER trg_articles_trust_flags
BEFORE INSERT ON articles
FOR EACH ROW
WHEN NEW.published_at_trust <> 'trusted' AND NEW.published_at_flags IN ('[]','')
BEGIN
    SELECT RAISE(ABORT, 'non-trusted published_at must carry at least one validation flag');
END;

CREATE TRIGGER trg_articles_t0_uncertainty_required
BEFORE INSERT ON articles
FOR EACH ROW
WHEN NEW.published_at_flags LIKE '%fallback_fetched_at%'
 AND NEW.t0_uncertainty_sec IS NULL
 AND NEW.published_at_flags NOT LIKE '%t0_unbounded%'
BEGIN
    SELECT RAISE(ABORT, 't0_uncertainty_sec is required when published_at falls back to observation time');
END;

CREATE TRIGGER trg_articles_t0_uncertainty_forbidden
BEFORE INSERT ON articles
FOR EACH ROW
WHEN NEW.published_at_flags NOT LIKE '%fallback_fetched_at%' AND NEW.t0_uncertainty_sec IS NOT NULL
BEGIN
    SELECT RAISE(ABORT, 't0_uncertainty_sec must be NULL when published_at came from the publisher');
END;

CREATE TRIGGER trg_articles_revision_wellformed
BEFORE INSERT ON articles
FOR EACH ROW
WHEN NEW.revision_of IS NOT NULL
 AND (SELECT COUNT(*) FROM articles a
       WHERE a.id = NEW.revision_of
         AND a.source_id = NEW.source_id
         AND a.url        = NEW.url
         AND a.revision_of IS NULL) = 0
BEGIN
    SELECT RAISE(ABORT, 'revision_of must reference the original same-source article at the same raw URL');
END;

-- ------------------------------------------------- item 3: pinned IDF snapshots

CREATE TABLE idf_snapshots (
    id           INTEGER PRIMARY KEY,
    label        TEXT    NOT NULL UNIQUE,
    fingerprint  TEXT    NOT NULL,
    n_docs       INTEGER NOT NULL,
    n_terms      INTEGER NOT NULL,
    metric       TEXT    NOT NULL,
    config_hash  TEXT    NOT NULL,
    created_at   TEXT    NOT NULL,
    active       INTEGER NOT NULL DEFAULT 0 CHECK (active IN (0,1))
);

CREATE TABLE idf_terms (
    snapshot_id INTEGER NOT NULL REFERENCES idf_snapshots(id),
    term        TEXT    NOT NULL,
    idf         REAL    NOT NULL,
    PRIMARY KEY (snapshot_id, term)
) WITHOUT ROWID;

-- Every stored similarity records the snapshot that produced it, so a score computed
-- under v1 stays interpretable once v2 exists.
ALTER TABLE story_members     ADD COLUMN idf_snapshot_id INTEGER REFERENCES idf_snapshots(id);
ALTER TABLE dedup_near_misses ADD COLUMN idf_snapshot_id INTEGER REFERENCES idf_snapshots(id);

-- --------------------------------------------------------------------- views
DROP VIEW v_latency_sample;
CREATE VIEW v_latency_sample AS
SELECT
    a.id                    AS article_id,
    a.source_id             AS source_id,
    s.tier                  AS tier,
    s.key                   AS source_key,
    a.published_at          AS published_at,
    a.fetched_at            AS fetched_at,
    a.published_at_trust    AS trust,
    a.our_detection_sec     AS our_detection_sec,
    a.detection_latency_sec AS latency_sec
FROM articles a
JOIN sources s      ON s.id = a.source_id
JOIN raw_payloads r ON r.id = a.raw_payload_id
WHERE a.published_at_trust IN ('trusted','document','inferred')
  AND a.published_at_flags NOT LIKE '%date_only%'
  AND a.published_at_flags NOT LIKE '%stale:%'
  AND a.revision_of IS NULL
  AND r.fetch_log_id IS NOT NULL
  AND r.fetch_log_id <> (SELECT MIN(f.id) FROM fetch_log f WHERE f.source_id = a.source_id);
