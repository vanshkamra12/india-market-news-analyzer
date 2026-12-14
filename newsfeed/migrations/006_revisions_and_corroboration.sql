-- newsfeed:foreign_keys=off
--
-- STEP 4 PREREQUISITE: revisions are not corroboration.
--
-- Observed in the Step 3 run: 13 in-place article edits (11 Economic Times, 2 LiveMint)
-- where one outlet rewrote its own article at the same URL. Until now those were
-- suppressed at insert and survived only as raw payloads. That was the last silent-drop
-- path in the schema, and it also meant the edit history was not queryable.
--
-- Three changes here:
--   1. A revision becomes a first-class article row chained to the original, which
--      requires dropping UNIQUE(source_id, url_hash) and UNIQUE(source_id, guid).
--      Identity is now (source_id, url_canonical, content_hash) alone: a true re-fetch
--      is still byte-identical and still skipped, so restart idempotency is unchanged.
--   2. Revisions are structurally barred from story membership.
--   3. corroboration_count is maintained by trigger as COUNT(DISTINCT source_id) over
--      story members, so it cannot count articles even if application code tries.

-- ---------------------------------------------------------------- articles rebuild

CREATE TABLE articles_new (
    id                    INTEGER PRIMARY KEY,
    source_id             INTEGER NOT NULL REFERENCES sources(id),
    raw_payload_id        INTEGER NOT NULL REFERENCES raw_payloads(id),
    guid                  TEXT,
    url                   TEXT    NOT NULL,
    url_canonical         TEXT    NOT NULL,
    url_hash              TEXT    NOT NULL,
    title_raw             TEXT    NOT NULL,
    summary_raw           TEXT,
    published_at_raw      TEXT,
    published_at          TEXT    NOT NULL,
    published_at_trust    TEXT    NOT NULL
                                  CHECK (published_at_trust IN
                                        ('trusted','document','inferred','untrusted')),
    published_at_flags    TEXT    NOT NULL DEFAULT '[]',
    t0_uncertainty_sec    REAL,
    -- Item 1: the three latency numbers are never collapsed into one. This is OUR share
    -- -- the gap since the previous successful poll of this source, which bounds how
    -- late we could possibly have been in noticing. publisher floor and total latency
    -- are derived in v_latency_decomposition.
    our_detection_sec     REAL,
    fetched_at            TEXT    NOT NULL,
    detection_latency_sec REAL    GENERATED ALWAYS AS
                                  (ROUND((julianday(fetched_at) - julianday(published_at)) * 86400.0, 3)) STORED,
    content_hash          TEXT    NOT NULL,
    title_hash            TEXT    NOT NULL,
    -- A revision points at the FIRST article seen at this URL from this source. The
    -- chain is queryable, so a publisher quietly changing a headline is visible as data.
    revision_of           INTEGER REFERENCES articles(id),
    revision_seq          INTEGER NOT NULL DEFAULT 0,
    ingested_at           TEXT    NOT NULL,
    UNIQUE (source_id, url_canonical, content_hash)
);

INSERT INTO articles_new (
    id, source_id, raw_payload_id, guid, url, url_canonical, url_hash, title_raw,
    summary_raw, published_at_raw, published_at, published_at_trust, published_at_flags,
    t0_uncertainty_sec, our_detection_sec, fetched_at, content_hash, title_hash,
    revision_of, revision_seq, ingested_at)
SELECT
    id, source_id, raw_payload_id, guid, url, url_canonical, url_hash, title_raw,
    summary_raw, published_at_raw, published_at, published_at_trust, published_at_flags,
    t0_uncertainty_sec, NULL, fetched_at, content_hash, title_hash,
    NULL, 0, ingested_at
FROM articles;

DROP TABLE articles;
-- Without this, RENAME reparses every view in the schema; v_event_t0 and v_source_health
-- both reference `articles`, which does not exist for the instant between the drop and
-- the rename, so the reparse fails. legacy_alter_table skips that reparse. The views are
-- stored as text and resolve correctly against the renamed table afterwards.
PRAGMA legacy_alter_table = ON;
ALTER TABLE articles_new RENAME TO articles;
PRAGMA legacy_alter_table = OFF;

CREATE INDEX idx_articles_published    ON articles(published_at);
CREATE INDEX idx_articles_fetched      ON articles(fetched_at);
CREATE INDEX idx_articles_content_hash ON articles(content_hash);
CREATE INDEX idx_articles_title_hash   ON articles(title_hash);
CREATE INDEX idx_articles_url_hash     ON articles(url_hash);
CREATE INDEX idx_articles_source_time  ON articles(source_id, published_at);
CREATE INDEX idx_articles_trust_time   ON articles(published_at_trust, fetched_at);
CREATE INDEX idx_articles_revision     ON articles(revision_of);
-- The dedup window scan: "articles in the last 72 hours that are not revisions".
CREATE INDEX idx_articles_dedup_window ON articles(published_at, revision_of);

