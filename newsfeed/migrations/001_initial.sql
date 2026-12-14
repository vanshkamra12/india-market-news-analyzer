-- newsfeed schema v1
-- Three layers: ARTICLE (raw, immutable) -> STORY (dedup) -> EVENT (real-world occurrence)
-- plus a derived tier that is disposable and rebuildable from the raw tier alone.
--
-- Mutability contract, enforced by triggers at the bottom of this file:
--   RAW TIER      raw_payloads, articles, article_documents, event_state_transitions
--                 -> no UPDATE, no DELETE, ever.
--   WRITE-ONCE    stories.first_seen_*, events.first_seen_* (t0)
--                 -> row is mutable, those columns are not.
--   DERIVED TIER  everything keyed by *_version -> freely droppable and rebuildable.

-- ---------------------------------------------------------------- sources

CREATE TABLE sources (
    id                     INTEGER PRIMARY KEY,
    key                    TEXT    NOT NULL UNIQUE,
    name                   TEXT    NOT NULL,
    tier                   INTEGER NOT NULL CHECK (tier BETWEEN 0 AND 3),
    feed_url               TEXT    NOT NULL UNIQUE,
    homepage               TEXT,
    category               TEXT,
    enabled                INTEGER NOT NULL DEFAULT 1 CHECK (enabled IN (0,1)),
    status                 TEXT    NOT NULL DEFAULT 'active'
                                   CHECK (status IN ('active','degraded','disabled')),
    consecutive_failures   INTEGER NOT NULL DEFAULT 0,
    -- conditional GET state
    etag                   TEXT,
    last_modified          TEXT,
    -- adaptive polling state
    poll_interval_sec      INTEGER NOT NULL DEFAULT 300,
    last_attempt_at        TEXT,
    last_success_at        TEXT,
    last_item_at           TEXT,
    -- feed-level timestamp trust (correction 1: detect feeds emitting identical stamps)
    timestamp_trust        TEXT    NOT NULL DEFAULT 'unknown'
                                   CHECK (timestamp_trust IN ('unknown','trusted','suspect','untrusted')),
    ts_sample_count        INTEGER NOT NULL DEFAULT 0,
    ts_distinct_count      INTEGER NOT NULL DEFAULT 0,
    ts_missing_count       INTEGER NOT NULL DEFAULT 0,
    ts_future_count        INTEGER NOT NULL DEFAULT 0,
    -- PIB emits a placeholder ETag and no Last-Modified, so it will return a full body
    -- on every poll forever. That is normal for that source, not a fault: novelty is
    -- detected by comparing this hash instead of relying on a 304.
    last_body_sha256       TEXT,
    host                   TEXT,          -- derived from feed_url; the politeness key
    doc_attempts           INTEGER NOT NULL DEFAULT 0,
    doc_successes          INTEGER NOT NULL DEFAULT 0,
    degraded_reason        TEXT,
    discovered_via         TEXT,
    created_at             TEXT    NOT NULL,
    updated_at             TEXT    NOT NULL
);
CREATE INDEX idx_sources_tier_enabled ON sources(tier, enabled, status);

-- ------------------------------------------------------------ raw tier

-- Verbatim feed entry. The single source of truth. Never rewritten.
CREATE TABLE raw_payloads (
    id             INTEGER PRIMARY KEY,
    source_id      INTEGER NOT NULL REFERENCES sources(id),
    fetch_log_id   INTEGER,
    payload_format TEXT    NOT NULL,            -- e.g. 'feedparser_entry_json_v1'
    payload_zlib   BLOB    NOT NULL,
    payload_sha256 TEXT    NOT NULL,
    payload_bytes  INTEGER NOT NULL,            -- uncompressed length
    http_headers   TEXT,                        -- JSON, response headers of the poll
    fetched_at     TEXT    NOT NULL,
    created_at     TEXT    NOT NULL
);
CREATE INDEX idx_raw_payloads_source ON raw_payloads(source_id, fetched_at);
CREATE INDEX idx_raw_payloads_sha    ON raw_payloads(payload_sha256);

