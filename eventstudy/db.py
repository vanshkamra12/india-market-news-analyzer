"""The event-study module's own SQLite database and migrations.

Deliberately separate from newsfeed/db.py. The news corpus is opened read-only from a snapshot and
never written; this is where everything this module produces lives.
"""
from __future__ import annotations

import hashlib
import sqlite3
from pathlib import Path

ROOT = Path(__file__).resolve().parent
MIGRATIONS_DIR = ROOT / "migrations"
DB_PATH = ROOT / "data" / "eventstudy.db"


def _migration_files() -> list[Path]:
    """Numbered migrations, in order, ignoring dot-prefixed names.

    Same filter as newsfeed/db.py, for the same reason: macOS AppleDouble sidecars match `*.sql`
    and are binary, which killed migration discovery on the ingestion host. A migration name must
    begin with a digit, so this cannot hide a real one.
    """
    return sorted(p for p in MIGRATIONS_DIR.glob("*.sql")
                  if not p.name.startswith(".") and p.name[0].isdigit())


def connect(path: Path | str | None = None, *, readonly: bool = False) -> sqlite3.Connection:
    p = Path(path) if path else DB_PATH
    p.parent.mkdir(parents=True, exist_ok=True)
    if readonly:
        conn = sqlite3.connect(f"file:{p}?mode=ro", uri=True, timeout=30)
    else:
        conn = sqlite3.connect(p, timeout=30)
        conn.execute("PRAGMA journal_mode=WAL")
    conn.row_factory = sqlite3.Row
    conn.execute("PRAGMA foreign_keys=ON")
    return conn


def migrate(conn: sqlite3.Connection) -> list[str]:
    conn.execute("""
        CREATE TABLE IF NOT EXISTS schema_migrations (
            version   TEXT PRIMARY KEY,
            checksum  TEXT NOT NULL,
            applied_at TEXT NOT NULL
        )""")
    applied = {r["version"]: r["checksum"]
               for r in conn.execute("SELECT version, checksum FROM schema_migrations")}
    done: list[str] = []
    for path in _migration_files():
        version = path.stem
        text = path.read_text(encoding="utf-8")
        checksum = hashlib.sha256(text.encode()).hexdigest()
        if version in applied:
            if applied[version] != checksum:
                raise RuntimeError(
                    f"migration {version} was edited after being applied "
                    f"(recorded {applied[version][:12]}, file {checksum[:12]}). "
                    "Write a new migration instead.")
            continue
        conn.executescript(text)
        conn.execute("INSERT INTO schema_migrations(version, checksum, applied_at) "
                     "VALUES (?,?,datetime('now'))", (version, checksum))
        conn.commit()
        done.append(version)
    return done


def news_snapshot(path: str | Path) -> sqlite3.Connection:
    """Open a news-corpus snapshot READ-ONLY.

    Enforced with SQLite's own uri mode=ro rather than by intention: this module is forbidden to
    write to the corpus, and a convention is not an enforcement.
    """
    p = Path(path)
    if not p.exists():
        raise FileNotFoundError(f"no news snapshot at {p}")
    conn = sqlite3.connect(f"file:{p}?mode=ro", uri=True, timeout=30)
    conn.row_factory = sqlite3.Row
    return conn
