"""Bind control-call settlement without modifying hash-pinned vendor sources."""
from functools import wraps


def install():
    from src.adapters.sqlite.v5_runtime.native_workgraph import NativeWorkGraphPort
    from src.adapters.sqlite.v5_runtime.native_control_evidence import settled_control_call
    if getattr(NativeWorkGraphPort.settled_fact, '_native009_control_settlement', False):
        return
    original = NativeWorkGraphPort.settled_fact

    @wraps(original)
    def settled(connection, handle_id, owner_scope, fact):
        if fact.get('status') == 'ok' and fact.get('tool_id') in {'agent.delegate', 'continuation.resume'}:
            if settled_control_call(connection, handle_id, owner_scope, fact):
                return True
        return original(connection, handle_id, owner_scope, fact)

    settled._native009_control_settlement = True
    NativeWorkGraphPort.settled_fact = staticmethod(settled)