-- One raw feed item from one source. Immutable.
CREATE TABLE articles (
    id                    INTEGER PRIMARY KEY,
    source_id             INTEGER NOT NULL REFERENCES sources(id),
    raw_payload_id        INTEGER NOT NULL REFERENCES raw_payloads(id),
    guid                  TEXT,
    url                   TEXT    NOT NULL,
    url_canonical         TEXT    NOT NULL,
    url_hash              TEXT    NOT NULL,
    title_raw             TEXT    NOT NULL,
    summary_raw           TEXT,
    -- correction 1: raw verbatim + validated + trust level, all three retained
    published_at_raw      TEXT,                 -- exactly as the feed emitted it
    published_at          TEXT    NOT NULL,     -- validated UTC; falls back to fetched_at
    -- Four provenances, not three. 'document' is a date scraped from the linked source
    -- document (e.g. a PIB release page): better than our observation time, worse than a
    -- feed timestamp, and liable to break silently when the publisher changes layout.
    published_at_trust    TEXT    NOT NULL
                                  CHECK (published_at_trust IN
                                        ('trusted','document','inferred','untrusted')),
    published_at_flags    TEXT    NOT NULL DEFAULT '[]',   -- JSON array of validation flags
    -- The error bar on published_at when it came from observation rather than publication.
    -- For a source with no usable feed timestamp, the gap since that source's previous
    -- successful poll IS the precision of t0, so the poll interval is not a latency
    -- vanity metric -- it is the resolution of every event study run against that source.
    t0_uncertainty_sec    REAL,
    fetched_at            TEXT    NOT NULL,
    detection_latency_sec REAL    GENERATED ALWAYS AS
                                  (ROUND((julianday(fetched_at) - julianday(published_at)) * 86400.0, 3)) STORED,
    content_hash          TEXT    NOT NULL,     -- sha256 of normalised title+summary
    title_hash            TEXT    NOT NULL,     -- token-sorted normalised title hash
    ingested_at           TEXT    NOT NULL,
    -- Identity key. content_hash ALONE is not identity: corporate announcement feeds
    -- (NSE/BSE) emit many rows with the same company, the same "Disclosure under
    -- Regulation 30" headline and the same summary, differing only in the attachment.
    -- Those are different filings. Including url_canonical stops them being suppressed,
    -- while a genuine re-fetch still produces the same URL and the same hash, so restart
    -- idempotency is unchanged.
    UNIQUE (source_id, url_canonical, content_hash),
    UNIQUE (source_id, url_hash),
    UNIQUE (source_id, guid)
);
CREATE INDEX idx_articles_published    ON articles(published_at);
CREATE INDEX idx_articles_fetched      ON articles(fetched_at);
CREATE INDEX idx_articles_content_hash ON articles(content_hash);
CREATE INDEX idx_articles_title_hash   ON articles(title_hash);
CREATE INDEX idx_articles_url_hash     ON articles(url_hash);
CREATE INDEX idx_articles_source_time  ON articles(source_id, published_at);
-- latency stats must be filterable by trust (correction 1)
CREATE INDEX idx_articles_trust_time   ON articles(published_at_trust, fetched_at);

-- correction 4: Tier 0 entries are often title+link only. Fetch the linked document once,
-- at first sight, Tier 0 only. Raw HTML is the substrate; extracted text is derived.
CREATE TABLE article_documents (
    id             INTEGER PRIMARY KEY,
    article_id     INTEGER NOT NULL UNIQUE REFERENCES articles(id),
    url_fetched    TEXT    NOT NULL,
    http_status    INTEGER,
    content_type   TEXT,
    raw_body_zlib  BLOB,
    raw_body_sha256 TEXT,
    raw_body_bytes INTEGER,
    error_class    TEXT,
    fetched_at     TEXT    NOT NULL,
    created_at     TEXT    NOT NULL
);

