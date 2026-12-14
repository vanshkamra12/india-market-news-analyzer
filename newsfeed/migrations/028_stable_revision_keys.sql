-- `story_canonical_revisions.story_id` and `event_t0_revisions.event_id` point into DERIVED tables.
-- Both tables are archived, because they are audit history that cannot be recreated -- and
-- event_t0_revisions is the audit trail guarding t0, the single most important field here.
--
-- A rebuild reassigns story and event row ids. So after a restore-then-rebuild those references do
-- not dangle, which would at least be obvious: they resolve to a DIFFERENT story or event, quietly
-- and plausibly. An audit row claiming "story 1325's t0 should be revised" would be read against
-- whatever story happens to occupy id 1325 afterwards. A wrong-but-valid pointer is worse than a
-- broken one precisely because nothing complains.
--
-- The fix is to carry a key that survives reprocess. For a story that is its SEEDING article --
-- already what `story_key` is built from, so it is stable by construction. For an event it is
-- `first_seen_article_id`, which is an article id and therefore immutable. Row ids stay for
-- in-session use; the seed columns are what the archive relies on.
ALTER TABLE story_canonical_revisions
    ADD COLUMN story_seed_article_id INTEGER REFERENCES articles(id);
ALTER TABLE event_t0_revisions
    ADD COLUMN event_seed_article_id INTEGER REFERENCES articles(id);

-- Backfill from the current derived layer, while the row ids still mean what they meant.
UPDATE story_canonical_revisions
   SET story_seed_article_id = (
        SELECT m.article_id FROM story_members m
         WHERE m.story_id = story_canonical_revisions.story_id
           AND m.match_method = 'seed' LIMIT 1)
 WHERE story_seed_article_id IS NULL;

-- Fallback for any story with no explicit seed member: its canonical article.
UPDATE story_canonical_revisions
   SET story_seed_article_id = (
        SELECT s.canonical_article_id FROM stories s
         WHERE s.id = story_canonical_revisions.story_id)
 WHERE story_seed_article_id IS NULL;

UPDATE event_t0_revisions
   SET event_seed_article_id = (
        SELECT e.first_seen_article_id FROM events e
         WHERE e.id = event_t0_revisions.event_id)
 WHERE event_seed_article_id IS NULL;

CREATE INDEX idx_scr_seed ON story_canonical_revisions(story_seed_article_id);
CREATE INDEX idx_etr_seed ON event_t0_revisions(event_seed_article_id);
