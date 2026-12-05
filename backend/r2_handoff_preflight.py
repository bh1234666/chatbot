"""Pin corpus bytes before the existing ready/recovery writer is acquired."""
from contextlib import contextmanager
import json


@contextmanager
def preflight_r2_handoff(store, principal, handle_id, *, pending=False, enabled=True):
    registry = getattr(store, 'corpus_registry', None)
    if not enabled or registry is None:
        yield None
        return
    if store._write_lock._is_owned():
        raise RuntimeError('Handoff preflight must precede writer admission')
    with store.connect() as db:
        table = 'interrupt_handle_state' if pending else 'runtime_checkpoints'
        row = db.execute('SELECT checkpoint_json FROM ' + table + ' WHERE owner_scope=? AND handle_id=?',
                         (principal.owner_scope, handle_id)).fetchone()
    try:
        state = json.loads(row[0]) if row else {}
        if pending:
            catalog = (state.get('_r2_handoff_catalog') or {}).get('corpus')
        else:
            receipt = (state.get('body') or {}).get('_qq_r2_handoff') or {}
            catalog = receipt.get('corpus_catalog')
    except (ValueError, TypeError, AttributeError):
        catalog = None
    # Persona and all other transaction authority checks still run even when
    # there are no files. A missing/changed catalog is never authorized here.
    if not isinstance(catalog, dict) or not catalog.get('bindings'):
        yield None
        return
    with registry.preflight_handoff_catalog(principal, catalog) as proof:
        yield proof
