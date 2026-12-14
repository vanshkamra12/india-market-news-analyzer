-- newsfeed:foreign_keys=off
-- Stock exchanges are entities in their own right (NSE and BSE appear constantly in
-- Indian market copy) and did not fit any existing kind. Both tables are empty, so this
-- is a clean rebuild rather than a data migration.
CREATE TABLE entities_new (
    id          INTEGER PRIMARY KEY,
    kind        TEXT    NOT NULL CHECK (kind IN
                        ('listed_company','regulator','ministry','exchange','scheme',
                         'index','person','other')),
    symbol      TEXT,
    name        TEXT    NOT NULL,
    isin        TEXT,
    series      TEXT,
    idf         REAL,
    active      INTEGER NOT NULL DEFAULT 1 CHECK (active IN (0,1)),
    source      TEXT    NOT NULL,
    updated_at  TEXT    NOT NULL,
    UNIQUE (kind, symbol),
    UNIQUE (kind, name)
);
INSERT INTO entities_new SELECT * FROM entities;
DROP TABLE entities;
PRAGMA legacy_alter_table = ON;
ALTER TABLE entities_new RENAME TO entities;
PRAGMA legacy_alter_table = OFF;