-- Triggers must be recreated: DROP TABLE took the old ones with it.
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

-- A revision must point at a real, earlier, same-source article at the same URL.
CREATE TRIGGER trg_articles_revision_wellformed
BEFORE INSERT ON articles
FOR EACH ROW
WHEN NEW.revision_of IS NOT NULL
 AND (SELECT COUNT(*) FROM articles a
       WHERE a.id = NEW.revision_of
         AND a.source_id = NEW.source_id
         AND a.url_hash  = NEW.url_hash
         AND a.revision_of IS NULL) = 0
BEGIN
    SELECT RAISE(ABORT, 'revision_of must reference the original same-source article at the same URL');
END;

-- ------------------------------------------------- revisions are not corroboration

-- A revision is one outlet editing itself. Letting it into a story would inflate the
-- corroboration signal, which is one of the few signals this system gets for free.
CREATE TRIGGER trg_story_members_no_revisions
BEFORE INSERT ON story_members
FOR EACH ROW
WHEN (SELECT revision_of FROM articles WHERE id = NEW.article_id) IS NOT NULL
BEGIN
    SELECT RAISE(ABORT, 'a revision cannot be a story member: revisions are not corroboration');
END;

-- corroboration_count is DISTINCT SOURCES, maintained here so it cannot count articles.
CREATE TRIGGER trg_story_corroboration_insert
AFTER INSERT ON story_members
FOR EACH ROW
BEGIN
    UPDATE stories SET
        corroboration_count = (SELECT COUNT(DISTINCT a.source_id) FROM story_members m
                                JOIN articles a ON a.id = m.article_id
                               WHERE m.story_id = NEW.story_id),
        member_count        = (SELECT COUNT(*) FROM story_members WHERE story_id = NEW.story_id)
    WHERE id = NEW.story_id;
END;

CREATE TRIGGER trg_story_corroboration_delete
AFTER DELETE ON story_members
FOR EACH ROW
BEGIN
    UPDATE stories SET
        corroboration_count = (SELECT COUNT(DISTINCT a.source_id) FROM story_members m
                                JOIN articles a ON a.id = m.article_id
                               WHERE m.story_id = OLD.story_id),
        member_count        = (SELECT COUNT(*) FROM story_members WHERE story_id = OLD.story_id)
    WHERE id = OLD.story_id;
END;

-- A later-arriving article with better trust or an earlier timestamp does NOT rewrite a
-- story's write-once t0. It files an audit row, and v_story_t0_corrected surfaces the
-- correction for consumers (the EVENT layer in step 5) without mutating history.
CREATE TABLE story_canonical_revisions (
    id                     INTEGER PRIMARY KEY,
    story_id               INTEGER NOT NULL REFERENCES stories(id),
    current_first_seen_at  TEXT    NOT NULL,
    current_first_seen_trust TEXT  NOT NULL,
    proposed_first_seen_at TEXT    NOT NULL,
    proposed_trust         TEXT    NOT NULL,
    proposed_article_id    INTEGER NOT NULL REFERENCES articles(id),
    reason                 TEXT    NOT NULL,
    detected_at            TEXT    NOT NULL,
    status                 TEXT    NOT NULL DEFAULT 'open'
                                   CHECK (status IN ('open','accepted','rejected'))
);
CREATE INDEX idx_story_canon_rev ON story_canonical_revisions(story_id, status);

-- ------------------------------------------------------- item 5: throttling evidence

-- Zero 429s across 125 polls is weak evidence that 2.5s per-host spacing is enough.
-- This accumulates the evidence across runs so a wrong ceiling shows up as a trend
-- rather than as a ban.
CREATE TABLE host_throttle_events (
    id           INTEGER PRIMARY KEY,
    host         TEXT    NOT NULL,
    source_id    INTEGER REFERENCES sources(id),
    http_status  INTEGER NOT NULL,
    retry_after  TEXT,
    spacing_sec  REAL,
    occurred_at  TEXT    NOT NULL
);
CREATE INDEX idx_throttle_host ON host_throttle_events(host, occurred_at);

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

-- Item 1: the three numbers, always together, never collapsed.
--   publisher_floor_sec -- their delay. Reported and tracked, NOT a pass/fail target.
--   our_detection_p50   -- feed appearance to stored by us. THIS is the criterion.
--   total_latency_p50   -- what the desk actually experiences.
CREATE VIEW v_latency_decomposition AS
SELECT
    source_key,
    tier,
    COUNT(*)                                   AS n,
    MIN(latency_sec)                           AS publisher_floor_sec,
    AVG(our_detection_sec)                     AS our_detection_mean_sec,
    MAX(our_detection_sec)                     AS our_detection_max_sec,
    AVG(latency_sec)                           AS total_latency_mean_sec
FROM v_latency_sample
GROUP BY source_key, tier;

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
