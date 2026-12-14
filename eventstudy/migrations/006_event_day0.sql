-- The event -> Indian trading day 0 mapping, derived and rebuildable.
--
-- Two rows per event, one per mapping_mode, so step 4 can run every result twice without
-- recomputing anything:
--
--   'default'  -- published times where published; the series-level inferred default otherwise.
--   'opposite' -- identical for published events; the OPPOSITE assumption for inferred ones.
--
-- A conclusion that survives both modes is timing-insensitive. One that does not is
-- timing-sensitive and must be labelled so, which is only possible if both mappings exist as data.
CREATE TABLE event_day0 (
    id             INTEGER PRIMARY KEY,
    event_id       INTEGER NOT NULL REFERENCES macro_events(id),
    mapping_mode   TEXT NOT NULL CHECK (mapping_mode IN ('default', 'opposite')),
    day0           TEXT,
    -- Never conflate a time the source published with one we assumed. Everything downstream can
    -- filter on this, and the report states the split.
    timing_basis   TEXT NOT NULL CHECK (timing_basis IN ('published', 'inferred_default')),
    assumed_time_local TEXT,
    session_position TEXT NOT NULL,
    -- For inferred events: does day 0 come out the same whether the announcement is treated as
    -- just after midnight or just before the next? When it does, the missing time cannot affect
    -- this event at all, whatever default is chosen.
    extremes_agree INTEGER,
    computed_at    TEXT NOT NULL,
    UNIQUE (event_id, mapping_mode),
    -- A published time must not carry an assumed one, and an inferred mapping must say what it
    -- assumed. Paired-value discipline again.
    CHECK ((timing_basis = 'published'        AND assumed_time_local IS NULL)
        OR (timing_basis = 'inferred_default' AND assumed_time_local IS NOT NULL))
);
CREATE INDEX idx_event_day0_mode ON event_day0 (mapping_mode, day0);