-- An article insert that was suppressed by a uniqueness constraint AND whose content
-- differs from the row that blocked it. A plain re-fetch is not recorded here (it is the
-- normal case, counted in fetch_log.items_new); only suppressions that may have discarded
-- a genuinely different record are, so they are findable individually rather than as an
-- aggregate count. raw_payload_id always points at the retained verbatim payload.
CREATE TABLE ingest_suppressions (
    id                    INTEGER PRIMARY KEY,
    source_id             INTEGER NOT NULL REFERENCES sources(id),
    raw_payload_id        INTEGER NOT NULL REFERENCES raw_payloads(id),
    reason                TEXT    NOT NULL CHECK (reason IN
                                  ('revision_same_url','guid_reuse','constraint_other')),
    existing_article_id   INTEGER REFERENCES articles(id),
    url_canonical         TEXT    NOT NULL,
    content_hash          TEXT    NOT NULL,
    existing_content_hash TEXT,
    detail                TEXT,
    detected_at           TEXT    NOT NULL
);
CREATE INDEX idx_ingest_suppressions_source ON ingest_suppressions(source_id, detected_at);

-- A document date selector that stops matching must fail loudly. Every miss is recorded
-- here with the rules that were tried, and the per-source match rate is surfaced in
-- `sources check`; a rate below the configured floor marks the source degraded.
CREATE TABLE document_extraction_failures (
    id            INTEGER PRIMARY KEY,
    source_id     INTEGER NOT NULL REFERENCES sources(id),
    article_url   TEXT    NOT NULL,
    http_status   INTEGER,
    stage         TEXT    NOT NULL CHECK (stage IN ('fetch','decode','selector','date_parse')),
    rules_tried   TEXT    NOT NULL DEFAULT '[]',
    detail        TEXT,
    extractor_version TEXT NOT NULL,
    detected_at   TEXT    NOT NULL
);
CREATE INDEX idx_docfail_source ON document_extraction_failures(source_id, detected_at);

CREATE TABLE fetch_log (
    id            INTEGER PRIMARY KEY,
    source_id     INTEGER NOT NULL REFERENCES sources(id),
    started_at    TEXT    NOT NULL,
    finished_at   TEXT,
    http_status   INTEGER,
    not_modified  INTEGER NOT NULL DEFAULT 0 CHECK (not_modified IN (0,1)),
    response_ms   REAL,
    bytes         INTEGER,
    items_seen    INTEGER NOT NULL DEFAULT 0,
    items_new     INTEGER NOT NULL DEFAULT 0,
    error_class   TEXT,
    error_msg     TEXT
);
CREATE INDEX idx_fetch_log_source_time ON fetch_log(source_id, started_at);
CREATE INDEX idx_fetch_log_time        ON fetch_log(started_at);

-- ---------------------------------------------------------- derived tier
-- Everything below this line is rebuildable from the raw tier with the network off.

CREATE TABLE processing_runs (
    run_id       INTEGER PRIMARY KEY,
    kind         TEXT    NOT NULL,   -- 'tag' | 'entity' | 'extract' | 'score' | 'dedup' | 'link'
    version      TEXT    NOT NULL,
    config_hash  TEXT    NOT NULL,
    started_at   TEXT    NOT NULL,
    finished_at  TEXT,
    subject_count INTEGER NOT NULL DEFAULT 0
);
CREATE INDEX idx_processing_runs_kind ON processing_runs(kind, started_at);

CREATE TABLE article_body_text (
    article_id        INTEGER NOT NULL REFERENCES articles(id),
    extractor_version TEXT    NOT NULL,
    body_text         TEXT    NOT NULL,
    body_chars        INTEGER NOT NULL,
    created_at        TEXT    NOT NULL,
    PRIMARY KEY (article_id, extractor_version)
) WITHOUT ROWID;

CREATE TABLE article_tags (
    article_id     INTEGER NOT NULL REFERENCES articles(id),
    tag            TEXT    NOT NULL,
    tag_type       TEXT    NOT NULL CHECK (tag_type IN ('sector','macro','event_family')),
    score          REAL    NOT NULL,
    matched_terms  TEXT    NOT NULL DEFAULT '[]',   -- JSON, sorted
    tagger_version TEXT    NOT NULL,
    PRIMARY KEY (article_id, tag, tagger_version)
) WITHOUT ROWID;
CREATE INDEX idx_article_tags_tag ON article_tags(tag, tagger_version);

