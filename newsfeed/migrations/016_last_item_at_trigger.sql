-- `sources.last_item_at` has existed since 001 and is read by `v_source_health`, which is
-- the feed staleness instrument. Nothing ever wrote it. After 18,195 ingested articles the
-- column was still NULL for all 25 sources, so the staleness check could not fire: a feed
-- that died would have gone on reporting `last_item_at = NULL` exactly like a healthy one,
-- and the only visible symptom would have been an article count quietly failing to grow.
--
-- Maintained by trigger rather than by the daemon, for the usual reason: the daemon is one
-- writer of articles, and reprocess/backfill paths are others. A trigger cannot be bypassed
-- by a code path written later.
--
-- It records `fetched_at` -- OUR observation clock -- not `published_at`. Staleness means
-- "this feed has not delivered anything new", which is a fact about our fetches. Deriving it
-- from `published_at` would let a publisher with backdated timestamps (LiveMint and CNBC
-- both stamp late; see the latency decomposition) look permanently stale while it was in
-- fact healthy. Revisions count: an outlet editing itself still proves the feed is live.
CREATE TRIGGER trg_sources_last_item_at
AFTER INSERT ON articles
BEGIN
    UPDATE sources
       SET last_item_at = NEW.fetched_at
     WHERE id = NEW.source_id
       AND (last_item_at IS NULL OR last_item_at < NEW.fetched_at);
END;

-- Backfill from what is already stored, so the instrument is correct for the existing corpus
-- and not only for articles ingested from here on.
UPDATE sources
   SET last_item_at = (SELECT MAX(a.fetched_at) FROM articles a WHERE a.source_id = sources.id)
 WHERE EXISTS (SELECT 1 FROM articles a WHERE a.source_id = sources.id);
