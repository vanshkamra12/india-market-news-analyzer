-- The event gate rejected 13,394 of 17,209 stories and left no trace of any of them.
-- `_gate_passes()` returned False BEFORE scoring, so a rejected pair produced no row at all:
-- not a link, not a candidate, nothing. That contradicts the error-asymmetry design -- when
-- linkage is uncertain, record it with a confidence and leave it unresolved -- and it is why
-- recall work has been untargetable for three weeks. The largest population in the system was
-- also the least inspectable.
--
-- Deliberately NOT candidate_links. A candidate is a pair the linker scored and declined,
-- which is reviewable and could in principle be promoted. A gate rejection never reached
-- scoring and has no confidence, so filing it alongside candidates would blur exactly the
-- distinction that makes candidates meaningful. There is no promotion path from this table.
--
-- Bounded, because the unbounded form is a cross product. Pair-level rejections are recorded
-- only where the story and the event SHARE AT LEAST ONE ENTITY and the event is already inside
-- the supergroup and recency window applied by the candidate query. Story-level rejections are
-- one row per story by construction.
CREATE TABLE gate_rejections (
    id               INTEGER PRIMARY KEY,
    story_id         INTEGER NOT NULL REFERENCES stories(id),
    -- NULL means the story was rejected before any event was considered.
    event_id         INTEGER REFERENCES events(id),
    clause           TEXT NOT NULL CHECK (clause IN (
                        'no_supergroup',          -- no event_family tag, so nothing to gate within
                        'no_specific_entity',     -- fewer than min_shared specific entities
                        'no_shared_entity',       -- event in window, but no entity in common
                        'non_gating_kinds_only',  -- shared entities exist but all are topical kinds
                        'df_share_too_high',      -- shared entities exist but all are too common
                        'insufficient_topical')), -- topical entities shared, but fewer than the pair minimum
    shared_entity_ids TEXT,     -- JSON array; NULL for story-level rejections
    shared_kinds      TEXT,     -- JSON object {kind: count}; NULL for story-level rejections
    linker_version    TEXT NOT NULL,
    created_at        TEXT NOT NULL,
    -- A pair-level clause requires the pair; a story-level clause forbids it. Paired-value
    -- discipline, as elsewhere in this schema.
    CHECK ((clause IN ('no_supergroup', 'no_specific_entity')
            AND event_id IS NULL AND shared_entity_ids IS NULL)
        OR (clause NOT IN ('no_supergroup', 'no_specific_entity')
            AND event_id IS NOT NULL))
);

CREATE INDEX idx_gate_rejections_clause ON gate_rejections(clause);
CREATE INDEX idx_gate_rejections_story ON gate_rejections(story_id);
CREATE INDEX idx_gate_rejections_event ON gate_rejections(event_id);