CREATE TABLE entities (
    id          INTEGER PRIMARY KEY,
    kind        TEXT    NOT NULL CHECK (kind IN
                        ('listed_company','regulator','ministry','scheme','index','person','other')),
    symbol      TEXT,
    name        TEXT    NOT NULL,
    isin        TEXT,
    series      TEXT,
    idf         REAL,                  -- specificity weight; low-IDF entities cannot gate a link
    active      INTEGER NOT NULL DEFAULT 1 CHECK (active IN (0,1)),
    source      TEXT    NOT NULL,      -- 'nse_equity_list' | 'config'
    updated_at  TEXT    NOT NULL,
    UNIQUE (kind, symbol),
    UNIQUE (kind, name)
);

CREATE TABLE entity_aliases (
    id           INTEGER PRIMARY KEY,
    entity_id    INTEGER NOT NULL REFERENCES entities(id) ON DELETE CASCADE,
    alias        TEXT    NOT NULL,
    alias_norm   TEXT    NOT NULL,
    ambiguous    INTEGER NOT NULL DEFAULT 0 CHECK (ambiguous IN (0,1)),
    UNIQUE (alias_norm, entity_id)
);
CREATE INDEX idx_entity_aliases_norm ON entity_aliases(alias_norm);

CREATE TABLE article_entities (
    article_id     INTEGER NOT NULL REFERENCES articles(id),
    entity_id      INTEGER NOT NULL REFERENCES entities(id),
    match_method   TEXT    NOT NULL,
    match_text     TEXT,
    confidence     REAL    NOT NULL,
    tagger_version TEXT    NOT NULL,
    PRIMARY KEY (article_id, entity_id, tagger_version)
) WITHOUT ROWID;
CREATE INDEX idx_article_entities_entity ON article_entities(entity_id, tagger_version);

-- Rare high-specificity tokens: notification/circular numbers, scheme names, quantities
-- with units, named schemes. Correction 2 requires knowing whether a side has ANY anchor,
-- so absence is recorded implicitly by having no rows for that article.
CREATE TABLE article_anchors (
    article_id        INTEGER NOT NULL REFERENCES articles(id),
    anchor_type       TEXT    NOT NULL CHECK (anchor_type IN
                              ('notification_no','circular_no','scheme','quantity','date_ref','docket','other')),
    anchor_norm       TEXT    NOT NULL,
    anchor_raw        TEXT    NOT NULL,
    extractor_version TEXT    NOT NULL,
    PRIMARY KEY (article_id, anchor_type, anchor_norm, extractor_version)
) WITHOUT ROWID;
CREATE INDEX idx_article_anchors_norm ON article_anchors(anchor_norm, extractor_version);

CREATE TABLE scores (
    subject_type    TEXT    NOT NULL CHECK (subject_type IN ('article','story','event')),
    subject_id      INTEGER NOT NULL,
    score_name      TEXT    NOT NULL,
    value           REAL    NOT NULL,
    components      TEXT    NOT NULL DEFAULT '{}',   -- JSON, key-sorted
    scorer_version  TEXT    NOT NULL,
    computed_at     TEXT    NOT NULL,
    PRIMARY KEY (subject_type, subject_id, score_name, scorer_version)
) WITHOUT ROWID;
CREATE INDEX idx_scores_lookup ON scores(subject_type, score_name, scorer_version, value DESC);

-- ------------------------------------------------------------ STORY layer
-- Deduplication only. Text near-duplication, hours-scale window, high threshold.

CREATE TABLE stories (
    id                  INTEGER PRIMARY KEY,
    story_key           TEXT    NOT NULL UNIQUE,
    canonical_article_id INTEGER NOT NULL REFERENCES articles(id),
    -- write-once t0 block, with the trust it derived from (correction 1)
    first_seen_at       TEXT    NOT NULL,
    first_seen_trust    TEXT    NOT NULL
                                CHECK (first_seen_trust IN ('trusted','inferred','untrusted')),
    first_seen_source_id INTEGER NOT NULL REFERENCES sources(id),
    -- mutable
    corroboration_count INTEGER NOT NULL DEFAULT 1,
    member_count        INTEGER NOT NULL DEFAULT 1,
    last_activity_at    TEXT    NOT NULL,
    dedup_version       TEXT    NOT NULL,
    created_at          TEXT    NOT NULL
);
CREATE INDEX idx_stories_first_seen ON stories(first_seen_at);
CREATE INDEX idx_stories_activity   ON stories(last_activity_at);
CREATE INDEX idx_stories_trust      ON stories(first_seen_trust, first_seen_at);

