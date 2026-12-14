-- `anticipated` is a distinct state from `rumoured`, and the distinction is the point.
--
-- `rumoured` asserts that the OCCURRENCE was uncertain: nobody knew the ethanol decision was
-- coming. `anticipated` asserts the occurrence was publicly scheduled and only the OUTCOME was
-- uncertain: everyone knew the Fed would rule on 16 September. Reusing `rumoured` for previews
-- would destroy the only distinction the state machine exists to draw, and would make every
-- scheduled release look like leaked information.
--
-- Transition rules: anticipated may advance to official or implemented (the scheduled thing
-- happened) or be reversed (the release was postponed). It may NOT become `rumoured` -- a
-- scheduled event does not become unscheduled. And `rumoured` may become `anticipated`, since
-- a rumoured measure can later acquire a scheduled announcement date.
DROP VIEW IF EXISTS v_event_t0;

-- t0_official now prefers the CALENDAR over a state rule where a calendar entry exists, and
-- records which it used. A scheduled announcement time from the official source is strictly
-- better evidence than the timestamp of whichever article first tripped an `official` regex --
-- which for event 815 never fired at all, leaving t0_official NULL on the one event the whole
-- mechanism was built for.
--
-- warning_lead_sec is NULL for a scheduled event by design, not by omission. Measured against
-- an `anticipated` t0 it would report when the first preview was written, which is not
-- information leakage and would make every routine data release look like a leak.
CREATE VIEW v_event_t0 AS
SELECT
    e.id                          AS event_id,
    e.event_key                   AS event_key,
    e.first_seen_at               AS t0_information,
    e.first_seen_trust            AS t0_information_trust,
    fa.t0_uncertainty_sec         AS t0_information_uncertainty_sec,
    COALESCE(sc.scheduled_at_utc, o.at_utc)          AS t0_official,
    CASE WHEN sc.scheduled_at_utc IS NOT NULL THEN 'trusted'
         ELSE o.at_trust END                          AS t0_official_trust,
    CASE WHEN sc.scheduled_at_utc IS NOT NULL THEN 'calendar'
         WHEN o.at_utc IS NOT NULL THEN 'state_rule'
         ELSE NULL END                                AS t0_official_source,
    sc.id                         AS scheduled_event_id,
    sc.label                      AS scheduled_label,
    sc.source_url                 AS scheduled_source_url,
    CASE WHEN sc.id IS NOT NULL THEN 1 ELSE 0 END     AS is_scheduled,
    -- The suppression is explicit so that a NULL warning lead is interpretable.
    CASE WHEN sc.id IS NOT NULL
         THEN 'scheduled event: lead time measures preview timing, not information leakage'
         ELSE NULL END                                AS warning_lead_suppressed_reason,
    CASE WHEN sc.id IS NOT NULL THEN NULL
         WHEN o.at_utc IS NULL THEN NULL
         ELSE ROUND((julianday(o.at_utc) - julianday(e.first_seen_at)) * 86400.0, 3)
    END                           AS warning_lead_sec
FROM events e
LEFT JOIN articles fa ON fa.id = e.first_seen_article_id
LEFT JOIN (
    SELECT event_id, MIN(at_utc) AS at_utc, at_trust
    FROM event_state_transitions
    WHERE to_state = 'official'
    GROUP BY event_id
) o ON o.event_id = e.id
LEFT JOIN event_schedule_links esl ON esl.event_id = e.id
LEFT JOIN scheduled_events sc ON sc.id = esl.scheduled_id;
