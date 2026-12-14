-- `df_share` -- an entity's document-frequency share, the parameter the event gate turns on -- was
-- recomputed from the whole live corpus on every run. That makes the gate deterministic for a
-- FIXED corpus but drifting as the corpus grows, and the drift was measured: a replica rebuilt
-- from a snapshot taken minutes after the stored run produced 3,368 events against 3,374 from an
-- IDENTICAL story layer. Nothing about the linker changed; only the denominator did.
--
-- The consequence is that event counts are comparable only WITHIN a snapshot, which silently
-- invalidated several week-on-week deltas reported in weeks 39-43: each was attributed to a
-- specific change when part of it was the denominator moving underneath.
--
-- This is the same problem IDF already had and already solved. `idf_snapshots` exists because
-- "the same pair scored 0.52 against 155 documents and something else against more", and every
-- stored similarity records the snapshot that produced it. df_share now gets the identical
-- treatment: a stored gate decision is only interpretable alongside the df_share that produced it.
CREATE TABLE df_share_snapshots (
    id           INTEGER PRIMARY KEY,
    label        TEXT    NOT NULL UNIQUE,
    fingerprint  TEXT    NOT NULL,
    n_docs       INTEGER NOT NULL,          -- the denominator: originals in the corpus
    n_entities   INTEGER NOT NULL,
    config_hash  TEXT    NOT NULL,
    created_at   TEXT    NOT NULL,
    active       INTEGER NOT NULL DEFAULT 0 CHECK (active IN (0, 1))
);

CREATE TABLE df_share_values (
    snapshot_id  INTEGER NOT NULL REFERENCES df_share_snapshots(id),
    entity_id    INTEGER NOT NULL REFERENCES entities(id),
    df           INTEGER NOT NULL,
    df_share     REAL    NOT NULL,
    PRIMARY KEY (snapshot_id, entity_id)
);

CREATE INDEX idx_df_share_values_snapshot ON df_share_values(snapshot_id);

-- A gate decision records which df_share produced it, for the same reason a similarity score
-- records its IDF snapshot: without it the decision cannot be reproduced or compared.
ALTER TABLE story_event_links ADD COLUMN df_share_snapshot_id INTEGER
    REFERENCES df_share_snapshots(id);
ALTER TABLE gate_rejections ADD COLUMN df_share_snapshot_id INTEGER
    REFERENCES df_share_snapshots(id);
