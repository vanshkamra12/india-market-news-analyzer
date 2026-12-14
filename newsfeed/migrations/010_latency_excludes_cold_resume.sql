-- our_detection_sec is the gap since the previous successful poll of a source, which
-- bounds how late we could have been in noticing an item. That is the right definition
-- only while the daemon is actually running.
--
-- Measured during the first market session: every value came out at ~529,000s (6.1 days),
-- because the previous successful poll was six days earlier when the daemon was stopped.
-- The number is arithmetically correct and completely uninformative -- it measures our
-- downtime, not our detection speed. Left in, it would fail the restated acceptance
-- criterion 3 for exactly the wrong reason, in the same way the original criterion
-- measured government RSS infrastructure rather than this system.
--
-- A first poll after a long gap is a cold RESUME and belongs in the same excluded class
-- as a cold START. The cut is 1800s: three times polling.max_interval_sec (600s), so a
-- normally-running daemon is never excluded even when a feed has backed off to its
-- ceiling and jitter is against us.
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
  AND a.our_detection_sec IS NOT NULL
  AND a.our_detection_sec <= 1800.0
  AND r.fetch_log_id IS NOT NULL
  AND r.fetch_log_id <> (SELECT MIN(f.id) FROM fetch_log f WHERE f.source_id = a.source_id);

DROP VIEW v_latency_exclusions;
CREATE VIEW v_latency_exclusions AS
SELECT
    s.key AS source_key,
    s.tier AS tier,
    CASE
        WHEN a.published_at_trust = 'untrusted'          THEN 'untrusted timestamp'
        WHEN a.published_at_flags LIKE '%date_only%'     THEN 'date only, no clock time'
        WHEN a.published_at_flags LIKE '%stale:%'        THEN 'stale item (dead feed)'
        WHEN a.revision_of IS NOT NULL                   THEN 'revision, not an original'
        WHEN a.our_detection_sec IS NULL                 THEN 'first ever poll of this source'
        WHEN a.our_detection_sec > 1800.0                THEN 'cold resume (daemon was not running)'
        ELSE 'cold start (first poll of this source)'
    END AS reason,
    COUNT(*) AS n
FROM articles a
JOIN sources s      ON s.id = a.source_id
JOIN raw_payloads r ON r.id = a.raw_payload_id
WHERE a.id NOT IN (SELECT article_id FROM v_latency_sample)
GROUP BY s.key, s.tier, reason;
