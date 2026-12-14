-- Detection latency is only meaningful where the publication timestamp is meaningful.
-- Two classes of row must never enter a percentile:
--   * trust = 'untrusted' -- published_at IS fetched_at by construction, so latency is
--     identically zero and would flatter every headline figure toward 0.
--   * the 'date_only' flag -- a date with no clock time parses to midnight, producing a
--     latency of up to 24h that reflects the feed's formatting, not our detection speed.
--
-- Encoding the rule in a view means `stats` cannot get it wrong by forgetting a filter.
CREATE VIEW v_latency_sample AS
SELECT
    a.id            AS article_id,
    a.source_id     AS source_id,
    s.tier          AS tier,
    s.key           AS source_key,
    a.published_at  AS published_at,
    a.fetched_at    AS fetched_at,
    a.published_at_trust AS trust,
    a.detection_latency_sec AS latency_sec
FROM articles a
JOIN sources s ON s.id = a.source_id
WHERE a.published_at_trust IN ('trusted','inferred')
  AND a.published_at_flags NOT LIKE '%date_only%';
