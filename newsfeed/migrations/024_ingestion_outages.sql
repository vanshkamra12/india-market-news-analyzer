-- A six-day ingestion outage went unnoticed, and the corpus gives no indication of it:
-- articles simply stop and resume. That is the dangerous shape, because **a missing week looks
-- exactly like a quiet market**. Any future abnormal-return study that reads "no coverage" as
-- "nothing happened" would be drawing a conclusion from our downtime.
--
-- Outages are therefore first-class recorded facts, derived from fetch_log rather than inferred
-- from article timestamps -- fetch_log records polls, so the absence of rows is direct evidence
-- that no polling happened, where an absence of articles could equally mean a quiet period.
CREATE TABLE ingestion_outages (
    id            INTEGER PRIMARY KEY,
    started_at    TEXT NOT NULL,          -- last logged poll before the gap
    ended_at      TEXT,                   -- first logged poll after it; NULL while still open
    duration_sec  REAL,
    cause         TEXT NOT NULL,
    -- 'global' when no source polled; a source key when only one feed was down.
    scope         TEXT NOT NULL DEFAULT 'global',
    detected_from TEXT NOT NULL DEFAULT 'fetch_log',
    notes         TEXT,
    created_at    TEXT NOT NULL,
    UNIQUE (started_at, scope),
    -- An open outage has no end and no duration; a closed one must have both. Paired-value
    -- discipline, as with t0_uncertainty_sec and stamp_discipline.
    CHECK ((ended_at IS NULL AND duration_sec IS NULL)
        OR (ended_at IS NOT NULL AND duration_sec IS NOT NULL AND ended_at > started_at))
);

CREATE INDEX idx_outages_window ON ingestion_outages(started_at, ended_at);

-- Was a given instant inside a recorded outage? The predicate every consumer below shares.
CREATE VIEW v_outage_windows AS
SELECT id, started_at, COALESCE(ended_at, '9999-12-31T23:59:59.999Z') AS ended_at,
       duration_sec, cause, scope
FROM ingestion_outages;

-- 1. LATENCY. An article published during an outage and fetched after it was not detected late
--    by us -- we were not looking. Including it would report our downtime as detection latency
--    and corrupt the one number acceptance criterion 3 rests on. `our_detection_sec > 1800`
--    already excluded most of these as "cold resume", but that threshold is a proxy; this is
--    the actual reason, and it is recorded as such.
DROP VIEW IF EXISTS v_latency_exclusions;
DROP VIEW IF EXISTS v_latency_sample;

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
  AND r.fetch_log_id <> (SELECT MIN(f.id) FROM fetch_log f WHERE f.source_id = a.source_id)
  AND NOT EXISTS (SELECT 1 FROM v_outage_windows o
                   WHERE a.published_at >= o.started_at AND a.published_at < o.ended_at);

CREATE VIEW v_latency_exclusions AS
SELECT
    s.key AS source_key,
    s.tier AS tier,
    CASE
        WHEN EXISTS (SELECT 1 FROM v_outage_windows o
                      WHERE a.published_at >= o.started_at AND a.published_at < o.ended_at)
                                                         THEN 'published during an ingestion outage'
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

-- 2. t0 UNCERTAINTY. A t0 derived from OBSERVATION time (trust 'inferred' or 'untrusted') for an
--    event first seen inside an outage could be wrong by as much as the whole outage: the thing
--    may have been published at any point while we were blind. The error bar is the outage
--    length. A publisher-supplied timestamp is unaffected -- it does not depend on when we
--    looked -- which is why this keys on trust rather than on the window alone.
CREATE VIEW v_event_t0_coverage AS
SELECT
    e.id                      AS event_id,
    e.first_seen_at           AS t0_information,
    e.first_seen_trust        AS t0_information_trust,
    o.id                      AS outage_id,
    o.duration_sec            AS outage_duration_sec,
    CASE WHEN o.id IS NULL THEN 0 ELSE 1 END                      AS t0_inside_outage,
    CASE WHEN o.id IS NOT NULL
              AND e.first_seen_trust IN ('inferred','untrusted')
         THEN o.duration_sec END                                  AS t0_outage_uncertainty_sec,
    CASE WHEN o.id IS NULL THEN 'covered'
         WHEN e.first_seen_trust IN ('inferred','untrusted') THEN 'uncovered: t0 from observation'
         ELSE 'uncovered: t0 publisher-supplied' END               AS coverage
FROM events e
LEFT JOIN v_outage_windows o
       ON e.first_seen_at >= o.started_at AND e.first_seen_at < o.ended_at;

-- 3. COVERAGE FOR EVENT STUDIES. Day-level coverage so a window can be filtered or discarded.
--    `covered_sec` is clipped to the day, so a partial outage shows as partial coverage.
CREATE VIEW v_coverage_by_day AS
WITH days(d) AS (SELECT DISTINCT substr(started_at,1,10) FROM fetch_log)
SELECT
    d                                                        AS day,
    (SELECT COUNT(*) FROM fetch_log f WHERE substr(f.started_at,1,10) = d)      AS polls,
    (SELECT COUNT(*) FROM articles a WHERE substr(a.fetched_at,1,10) = d)       AS articles,
    (SELECT COALESCE(SUM(
         MAX(0, (MIN(julianday(d) + 1, julianday(o.ended_at))
               - MAX(julianday(d),     julianday(o.started_at))) * 86400.0)), 0)
       FROM v_outage_windows o
      WHERE o.started_at < d || 'T23:59:59.999Z' AND o.ended_at > d) AS outage_sec,
    CASE WHEN (SELECT COUNT(*) FROM fetch_log f WHERE substr(f.started_at,1,10) = d) = 0
         THEN 0.0 ELSE 1.0 END                                AS had_polling
FROM days;
