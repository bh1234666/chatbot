"""Fail-closed, checksummed, exclusive and atomic SQLite migration runner."""

from __future__ import annotations

from dataclasses import dataclass
import hashlib
import json
from pathlib import Path
import re
import sqlite3
from typing import Any
from .qq_delivery_schema import canonical_qq_schema, reconcile_qq_schema
from .legacy_evidence_columns import canonical_evidence_schema, reconcile_evidence_schema


# Adapters reconcile explicitly known historical shapes inside the same
# exclusive migration transaction; they never own application startup work.
MIGRATION_HANDLERS = {"MIG-0015": reconcile_qq_schema, "MIG-0016": reconcile_evidence_schema}
SCHEMA_VALIDATORS = {"MIG-0015": canonical_qq_schema, "MIG-0016": canonical_evidence_schema}


def canonical_event_lookup_indexes(connection, statements):
    normalize = lambda value: re.sub(r"[\s\"`\[\];]+", "", str(value)).lower()
    for statement in statements:
        name = statement.split()[2]
        row = connection.execute("SELECT sql FROM sqlite_master WHERE type='index' AND name=?", (name,)).fetchone()
        if row is None or normalize(row[0]) != normalize(statement):
            return False
    return True


SCHEMA_VALIDATORS["MIG-0018"] = canonical_event_lookup_indexes
SCHEMA_VALIDATORS["MIG-0019"] = canonical_event_lookup_indexes


@dataclass(frozen=True, slots=True)
class MigrationDefinition:
    migration_id: str
    from_version: int
    to_version: int
    statement_file: str
    statement_count: int
    checksum_sha256: str


MIGRATIONS = (
    MigrationDefinition("MIG-0001", 0, 1, "MIG-0001.statements.json", 119,
                        "C16D3920F6E4E627A7CBD937B8E4C71A81793D81B391A53CA9C624117715455D"),
    MigrationDefinition("MIG-0002", 1, 2, "MIG-0002.statements.json", 12,
                        "460A5553B9905F19471362F47CBF39A6A6A42CD18C232A187CC0CDAFBF77BB6E"),
    MigrationDefinition("MIG-0003", 2, 3, "MIG-0003.statements.json", 15,
                        "5380534145074F09A27AE188EBE24FD2A33BD523EFA61A049FCDD20780ACA8D1"),
    MigrationDefinition("MIG-0004", 3, 4, "MIG-0004.statements.json", 34,
                        "A346819E2D47CCBFE815C31BA28F66E01F8488C259A860DED288E6C238BDE2A4"),
    MigrationDefinition("MIG-0005", 4, 5, "MIG-0005.statements.json", 4,
                        "4BF2B502E12E655FFD369A005B1FE3594213055E86103EA92FE8492DBEA4B0F8"),
    MigrationDefinition("MIG-0006", 5, 6, "MIG-0006.statements.json", 1,
                        "E08802495D1972FC00BC743B27B44D7ED8F73B31BD8B7DB90DB8112076186EBC"),
    MigrationDefinition("MIG-0007", 6, 7, "MIG-0007.statements.json", 5,
                        "C3022CB2CF3F1324D8A50B7BCAC0B187B2A6B47639392B50384F4E64563A656B"),
    MigrationDefinition("MIG-0008", 7, 8, "MIG-0008.statements.json", 14,
                        "40DD04D96619649E67A77952243CBAD751F4630936F77C8A48DAE2D44A1D1B7E"),
    MigrationDefinition("MIG-0009", 8, 9, "MIG-0009.statements.json", 1,
                        "290EA34C7BF5953668C3156B3FC9F3D537B253068F198EC5FF72A21583F16A5A"),
    MigrationDefinition("MIG-0010", 9, 10, "MIG-0010.statements.json", 6,
                        "1433ACC007EC47917E9361685AE2017734C570CF41977FAD3CEE8F2AB453FBD1"),
    MigrationDefinition("MIG-0011", 10, 11, "MIG-0011.statements.json", 1,
                        "C2C3ED559168D7460D954E47FAE4D0E3DDA9EB34E972260E389A3D6A5BEC7D10"),
    MigrationDefinition("MIG-0012", 11, 12, "MIG-0012.statements.json", 2,
                        "95A7BAB6B11EADBE8578B9F7BB349EAF20B15411297D169069BA952215AC29F7"),
    MigrationDefinition("MIG-0013", 12, 13, "MIG-0013.statements.json", 2,
                        "6CF7F1590036D1F6CBDA3CA156B8699EDB3F7DD36696C2A381A0F159D284A807"),
    MigrationDefinition("MIG-0014", 13, 14, "MIG-0014.statements.json", 2,
                        "36E6B7581B30A99754580665B2BF5058D5EB6D99903BADD990BE4D6965E8BD6E"),
    MigrationDefinition("MIG-0015", 14, 15, "MIG-0015.statements.json", 5,
                        "C246B68DF37EE23F40642BE0AFCB11100289102C1521B921D31753D67654024F"),
    MigrationDefinition("MIG-0016", 15, 16, "MIG-0016.statements.json", 2,
                        "0621088E13162F9B0FCF4ECBE9AF02C3721B84675C1C22D7BA835E7B3B25D083"),
    MigrationDefinition("MIG-0017", 16, 17, "MIG-0017.statements.json", 2,
                        "B9DE6DE608AB524F8BFF9930ED73E4398A2F7ED2FF912EBD53C4BA1D2C55572F"),
    MigrationDefinition("MIG-0018", 17, 18, "MIG-0018.statements.json", 2,
                        "6FB8B609E86D8391D90070E1F4BBADB5F35795F28AB6E0CF31EBB925461B7E6E"),
    MigrationDefinition("MIG-0019", 18, 19, "MIG-0019.statements.json", 1,
                        "9F25C80DEC7C11366ED4280B35A4A741D47080C7303EAC1C22FBDADC4AFAEA5D"),
)

