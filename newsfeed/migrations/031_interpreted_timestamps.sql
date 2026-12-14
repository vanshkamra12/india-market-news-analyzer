-- Interpreted timestamps, versioned, derived from the immutable raw string.
--
-- articles.published_at holds the output of a VERSIONED ALGORITHM on a row that can never change.
-- The timestamp parser has now been corrected three times, and each correction stranded the rows
-- parsed before it: 111 NSE filings were stored with published_at = fetched_at because
-- "24-Aug-2026 17:39:16" was unparseable, so a seven-week-old filing looked like it had just
-- arrived. The no-update trigger makes that uncorrectable in place, by design, and deleting rows
-- from an append-only table to fix a derived value is the wrong trade.
--
-- This is the same error as storing a content hash on an immutable row. The fix is the same:
-- articles.published_at_raw stays the source of truth, and every INTERPRETATION of it lives here,
-- keyed by the parser version that produced it. Old versions are retained, so a reparse is
-- auditable and reversible rather than destructive.

CREATE TABLE timestamp_parser_versions (
    version       TEXT PRIMARY KEY,
    is_current    INTEGER NOT NULL DEFAULT 0 CHECK (is_current IN (0, 1)),
    registered_at TEXT NOT NULL,
    note          TEXT
);
-- At most one current version, enforced rather than assumed: v_article_published joins on it, and
-- two current versions would make the effective timestamp of every article ambiguous.
CREATE UNIQUE INDEX ux_tspv_one_current ON timestamp_parser_versions (is_current)
    WHERE is_current = 1;

CREATE TABLE article_timestamps (
    id                 INTEGER PRIMARY KEY,
    article_id         INTEGER NOT NULL REFERENCES articles(id),
    parser_version     TEXT NOT NULL REFERENCES timestamp_parser_versions(version),
    published_at       TEXT NOT NULL,
    trust              TEXT NOT NULL CHECK (trust IN ('trusted','document','inferred','untrusted')),
    flags              TEXT,
    t0_uncertainty_sec REAL,
    created_at         TEXT NOT NULL,
    UNIQUE (article_id, parser_version),
    -- The same paired-value discipline the articles table enforces, so a reinterpretation cannot
    -- be less honest than the original: an observation-time fallback carries its error bar and a
    -- publisher timestamp does not.
    CHECK ((trust = 'untrusted' AND t0_uncertainty_sec IS NOT NULL)
        OR (trust <> 'untrusted'))
);
CREATE INDEX idx_article_timestamps_article ON article_timestamps (article_id);
CREATE INDEX idx_article_timestamps_version ON article_timestamps (parser_version);

-- The effective timestamp: the current parser version where a reinterpretation exists, otherwise
-- the value stored on the article. Every consumer reads this, never articles.published_at.
CREATE VIEW v_article_published AS
SELECT
    a.id                                                   AS article_id,
    a.source_id                                            AS source_id,
    a.fetched_at                                           AS fetched_at,
    a.published_at_raw                                     AS published_at_raw,
    COALESCE(t.published_at, a.published_at)                AS published_at,
    COALESCE(t.trust, a.published_at_trust)                 AS published_at_trust,
    COALESCE(t.flags, a.published_at_flags)                 AS published_at_flags,
    COALESCE(t.t0_uncertainty_sec, a.t0_uncertainty_sec)    AS t0_uncertainty_sec,
    COALESCE(t.parser_version, 'original')                  AS timestamp_parser_version,
    CASE WHEN t.id IS NULL THEN 0 ELSE 1 END                AS reinterpreted,
    a.our_detection_sec                                     AS our_detection_sec,
    a.revision_of                                           AS revision_of
FROM articles a
LEFT JOIN timestamp_parser_versions v ON v.is_current = 1
LEFT JOIN article_timestamps t
       ON t.article_id = a.id AND t.parser_version = v.version;
