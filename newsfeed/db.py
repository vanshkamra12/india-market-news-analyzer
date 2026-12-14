"""SQLite access and migrations.

Single process, WAL mode, one writer. Migrations are plain .sql files applied in
filename order inside a transaction, with their checksum recorded so an edited
migration is detected rather than silently diverging from the live schema.
"""

from __future__ import annotations

import re
import sqlite3
from datetime import datetime, timezone
from pathlib import Path
from typing import Iterator

from .config import Config
from .determinism import sha256_text

MIGRATIONS_DIR = Path(__file__).parent / "migrations"


def utcnow() -> str:
    """UTC timestamp in the one format used everywhere in the database."""
    return datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%S.%f")[:-3] + "Z"


def connect(cfg: Config, *, readonly: bool = False) -> sqlite3.Connection:
    """Open the database with the pragmas this system depends on."""
    path = cfg.db_path
    path.parent.mkdir(parents=True, exist_ok=True)

    if readonly:
        conn = sqlite3.connect(f"file:{path}?mode=ro", uri=True, isolation_level=None)
    else:
        conn = sqlite3.connect(path, isolation_level=None)

    conn.row_factory = sqlite3.Row
    conn.execute(f"PRAGMA busy_timeout = {int(cfg.get('database.busy_timeout_ms'))}")
    conn.execute("PRAGMA foreign_keys = ON")          # required: the schema leans on FKs
    conn.execute("PRAGMA recursive_triggers = ON")
    if not readonly:
        if cfg.get("database.wal"):
            conn.execute("PRAGMA journal_mode = WAL")  # many readers, one writer, no server
        conn.execute("PRAGMA synchronous = NORMAL")
    return conn


def _ensure_migrations_table(conn: sqlite3.Connection) -> None:
    conn.execute(
        """
        CREATE TABLE IF NOT EXISTS schema_migrations (
            version    TEXT PRIMARY KEY,
            checksum   TEXT NOT NULL,
            applied_at TEXT NOT NULL
        )
        """
    )


def _migration_files() -> list[Path]:
    """Numbered migrations, in order.

    Dot-prefixed names are excluded. Copying the project to the Oracle VM carried macOS
    AppleDouble sidecars across -- `._001_initial.sql` and twenty-six siblings, 163 bytes of
    binary resource fork each -- and `*.sql` matched every one of them. `pending()` then died on
    `UnicodeDecodeError: 'utf-8' codec can't decode byte 0xa3`, so the production host could not
    apply any future migration at all. Nothing surfaced it: the daemon never calls migrate(), the
    database was already current, and only running the test suite ON the VM found it.

    A migration name must start with a digit, so this filter cannot hide a real one.
    """
    return sorted(p for p in MIGRATIONS_DIR.glob("*.sql")
                  if not p.name.startswith(".") and p.name[0].isdigit())


def pending(conn: sqlite3.Connection) -> list[Path]:
    """Migrations not yet applied, in order. Raises if an applied file was edited."""
    _ensure_migrations_table(conn)
    applied = {
        row["version"]: row["checksum"]
        for row in conn.execute("SELECT version, checksum FROM schema_migrations")
    }
    out: list[Path] = []
    for path in _migration_files():
        version = path.stem
        checksum = sha256_text(path.read_text(encoding="utf-8"))
        if version in applied:
            if applied[version] != checksum:
                raise RuntimeError(
                    f"migration {version} was modified after being applied "
                    f"(recorded {applied[version][:12]}, file {checksum[:12]}). "
                    "Write a new migration instead of editing an applied one."
                )
            continue
        out.append(path)
    return out


_VERSION_RE = re.compile(r"^[A-Za-z0-9_]+$")


def _sql_str(value: str) -> str:
    """Quote a generated literal for embedding in a migration script.

    executescript() cannot bind parameters, and it implicitly commits any open
    transaction -- so the bookkeeping INSERT has to travel inside the same script as
    the DDL, or a crash between the two would leave the schema and the ledger
    disagreeing. Only values this module generates are ever passed here.
    """
    if "\x00" in value:
        raise ValueError("null byte in SQL literal")
    return "'" + value.replace("'", "''") + "'"


def migrate(conn: sqlite3.Connection) -> list[str]:
    """Apply pending migrations. Idempotent: a second call is a no-op.

    Each migration runs as one transaction together with its schema_migrations row,
    so a failure part-way leaves neither the DDL nor the ledger entry behind.
    """
    applied: list[str] = []
    for path in pending(conn):
        version = path.stem
        needs_fk_off = "newsfeed:foreign_keys=off" in path.read_text(encoding="utf-8")
        if not _VERSION_RE.match(version):
            raise RuntimeError(f"migration filename must be [A-Za-z0-9_]: {path.name}")
        sql = path.read_text(encoding="utf-8")
        script = (
            "BEGIN;\n"
            f"{sql}\n"
            "INSERT INTO schema_migrations(version, checksum, applied_at) VALUES ("
            f"{_sql_str(version)},{_sql_str(sha256_text(sql))},{_sql_str(utcnow())});\n"
            "COMMIT;\n"
        )
        # A table rebuild (the only way to drop a UNIQUE constraint in SQLite) must run
        # with foreign keys disabled, and PRAGMA foreign_keys cannot be changed inside a
        # transaction. The migration declares this need explicitly rather than the runner
        # guessing, and foreign_key_check runs before the commit either way.
        if needs_fk_off:
            conn.execute("PRAGMA foreign_keys = OFF")
        try:
            conn.executescript(script)
            if needs_fk_off:
                violations = conn.execute("PRAGMA foreign_key_check").fetchall()
                if violations:
                    raise RuntimeError(
                        f"{len(violations)} foreign key violation(s) after rebuild: "
                        f"{violations[:3]}"
                    )
        except Exception as exc:
            if conn.in_transaction:
                conn.execute("ROLLBACK")
            raise RuntimeError(f"migration failed: {path.name}: {exc}") from None
        finally:
            if needs_fk_off:
                conn.execute("PRAGMA foreign_keys = ON")
        applied.append(version)
    return applied


def schema_version(conn: sqlite3.Connection) -> str | None:
    _ensure_migrations_table(conn)
    row = conn.execute("SELECT MAX(version) AS v FROM schema_migrations").fetchone()
    return row["v"] if row else None


def integrity_report(conn: sqlite3.Connection) -> Iterator[tuple[str, str]]:
    """Facts about the live schema, used by `newsfeed db check`."""
    yield "sqlite_version", sqlite3.sqlite_version
    yield "journal_mode", conn.execute("PRAGMA journal_mode").fetchone()[0]
    yield "foreign_keys", str(conn.execute("PRAGMA foreign_keys").fetchone()[0])
    yield "integrity_check", conn.execute("PRAGMA integrity_check").fetchone()[0]
    yield "foreign_key_check", str(len(conn.execute("PRAGMA foreign_key_check").fetchall()))
    for kind in ("table", "view", "trigger", "index"):
        n = conn.execute(
            "SELECT COUNT(*) FROM sqlite_master WHERE type=? AND name NOT LIKE 'sqlite_%'",
            (kind,),
        ).fetchone()[0]
        yield f"{kind}s", str(n)
