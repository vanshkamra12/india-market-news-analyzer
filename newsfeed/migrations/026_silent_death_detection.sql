-- PIB reported `status = active`, `consecutive_failures = 0`, HTTP 200 on every poll, while a
-- misreading of its logs suggested it was storing nothing. It was in fact healthy -- but the
-- episode exposed that the health instruments genuinely CANNOT tell the two apart, because they
-- measure FETCH success, not INGESTION. A feed that downloads perfectly and stores nothing looks
-- identical to a feed whose content simply has not changed.
--
-- The distinguishing signal is whether the body was NEW. PIB never sends 304, so novelty is
-- detected by body hash; an unchanged body short-circuits before parsing and correctly records
-- items_seen = 0. That healthy pattern is indistinguishable from a dead parser unless each poll
-- records whether its body differed from the previous one -- which nothing did.
ALTER TABLE fetch_log ADD COLUMN body_sha256 TEXT;
-- 1 = this body differed from the previously stored hash (genuinely new content)
-- 0 = unchanged body, short-circuited before parsing (normal, not a fault)
ALTER TABLE fetch_log ADD COLUMN body_changed INTEGER;

CREATE INDEX idx_fetch_log_changed ON fetch_log(source_id, started_at)
    WHERE body_changed = 1;

-- A source whose body CHANGED but which stored nothing, repeatedly, is silently dead: new bytes
-- arrived and produced no articles. One such poll is unremarkable (a feed can re-publish the same
-- items with a changed timestamp or ordering); a run of them is not.
--
-- Deliberately keyed on body_changed, not on `items_seen > 0 AND items_new = 0`. The latter is the
-- NORMAL state of any feed that does not short-circuit: cnbc18_business re-sees the same 200 items
-- on every poll and correctly stores none of them.
CREATE VIEW v_ingestion_health AS
SELECT
    s.id                                                        AS source_id,
    s.key                                                       AS source_key,
    s.tier                                                      AS tier,
    s.status                                                    AS status,
    (SELECT COUNT(*) FROM fetch_log f
      WHERE f.source_id = s.id AND f.body_changed = 1)           AS changed_polls,
    (SELECT COUNT(*) FROM fetch_log f
      WHERE f.source_id = s.id AND f.body_changed = 1
        AND COALESCE(f.items_new, 0) = 0)                        AS changed_but_stored_nothing,
    (SELECT MAX(f.started_at) FROM fetch_log f
      WHERE f.source_id = s.id AND COALESCE(f.items_new, 0) > 0) AS last_stored_at,
    (SELECT MAX(f.started_at) FROM fetch_log f
      WHERE f.source_id = s.id AND f.body_changed = 1)           AS last_changed_at,
    -- Consecutive run of changed-body polls that stored nothing, counted back from the newest.
    (SELECT COUNT(*) FROM fetch_log f
      WHERE f.source_id = s.id AND f.body_changed = 1
        AND f.started_at > COALESCE(
              (SELECT MAX(g.started_at) FROM fetch_log g
                WHERE g.source_id = s.id AND COALESCE(g.items_new, 0) > 0), ''))
                                                                AS consecutive_barren
FROM sources s
WHERE s.enabled = 1;
