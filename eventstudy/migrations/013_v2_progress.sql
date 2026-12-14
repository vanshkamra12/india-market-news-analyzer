-- Brain v2 (HYPOTHESES.md, "Brain v2", registered 2026-11-03). The study runs ONCE when the main test
-- reaches 100 clean, independent observations. Until then nothing computes an event return; these
-- tables record only grades and counts.
--
-- CLEAN is a graded property, because the blind grade of the mechanical rules found ~15% of qualifying
-- events to be real discrete events in the rule's family (L108). An observation is clean when at least
-- one event on that (index, day 0) was labelled real_event, with the rule's family, by BOTH graders.

-- One row per (seeding article, grader, prompt version). Keyed on the seeding article because event
-- ids change on every rebuild and the seeding article does not. packet_sha256 is the hash of exactly
-- what the grader saw, so a later rebuild that changes an event's early membership is detectable.
CREATE TABLE v2_grades (
    id               INTEGER PRIMARY KEY,
    seed_article_id  INTEGER NOT NULL,
    rule_family      TEXT    NOT NULL,
    rule_index       TEXT    NOT NULL,
    packet_sha256    TEXT    NOT NULL,
    grader           TEXT    NOT NULL CHECK (grader IN ('g1', 'g2')),
    prompt_version   TEXT    NOT NULL,
    type             TEXT    NOT NULL CHECK (type IN ('real_event','commentary','market_report','other')),
    family           TEXT    NOT NULL CHECK (family IN ('policy','regulatory','trade','commodity',
                                                        'geopolitical','none_of_these')),
    sector           TEXT    NOT NULL,
    note             TEXT,
    graded_at        TEXT    NOT NULL,
    UNIQUE (seed_article_id, grader, prompt_version)
);
CREATE TRIGGER trg_v2_grades_no_update BEFORE UPDATE ON v2_grades
BEGIN
    SELECT RAISE(ABORT, 'v2_grades is write-once: a grade revised after the fact is not blind');
END;
CREATE TRIGGER trg_v2_grades_no_delete BEFORE DELETE ON v2_grades
BEGIN
    SELECT RAISE(ABORT, 'v2_grades is write-once');
END;

-- One row per weekly count, written once. A counter whose history can be edited could be made to
-- reach its trigger on a convenient day.
CREATE TABLE v2_progress (
    id                   INTEGER PRIMARY KEY,
    counted_at           TEXT    NOT NULL,
    rules_version        TEXT    NOT NULL,
    prompt_version       TEXT    NOT NULL,
    snapshot_articles    INTEGER NOT NULL,
    events_total         INTEGER NOT NULL,
    events_last_t0       TEXT,
    prices_to            TEXT    NOT NULL,
    main_events          INTEGER NOT NULL,   -- mechanical qualifiers, main test
    main_observations    INTEGER NOT NULL,   -- distinct usable (index, day 0), before grading
    main_ungraded_events INTEGER NOT NULL,   -- awaiting both graders
    clean_observations   INTEGER NOT NULL,   -- THE COUNTER: distinct (index, day 0) with a clean event
    clean_days           INTEGER NOT NULL,
    clean_by_family      TEXT    NOT NULL,   -- JSON
    clean_by_index       TEXT    NOT NULL,   -- JSON
    loosest_observations INTEGER NOT NULL,   -- inferred_1pub arm, mechanical, for scale only
    trigger_reached      INTEGER NOT NULL CHECK (trigger_reached IN (0, 1))
);
CREATE TRIGGER trg_v2_progress_no_update BEFORE UPDATE ON v2_progress
BEGIN
    SELECT RAISE(ABORT, 'v2_progress is write-once');
END;
CREATE TRIGGER trg_v2_progress_no_delete BEFORE DELETE ON v2_progress
BEGIN
    SELECT RAISE(ABORT, 'v2_progress is write-once');
END;
