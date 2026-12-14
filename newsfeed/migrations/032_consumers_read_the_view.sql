-- Point the latency views at the interpreted timestamp instead of the raw column.
--
-- Every consumer of a timestamp must read v_article_published, never articles.published_at, or a
-- parser correction fixes the stored interpretation and changes nothing anybody actually reads.
-- The audit found three views and four code sites; this migration handles the views.
--
-- v_latency_decomposition is left alone: it reads the two views below rather than the articles
-- table, so it inherits the change.

DROP VIEW IF EXISTS v_latency_sample;
DROP VIEW IF EXISTS v_latency_exclusions;

CREATE VIEW v_latency_sample AS
SELECT
    a.id                    AS article_id,
    a.source_id             AS source_id,
    s.tier                  AS tier,
    s.key                   AS source_key,
    v.published_at          AS published_at,
    a.fetched_at            AS fetched_at,
    v.published_at_trust    AS trust,
    a.our_detection_sec     AS our_detection_sec,
    a.detection_latency_sec AS latency_sec,
    v.timestamp_parser_version AS timestamp_parser_version
FROM articles a
JOIN v_article_published v ON v.article_id = a.id
JOIN sources s      ON s.id = a.source_id
JOIN raw_payloads r ON r.id = a.raw_payload_id
WHERE v.published_at_trust IN ('trusted','document','inferred')
  AND v.published_at_flags NOT LIKE '%date_only%'
  AND v.published_at_flags NOT LIKE '%stale:%'
  AND a.revision_of IS NULL
  AND a.our_detection_sec IS NOT NULL
  AND a.our_detection_sec <= 1800.0
  AND r.fetch_log_id IS NOT NULL
  AND r.fetch_log_id <> (SELECT MIN(f.id) FROM fetch_log f WHERE f.source_id = a.source_id)
  AND NOT EXISTS (SELECT 1 FROM v_outage_windows o
                   WHERE v.published_at >= o.started_at AND v.published_at < o.ended_at);

CREATE VIEW v_latency_exclusions AS
SELECT
    s.key AS source_key,
    s.tier AS tier,
    CASE
        WHEN EXISTS (SELECT 1 FROM v_outage_windows o
                      WHERE v.published_at >= o.started_at AND v.published_at < o.ended_at)
                                                         THEN 'published during an ingestion outage'
        WHEN v.published_at_trust = 'untrusted'          THEN 'untrusted timestamp'
        WHEN v.published_at_flags LIKE '%date_only%'     THEN 'date only, no clock time'
        WHEN v.published_at_flags LIKE '%stale:%'        THEN 'stale item (dead feed)'
        WHEN a.revision_of IS NOT NULL                   THEN 'revision, not an original'
        WHEN a.our_detection_sec IS NULL                 THEN 'first ever poll of this source'
        WHEN a.our_detection_sec > 1800.0                THEN 'cold resume (daemon was not running)'
        ELSE 'cold start (first poll of this source)'
    END AS reason,
    COUNT(*) AS n
FROM articles a
JOIN v_article_published v ON v.article_id = a.id
JOIN sources s      ON s.id = a.source_id
JOIN raw_payloads r ON r.id = a.raw_payload_id
WHERE a.id NOT IN (SELECT article_id FROM v_latency_sample)
GROUP BY s.key, s.tier, reason;