CURRENT_SCHEMA_VERSION = MIGRATIONS[-1].to_version
CURRENT_MIGRATION_IDS = tuple(item.migration_id for item in MIGRATIONS)


class MigrationFailure(RuntimeError):
    pass


class SQLiteMigrationRunner:
    """Applied migrations are immutable; mismatch or partial state keeps readiness false."""

    def __init__(self, database_path: Path, migration_root: Path | None = None) -> None:
        if not isinstance(database_path, Path):
            raise TypeError("database_path must be an exact pathlib.Path")
        if migration_root is not None and not isinstance(migration_root, Path):
            raise TypeError("migration_root must be an exact pathlib.Path")
        self._database_path = database_path
        self._root = migration_root or Path(__file__).resolve().parent

    def _statements(self, definition: MigrationDefinition) -> tuple[str, ...]:
        path = self._root / definition.statement_file
        try:
            raw: Any = json.loads(path.read_text(encoding="utf-8"))
        except (OSError, ValueError) as exc:
            raise MigrationFailure(f"{definition.migration_id} statements are unreadable") from exc
        if (type(raw) is not list or len(raw) != definition.statement_count
                or any(type(statement) is not str or not statement for statement in raw)):
            raise MigrationFailure(f"{definition.migration_id} statement set is not exact")
        canonical = json.dumps(raw, ensure_ascii=False, separators=(",", ":"))
        digest = hashlib.sha256(canonical.encode("utf-8")).hexdigest().upper()
        if digest != definition.checksum_sha256:
            raise MigrationFailure(f"{definition.migration_id} checksum mismatch")
        return tuple(raw)

    @staticmethod
    def _ledger(connection: sqlite3.Connection) -> None:
        connection.execute(
            "CREATE TABLE IF NOT EXISTS schema_migrations("
            "migration_id TEXT PRIMARY KEY,from_version INTEGER NOT NULL,"
            "to_version INTEGER NOT NULL,statement_count INTEGER NOT NULL,"
            "checksum_sha256 TEXT NOT NULL,applied_at TEXT NOT NULL DEFAULT CURRENT_TIMESTAMP)"
        )

    @staticmethod
    def _execute_resumable_statement(connection: sqlite3.Connection, statement: str) -> None:
        """Resume an unledgered migration only when a pre-existing object is exact."""
        match = re.match(r"^CREATE\s+(TABLE|INDEX)\s+([A-Za-z_][A-Za-z0-9_]*)\b",
                         statement, re.IGNORECASE)
        if match is None:
            connection.execute(statement)
            return
        object_type, name = match.group(1).lower(), match.group(2)
        existing = connection.execute(
            "SELECT sql FROM sqlite_master WHERE type=? AND name=?", (object_type, name)
        ).fetchone()
        if existing is None:
            connection.execute(statement)
            return
        normalize = lambda value: re.sub(r"[\s\"`\[\];]+", "", str(value)).lower()
        if not existing[0] or normalize(existing[0]) != normalize(statement):
            raise MigrationFailure(f"pre-existing {object_type} {name} differs from migration")

    def apply(self) -> int:
        self._database_path.parent.mkdir(parents=True, exist_ok=True)
        connection = sqlite3.connect(self._database_path, timeout=5.0, isolation_level=None)
        try:
            connection.execute("PRAGMA foreign_keys=ON")
            connection.execute("PRAGMA busy_timeout=5000")
            connection.execute("BEGIN EXCLUSIVE")
            self._ledger(connection)
            current = int(connection.execute("PRAGMA user_version").fetchone()[0])
            for definition in MIGRATIONS:
                statements = self._statements(definition)
                applied = connection.execute(
                    "SELECT from_version,to_version,statement_count,checksum_sha256 "
                    "FROM schema_migrations WHERE migration_id=?",
                    (definition.migration_id,),
                ).fetchone()
                if applied is not None:
                    expected = (definition.from_version, definition.to_version,
                                definition.statement_count, definition.checksum_sha256)
                    if tuple(applied) != expected or current < definition.to_version:
                        raise MigrationFailure(f"{definition.migration_id} ledger mismatch")
                    continue
                if current != definition.from_version:
                    raise MigrationFailure(
                        f"{definition.migration_id} expected schema {definition.from_version}, got {current}"
                    )
                handler=MIGRATION_HANDLERS.get(definition.migration_id)
                if handler is not None:
                    handler(connection, statements, MigrationFailure)
                else:
                    for statement in statements:
                        if definition.migration_id in {"MIG-0007", "MIG-0008"}:
                            self._execute_resumable_statement(connection, statement)
                        else:
                            connection.execute(statement)
                connection.execute(f"PRAGMA user_version={definition.to_version}")
                connection.execute(
                    "INSERT INTO schema_migrations("
                    "migration_id,from_version,to_version,statement_count,checksum_sha256) "
                    "VALUES(?,?,?,?,?)",
                    (definition.migration_id, definition.from_version,
                     definition.to_version, definition.statement_count,
                     definition.checksum_sha256),
                )
                current = definition.to_version
            if current != CURRENT_SCHEMA_VERSION:
                raise MigrationFailure(
                    f"schema {current} differs from normative schema {CURRENT_SCHEMA_VERSION}"
                )
            self._validate_owned_schemas(connection)
            connection.commit()
            return current
        except Exception:
            connection.rollback()
            raise
        finally:
            connection.close()

    def _validate_owned_schemas(self,connection):
        for definition in MIGRATIONS:
            validator=SCHEMA_VALIDATORS.get(definition.migration_id)
            if validator is not None and not validator(connection,self._statements(definition)):
                raise MigrationFailure(definition.migration_id+" owner schema differs from its canonical definition")

    def readiness(self) -> bool:
        if not self._database_path.exists():
            return False
        try:
            for definition in MIGRATIONS:
                self._statements(definition)
            connection = sqlite3.connect(
                f"file:{self._database_path}?mode=ro", uri=True, timeout=2.0,
            )
            current = int(connection.execute("PRAGMA user_version").fetchone()[0])
            rows = connection.execute(
                "SELECT migration_id,from_version,to_version,statement_count,checksum_sha256 "
                "FROM schema_migrations ORDER BY to_version"
            ).fetchall()
            self._validate_owned_schemas(connection)
        except (MigrationFailure, OSError, ValueError, TypeError, sqlite3.Error):
            return False
        finally:
            if "connection" in locals():
                connection.close()
        expected = [(item.migration_id, item.from_version, item.to_version,
                     item.statement_count, item.checksum_sha256) for item in MIGRATIONS]
        return current == CURRENT_SCHEMA_VERSION and rows == expected
