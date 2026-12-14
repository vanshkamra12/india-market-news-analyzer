-- Detection latency is only meaningful for an item that appeared WHILE we were polling.
--
-- On the first-ever poll of a feed, every item it happens to be carrying is recorded with
-- a latency equal to its age. RBI's notifications feed is low-volume and its newest item
-- was six days old at first contact, producing a Tier 0 "median detection latency" of 5.9
-- days -- a number that says nothing about detection speed and everything about feed
-- cadence. Left in, it would fail acceptance criterion 3 for entirely the wrong reason;
-- worse, a feed that happened to be freshly updated at first contact would PASS it for
-- the wrong reason too.
--
-- So the sample excludes items discovered on a source's first fetch. Those rows remain in
-- `articles` -- they are real news and the raw tier keeps them -- they are simply not
-- evidence about latency.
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
    a.detection_latency_sec AS latency_sec
FROM articles a
JOIN sources s      ON s.id = a.source_id
JOIN raw_payloads r ON r.id = a.raw_payload_id
WHERE a.published_at_trust IN ('trusted','document','inferred')
  AND a.published_at_flags NOT LIKE '%date_only%'
  AND a.published_at_flags NOT LIKE '%stale:%'
  AND r.fetch_log_id IS NOT NULL
  AND r.fetch_log_id <> (SELECT MIN(f.id) FROM fetch_log f WHERE f.source_id = a.source_id);

-- Companion view: what the sample threw away and why. A latency figure quoted without
-- this alongside it is not an honest figure.
CREATE VIEW v_latency_exclusions AS
SELECT
    s.key AS source_key,
    s.tier AS tier,
    CASE
        WHEN a.published_at_trust = 'untrusted'            THEN 'untrusted timestamp'
        WHEN a.published_at_flags LIKE '%date_only%'       THEN 'date only, no clock time'
        WHEN a.published_at_flags LIKE '%stale:%'          THEN 'stale item (dead feed)'
        ELSE 'cold start (first poll of this source)'
    END AS reason,
    COUNT(*) AS n
FROM articles a
JOIN sources s      ON s.id = a.source_id
JOIN raw_payloads r ON r.id = a.raw_payload_id
WHERE a.id NOT IN (SELECT article_id FROM v_latency_sample)
GROUP BY s.key, s.tier, reason;
