-- v_coverage_by_day derived its day list from fetch_log, so a day with NO polling produced no
-- row at all. That reproduces the exact failure the table was built to prevent: an event study
-- asking "what was coverage on 2 October?" got an empty result, which reads as no answer rather
-- than as zero coverage. The absence has to be representable.
--
-- The spine now runs continuously from the first poll ever to the later of the last poll and the
-- end of the last outage, so every calendar day in the corpus window has exactly one row and a
-- blind day is explicitly `had_polling = 0`.
DROP VIEW IF EXISTS v_coverage_by_day;
CREATE VIEW v_coverage_by_day AS
WITH bounds AS (
    SELECT substr(MIN(started_at),1,10) AS d0,
           MAX(substr((SELECT MAX(started_at) FROM fetch_log),1,10),
               substr(COALESCE((SELECT MAX(ended_at) FROM ingestion_outages),''),1,10)) AS d1
    FROM fetch_log
),
spine(d, d1) AS (
    SELECT d0, d1 FROM bounds
    UNION ALL
    SELECT date(d, '+1 day'), d1 FROM spine WHERE d < d1
)
SELECT
    s.d                                                                     AS day,
    (SELECT COUNT(*) FROM fetch_log f  WHERE substr(f.started_at,1,10) = s.d) AS polls,
    (SELECT COUNT(*) FROM articles a   WHERE substr(a.fetched_at,1,10) = s.d) AS articles,
    (SELECT COALESCE(SUM(
         MAX(0, (MIN(julianday(s.d) + 1, julianday(o.ended_at))
               - MAX(julianday(s.d),     julianday(o.started_at))) * 86400.0)), 0)
       FROM v_outage_windows o
      WHERE o.started_at < s.d || 'T23:59:59.999Z' AND o.ended_at > s.d)      AS outage_sec,
    CASE WHEN (SELECT COUNT(*) FROM fetch_log f WHERE substr(f.started_at,1,10) = s.d) > 0
         THEN 1 ELSE 0 END                                                   AS had_polling,
    -- Fraction of the day we were actually polling. An event study should discard or flag any
    -- window overlapping a day below its own coverage threshold.
    ROUND(MAX(0.0, 1.0 - (SELECT COALESCE(SUM(
         MAX(0, (MIN(julianday(s.d) + 1, julianday(o.ended_at))
               - MAX(julianday(s.d),     julianday(o.started_at))) * 86400.0)), 0)
       FROM v_outage_windows o
      WHERE o.started_at < s.d || 'T23:59:59.999Z' AND o.ended_at > s.d) / 86400.0), 4)
                                                                             AS coverage_fraction
FROM spine s;
