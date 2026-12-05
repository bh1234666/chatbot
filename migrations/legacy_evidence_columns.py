"""Normalize legacy evidence column names without changing any stored evidence."""
from __future__ import annotations

import json
from pathlib import Path
import sqlite3

from .schema_shape import normalize_schema_sql as _normalize, table_schema as _schema


TABLES = ('memories', 'continuation_milestones')


def _canonical_shapes():
    with sqlite3.connect(':memory:') as reference:
        statements = json.loads((Path(__file__).parent / 'MIG-0001.statements.json').read_text(encoding='utf-8'))
        for name in TABLES:
            statement = next(sql for sql in statements if sql.startswith('CREATE TABLE IF NOT EXISTS ' + name + '('))
            reference.execute(statement)
        return {name: ([tuple(row) for row in reference.execute(f'PRAGMA table_info({name})')],
                       reference.execute("SELECT sql FROM sqlite_master WHERE type='table' AND name=?", (name,)).fetchone()[0])
                for name in TABLES}


def migrate(connection: sqlite3.Connection) -> None:
    """Caller owns the exclusive migration transaction and rollback."""
    if not connection.in_transaction:
        raise RuntimeError('evidence column migration requires the original transaction')
    changes = []
    for name, (expected, definition) in _canonical_shapes().items():
        actual = [tuple(row) for row in connection.execute(f'PRAGMA table_info({name})')]
        legacy = [(row[0], 'evidence_json' if row[1] == 'verification_facts_json' else row[1], *row[2:]) for row in expected]
        schema = _schema(connection, name)
        if actual == expected and schema == _normalize(definition):
            continue
        if (actual != legacy or schema != _normalize(
                definition.replace('verification_facts_json', 'evidence_json'))):
            raise RuntimeError(f'{name} evidence schema differs from known canonical and legacy definitions')
        changes.append(name)
    for name in changes:
        connection.execute(f'ALTER TABLE {name} RENAME COLUMN evidence_json TO verification_facts_json')


def validate(connection: sqlite3.Connection) -> None:
    for name, (expected, definition) in _canonical_shapes().items():
        if ([tuple(row) for row in connection.execute(f'PRAGMA table_info({name})')] != expected
                or _schema(connection, name) != _normalize(definition)):
            raise RuntimeError(f'{name} canonical evidence schema is missing')


def reconcile_evidence_schema(connection, statements, failure_type):
    expected = tuple(f'ALTER TABLE {name} RENAME COLUMN evidence_json TO verification_facts_json' for name in TABLES)
    if tuple(statements) != expected:
        raise failure_type('MIG-0016 evidence column statements differ')
    try:
        migrate(connection)
        validate(connection)
    except (RuntimeError, sqlite3.DatabaseError) as exc:
        raise failure_type('MIG-0016: ' + str(exc)) from exc


def canonical_evidence_schema(connection, statements):
    expected = tuple(f'ALTER TABLE {name} RENAME COLUMN evidence_json TO verification_facts_json' for name in TABLES)
    if tuple(statements) != expected:
        return False
    try:
        validate(connection)
        return True
    except (RuntimeError, sqlite3.DatabaseError):
        return False
