-- newsfeed:foreign_keys=off
--
-- The entity model was scoped to NSE-listed companies plus a few regulators, on the
-- assumption that the linkage gate would be separating company stories. Measurement said
-- otherwise: the hardest near-miss pairs are copper, Iran, gold and crude, which resolve
-- to no entity at all. A commodity story is what the downstream impact engine exists for,
-- and the ethanol/sugar case this project started from is a commodity story before it is
-- a company story.
--
-- entity_type is separate from `kind`: kind describes what the row IS, entity_type
-- describes which populated universe it came from and therefore how it may be used by the
-- linkage gate.
ALTER TABLE entities ADD COLUMN entity_type TEXT;

UPDATE entities SET entity_type = CASE kind
    WHEN 'listed_company' THEN 'equity'
    WHEN 'index'          THEN 'index'
    WHEN 'regulator'      THEN 'institution'
    WHEN 'ministry'       THEN 'institution'
    WHEN 'exchange'       THEN 'institution'
    ELSE 'other' END;

CREATE INDEX idx_entities_type ON entities(entity_type, active);

-- An IPO-stage company is by definition absent from the equity list, and IPO headlines
-- were 19% of the near-miss table. The extracted name never has to be a real listed
-- entity; it only has to be a consistent token distinguishing Priority Jewels from ESDS
-- Software. Lower confidence is recorded on the article_entities link, not here.
CREATE TABLE ipo_stage_names (
    id            INTEGER PRIMARY KEY,
    name_norm     TEXT    NOT NULL UNIQUE,
    name_display  TEXT    NOT NULL,
    pattern       TEXT    NOT NULL,      -- which headline rule extracted it
    occurrences   INTEGER NOT NULL DEFAULT 1,
    first_seen_at TEXT    NOT NULL,
    extractor_version TEXT NOT NULL
);
