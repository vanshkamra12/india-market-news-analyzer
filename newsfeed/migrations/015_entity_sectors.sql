-- newsfeed:foreign_keys=off
-- L17: sector tagging is recall-limited by company coverage. Keyword rules cannot
-- enumerate 2,304 listed companies, and the fresh-sample grade showed false negatives
-- outnumbering false positives two to one with nearly all of them unmapped companies.
--
-- NSE publishes its own industry classification alongside the index constituent lists,
-- so the mapping is official and deterministic rather than invented here.
ALTER TABLE entities ADD COLUMN sector TEXT;
ALTER TABLE entities ADD COLUMN nse_industry TEXT;
CREATE INDEX idx_entities_sector ON entities(sector) WHERE sector IS NOT NULL;

-- A company-derived sector tag is a different kind of claim from a keyword-derived one:
-- it inherits entity matching's precision but an entity mention is not by itself a sector
-- assertion. Acceptance criterion 5 is now measured separately for each, so the
-- derivation must be stored.
ALTER TABLE article_tags ADD COLUMN derivation TEXT NOT NULL DEFAULT 'keyword';
