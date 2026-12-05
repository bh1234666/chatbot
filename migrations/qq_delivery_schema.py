"""MIG-0015 reconciles the two historical QQ DDL owners without replaying sends."""
import re

from .schema_shape import normalize_schema_sql as _normalize, table_schema as _schema


def canonical_qq_schema(connection,statements):
    return all(_schema(connection,name)==_normalize(statement) for name,statement in (
        ('qq_deliveries',statements[2]),('qq_delivery_parts',statements[4])))


def reconcile_qq_schema(connection,statements,failure_type):
    """Runs inside the migration runner's existing exclusive transaction.

    Archive rows retain their original fields and status. They are historical
    evidence, never inputs to the active delivery worker or a new outbox.
    """
    names=('qq_deliveries','qq_delivery_parts')
    archives=('qq_legacy_deliveries','qq_legacy_delivery_parts')
    normative=(statements[2],statements[4])
    legacy=[]
    for name,archive,old,new in zip(names,archives,statements[:2],normative):
        actual=_schema(connection,name)
        if actual==_normalize(new):continue
        if actual!=_normalize(old.replace(archive,name,1)):
            raise failure_type('MIG-0015 QQ table has an unsupported schema: '+name)
        legacy.append((name,archive,old))
    if not legacy:
        # Existing canonical tables, queued rows and their identities remain untouched.
        for statement in statements:connection.execute(statement)
        return
    legacy_names={item[0] for item in legacy}
    tables=[row[0] for row in connection.execute("SELECT name FROM sqlite_master WHERE type='table'")]
    for table in tables:
        if not re.fullmatch(r'[A-Za-z_][A-Za-z0-9_]*',table):
            raise failure_type('MIG-0015 cannot inspect an unexpected table identifier')
        references={row[2] for row in connection.execute('PRAGMA foreign_key_list('+table+')')}
        if references & legacy_names and connection.execute('SELECT 1 FROM '+table+' LIMIT 1').fetchone():
            raise failure_type('MIG-0015 refuses mixed canonical references to legacy QQ rows: '+table)
    for name,archive,definition in legacy:
        existing=_schema(connection,archive)
        if existing is not None and (existing!=_normalize(definition) or
                connection.execute('SELECT 1 FROM '+archive+' LIMIT 1').fetchone()):
            raise failure_type('MIG-0015 legacy archive already contains conflicting history: '+archive)
        connection.execute(definition)
        # Exact shape above pins both column order and constraints.
        connection.execute('INSERT INTO '+archive+' SELECT * FROM '+name)
    # Copy/drop instead of ALTER RENAME: SQLite rewrites child FK targets on rename.
    # Children must continue to reference the canonical owner, never the archive.
    for name,_,_ in reversed(legacy):connection.execute('DROP TABLE '+name)
    for statement in statements:connection.execute(statement)
    if not canonical_qq_schema(connection,statements):
        raise failure_type('MIG-0015 canonical QQ schema did not settle')
