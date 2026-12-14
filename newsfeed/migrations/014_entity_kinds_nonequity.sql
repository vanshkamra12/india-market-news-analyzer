-- newsfeed:foreign_keys=off
-- Commodities, currencies and geographies are entities in their own right. The near-miss
-- analysis showed the hardest pairs are copper, Iran, gold and crude -- none of which an
-- NSE equity list can ever contain, and all of which are exactly what a market-impact
-- engine cares about.
CREATE TABLE entities_new (
    id          INTEGER PRIMARY KEY,
    kind        TEXT    NOT NULL CHECK (kind IN
                        ('listed_company','regulator','ministry','exchange','scheme',
                         'index','person','commodity','currency','geography','other')),
    symbol      TEXT,
    name        TEXT    NOT NULL,
    isin        TEXT,
    series      TEXT,
    idf         REAL,
    active      INTEGER NOT NULL DEFAULT 1 CHECK (active IN (0,1)),
    source      TEXT    NOT NULL,
    entity_type TEXT,
    updated_at  TEXT    NOT NULL,
    UNIQUE (kind, symbol),
    UNIQUE (kind, name)
);
INSERT INTO entities_new (id,kind,symbol,name,isin,series,idf,active,source,entity_type,updated_at)
SELECT id,kind,symbol,name,isin,series,idf,active,source,entity_type,updated_at FROM entities;
DROP TABLE entities;
PRAGMA legacy_alter_table = ON;
ALTER TABLE entities_new RENAME TO entities;
PRAGMA legacy_alter_table = OFF;
CREATE INDEX idx_entities_type ON entities(entity_type, active);