CREATE TABLE story_members (
    story_id      INTEGER NOT NULL REFERENCES stories(id),
    article_id    INTEGER NOT NULL UNIQUE REFERENCES articles(id),
    match_method  TEXT    NOT NULL CHECK (match_method IN ('seed','url','title_hash','near_dup')),
    similarity    REAL,
    dedup_version TEXT    NOT NULL,
    added_at      TEXT    NOT NULL,
    PRIMARY KEY (story_id, article_id)
) WITHOUT ROWID;

-- ------------------------------------------------------------ EVENT layer
-- A real-world occurrence. Linked by entities + supergroup + continuity. NOT text similarity.

CREATE TABLE events (
    id                   INTEGER PRIMARY KEY,
    event_key            TEXT    NOT NULL UNIQUE,
    title                TEXT    NOT NULL,          -- display only, mutable
    supergroup           TEXT    NOT NULL,          -- coarse gate group (correction 3)
    primary_family       TEXT,                      -- fine-grained, display/analysis
    state                TEXT    NOT NULL CHECK (state IN
                                 ('rumoured','reported','official','implemented','amended','reversed')),
    -- write-once t0 block
    first_seen_at        TEXT    NOT NULL,
    first_seen_trust     TEXT    NOT NULL
                                 CHECK (first_seen_trust IN ('trusted','inferred','untrusted')),
    first_seen_article_id INTEGER NOT NULL REFERENCES articles(id),
    -- mutable
    last_activity_at     TEXT    NOT NULL,
    dormant_at           TEXT,
    superseded_by        INTEGER REFERENCES events(id),
    linker_version       TEXT    NOT NULL,
    created_at           TEXT    NOT NULL
);
CREATE INDEX idx_events_first_seen  ON events(first_seen_at);
CREATE INDEX idx_events_activity    ON events(last_activity_at);
CREATE INDEX idx_events_supergroup  ON events(supergroup, state);
CREATE INDEX idx_events_superseded  ON events(superseded_by);

-- Append-only. The materialised events.state is a convenience; this table is the truth.
CREATE TABLE event_state_transitions (
    id                   INTEGER PRIMARY KEY,
    event_id             INTEGER NOT NULL REFERENCES events(id),
    from_state           TEXT,
    to_state             TEXT    NOT NULL CHECK (to_state IN
                                 ('rumoured','reported','official','implemented','amended','reversed')),
    at_utc               TEXT    NOT NULL,
    at_trust             TEXT    NOT NULL
                                 CHECK (at_trust IN ('trusted','inferred','untrusted')),
    triggering_article_id INTEGER REFERENCES articles(id),
    triggering_story_id  INTEGER REFERENCES stories(id),
    rule_id              TEXT,
    rule_version         TEXT    NOT NULL,
    created_at           TEXT    NOT NULL
);
CREATE INDEX idx_est_event ON event_state_transitions(event_id, at_utc);
CREATE INDEX idx_est_state ON event_state_transitions(to_state, at_utc);

-- Many-to-many by design: the common ambiguous case never requires a merge decision.
CREATE TABLE story_event_links (
    id                  INTEGER PRIMARY KEY,
    story_id            INTEGER NOT NULL REFERENCES stories(id),
    event_id            INTEGER NOT NULL REFERENCES events(id),
    confidence          REAL    NOT NULL,
    method              TEXT    NOT NULL,
    components          TEXT    NOT NULL DEFAULT '{}',  -- JSON, key-sorted score breakdown
    anchors_present     INTEGER NOT NULL DEFAULT 0 CHECK (anchors_present IN (0,1)),
    linker_version      TEXT    NOT NULL,
    from_candidate_id   INTEGER,
    created_at          TEXT    NOT NULL,
    UNIQUE (story_id, event_id)
);
CREATE INDEX idx_sel_event ON story_event_links(event_id, confidence DESC);

