-- Pairs that scored just below the near-duplicate threshold. These are the candidate
-- false negatives -- the stories we failed to collapse -- and they are the only evidence
-- available for tuning the threshold. Recording them is the difference between "0.85
-- looked about right" and knowing what 0.85 actually cost.
CREATE TABLE dedup_near_misses (
    id              INTEGER PRIMARY KEY,
    article_id      INTEGER NOT NULL REFERENCES articles(id),
    candidate_id    INTEGER NOT NULL REFERENCES articles(id),
    similarity      REAL    NOT NULL,
    title_jaccard   REAL    NOT NULL,
    full_jaccard    REAL    NOT NULL,
    threshold       REAL    NOT NULL,
    same_source     INTEGER NOT NULL CHECK (same_source IN (0,1)),
    hours_apart     REAL    NOT NULL,
    dedup_version   TEXT    NOT NULL,
    detected_at     TEXT    NOT NULL,
    UNIQUE (article_id, candidate_id, dedup_version)
);
CREATE INDEX idx_near_misses_sim ON dedup_near_misses(similarity DESC);
