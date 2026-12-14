-- Human verdicts on article pairs. The ONLY table in the schema holding a decision a person made
-- that no amount of recomputation can reproduce.
--
-- `candidate_links` already had `status`, `resolved_at` and `resolved_by` -- a column that exists
-- purely to record WHO decided -- and `clear_event_layer` wipes all 43,740 rows on every event
-- rebuild. That contradicts the error-asymmetry invariant directly: the design says to record an
-- uncertain link and leave it for review, but a reviewer's verdict could not survive the next
-- rebuild. Nothing has been lost yet because no review has happened, but the mechanism was live.
--
-- Candidate SCORING stays derived -- confidence, components and thresholds all change with the
-- linker, and should. Only the verdict is durable.
--
-- KEYED ON A PAIR OF IMMUTABLE ARTICLES, not on seed articles. Seeds were the first proposal and
-- are wrong: a regrouping changes which article seeds a story, so a seed-keyed decision can attach
-- to the wrong story. Demonstrated -- with the similarity threshold moved from 0.60 to 0.70, 107 of
-- 216 seed-keyed references resolved to an unrelated story. An article id never changes, and the
-- pair is exactly what the human looked at.
CREATE TABLE candidate_decisions (
    id          INTEGER PRIMARY KEY,
    article_a   INTEGER NOT NULL REFERENCES articles(id),
    article_b   INTEGER NOT NULL REFERENCES articles(id),
    verdict     TEXT    NOT NULL CHECK (verdict IN ('SAME_EVENT', 'DIFFERENT')),
    decided_by  TEXT    NOT NULL,
    decided_at  TEXT    NOT NULL,
    note        TEXT,
    -- Canonical ordering so a pair has exactly one row however it was offered.
    CHECK (article_a < article_b),
    UNIQUE (article_a, article_b)
);

CREATE INDEX idx_cd_a ON candidate_decisions(article_a);
CREATE INDEX idx_cd_b ON candidate_decisions(article_b);
CREATE INDEX idx_cd_verdict ON candidate_decisions(verdict);

-- Conflicts the linker could not satisfy. Reported, never silently resolved: a must-link that would
-- force two cannot-link articles into one event is a contradiction in the human input, and guessing
-- which verdict to honour would hide a real disagreement.
CREATE TABLE candidate_decision_conflicts (
    id            INTEGER PRIMARY KEY,
    must_link_id  INTEGER NOT NULL REFERENCES candidate_decisions(id),
    blocked_by_id INTEGER NOT NULL REFERENCES candidate_decisions(id),
    detail        TEXT,
    linker_version TEXT NOT NULL,
    detected_at   TEXT NOT NULL
);