-- Uncertain linkage is recorded here and left unresolved. Never auto-promoted.
CREATE TABLE candidate_links (
    id             INTEGER PRIMARY KEY,
    story_id       INTEGER NOT NULL REFERENCES stories(id),
    event_id       INTEGER NOT NULL REFERENCES events(id),
    confidence     REAL    NOT NULL,
    components     TEXT    NOT NULL DEFAULT '{}',
    anchors_present INTEGER NOT NULL DEFAULT 0 CHECK (anchors_present IN (0,1)),
    surfaced_reason TEXT   NOT NULL,   -- 'score' | 'early_state' (correction 2)
    status         TEXT    NOT NULL DEFAULT 'unresolved'
                           CHECK (status IN ('unresolved','accepted','rejected')),
    linker_version TEXT    NOT NULL,
    created_at     TEXT    NOT NULL,
    resolved_at    TEXT,
    resolved_by    TEXT,
    UNIQUE (story_id, event_id)
);
CREATE INDEX idx_candidate_links_open ON candidate_links(status, confidence DESC);

-- Non-destructive. An incorrect merge is reversed by setting reverted_at and clearing
-- events.superseded_by. No row is ever deleted.
CREATE TABLE event_merges (
    id                INTEGER PRIMARY KEY,
    kept_event_id     INTEGER NOT NULL REFERENCES events(id),
    absorbed_event_id INTEGER NOT NULL REFERENCES events(id),
    confidence        REAL,
    reason            TEXT    NOT NULL,
    created_by        TEXT    NOT NULL,
    created_at        TEXT    NOT NULL,
    reverted_at       TEXT,
    reverted_reason   TEXT
);
CREATE INDEX idx_event_merges_absorbed ON event_merges(absorbed_event_id);

-- A later-discovered earlier story does NOT rewrite t0. It files an audit row here.
CREATE TABLE event_t0_revisions (
    id                    INTEGER PRIMARY KEY,
    event_id              INTEGER NOT NULL REFERENCES events(id),
    current_first_seen_at TEXT    NOT NULL,
    proposed_first_seen_at TEXT   NOT NULL,
    proposed_trust        TEXT    NOT NULL,
    proposed_article_id   INTEGER NOT NULL REFERENCES articles(id),
    detected_at           TEXT    NOT NULL,
    status                TEXT    NOT NULL DEFAULT 'open'
                                  CHECK (status IN ('open','accepted','rejected')),
    resolved_at           TEXT
);
CREATE INDEX idx_t0_revisions_open ON event_t0_revisions(status, detected_at);

-- ------------------------------------------------------------------ views

-- Both t0s, surfaced separately. t0_information is first public appearance including
-- rumour; t0_official is the transition into the official state. Different questions.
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

CREATE VIEW v_source_health AS
SELECT
    s.id, s.key, s.name, s.tier, s.status, s.enabled,
    s.consecutive_failures, s.timestamp_trust, s.poll_interval_sec,
    s.last_success_at, s.last_item_at,
    (SELECT COUNT(*) FROM fetch_log f
      WHERE f.source_id = s.id AND f.started_at > datetime('now','-24 hours')) AS polls_24h,
    (SELECT COUNT(*) FROM fetch_log f
      WHERE f.source_id = s.id AND f.started_at > datetime('now','-24 hours')
        AND f.error_class IS NOT NULL) AS errors_24h,
    (SELECT COUNT(*) FROM articles a
      WHERE a.source_id = s.id AND a.fetched_at > datetime('now','-24 hours')) AS articles_24h
FROM sources s;

-- Anchors available to a story = union over its member articles (correction 2 needs to
-- know whether a side has any anchors at all before weighting anchor overlap).
CREATE VIEW v_story_anchors AS
SELECT sm.story_id, aa.anchor_type, aa.anchor_norm, aa.extractor_version
FROM story_members sm
JOIN article_anchors aa ON aa.article_id = sm.article_id
GROUP BY sm.story_id, aa.anchor_type, aa.anchor_norm, aa.extractor_version;
