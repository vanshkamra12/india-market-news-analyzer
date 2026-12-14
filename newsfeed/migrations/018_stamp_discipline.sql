-- ITEM 2 of the week-38 review: 21% of latency rows are arithmetically incoherent (total
-- latency smaller than our own detection latency), and the incoherence CONCENTRATES in
-- timestamps classified `trusted` -- 25.7%, against 6.0% inferred and 0.3% document.
--
-- Investigating what the offenders actually stamp settled the mechanism. Measuring
-- (published_at - the moment the item appeared in the feed) per source:
--
--     mint_companies    p50  +43s   58% late
--     livemint_markets  p50  +26s   57% late
--     mint_money        p50  +15s   51% late
--     cnbc18_business   p50  -59s   43% late
--     pib_english       p50 -305s    0% late
--     rbi_press         p50 -333s    1% late
--
-- These publishers are not fabricating times. They stamp at SYNDICATION time -- the moment
-- the item is pushed or updated in the feed -- rather than at publication, so the value
-- straddles zero and is sometimes minutes later than our own first sight of it. A genuine
-- publication timestamp always precedes feed appearance, as PIB's and RBI's do.
--
-- The consequence is not that the timestamp is wrong by much; it is that it carries almost
-- no information beyond `fetched_at`, while being labelled `trusted`. That is a t0 problem,
-- not a reporting cosmetic: first_seen_at is the reference for every future abnormal-return
-- window, and a t0 derived from a syndication stamp is feed-update time presented as
-- publication time.
--
-- CHOSEN FIX: a sub-class, not a demotion of the raw value to `inferred`.
--   * `inferred` means WE derived the value; these timestamps really are feed-supplied and
--     really are plausible to within minutes, so calling them inferred would misdescribe
--     them in the other direction and discard usable precision.
--   * The property is per-SOURCE (a publishing-pipeline characteristic), not per-item, so
--     it belongs on `sources` where it can be assessed over a sample and re-assessed.
--   * It is expressed as a source-level discipline plus the existing per-item
--     `published_at_flags` rather than as a new value in the `published_at_trust` CHECK,
--     because widening that enum means rebuilding `articles` -- the immutable, append-only
--     core table carrying the immutability triggers. Rebuilding it to record a fact about
--     publishers would be the most dangerous possible way to store this.
--   * Where it actually matters, it DOES demote: the t0 path treats a syndication stamp as
--     `inferred` when deriving first_seen_trust, so t0 never claims `trusted` on a value
--     that was not corroborated against fetch time.
ALTER TABLE sources ADD COLUMN stamp_discipline TEXT NOT NULL DEFAULT 'unknown'
    CHECK (stamp_discipline IN ('unknown', 'publication', 'syndication'));
ALTER TABLE sources ADD COLUMN stamp_late_fraction REAL;
ALTER TABLE sources ADD COLUMN stamp_sample_count INTEGER NOT NULL DEFAULT 0;

-- Paired-value discipline, as elsewhere in this schema: a verdict must not exist without
-- the evidence it was derived from, and evidence must not be recorded without a verdict.
CREATE TRIGGER trg_sources_stamp_discipline_paired
BEFORE UPDATE OF stamp_discipline, stamp_late_fraction, stamp_sample_count ON sources
BEGIN
    SELECT CASE
        WHEN NEW.stamp_discipline != 'unknown' AND NEW.stamp_late_fraction IS NULL THEN
            RAISE(ABORT, 'stamp_discipline verdict requires stamp_late_fraction evidence')
        WHEN NEW.stamp_discipline = 'unknown' AND NEW.stamp_late_fraction IS NOT NULL THEN
            RAISE(ABORT, 'stamp_late_fraction recorded without a stamp_discipline verdict')
        WHEN NEW.stamp_discipline != 'unknown' AND NEW.stamp_sample_count < 30 THEN
            RAISE(ABORT, 'stamp_discipline verdict requires a sample of at least 30 items')
    END;
END;

-- The latency instrument, corrected on both counts found in the week-38 audit.
DROP VIEW IF EXISTS v_latency_decomposition;
CREATE VIEW v_latency_decomposition AS
SELECT
    v.source_key,
    v.tier,
    COUNT(*)                                        AS n,
    s.stamp_discipline,
    -- publisher_floor is only meaningful where published_at is a publication timestamp.
    -- Estimating it as MIN(total latency) on a syndication-stamped source measures the
    -- feed's push interval, not the publisher's floor, which is why it read as low as 3s.
    CASE WHEN s.stamp_discipline = 'syndication' THEN NULL
         ELSE MIN(v.latency_sec) END                AS publisher_floor_sec,
    AVG(v.our_detection_sec)                        AS our_detection_mean_sec,
    MAX(v.our_detection_sec)                        AS our_detection_max_sec,
    AVG(v.latency_sec)                              AS total_latency_mean_sec
FROM v_latency_sample v
JOIN sources s ON s.key = v.source_key
GROUP BY v.source_key, v.tier;
