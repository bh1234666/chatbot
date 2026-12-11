from contextlib import contextmanager
import hashlib
import json
import sqlite3
from types import SimpleNamespace

import pytest

from backend.domain import DomainFault
from native009.context_prefix_plan import PlanStore
from src.application.context_assembler import (
    anchor_tool_availability, current_prefix_plan, prepare_provider_context,
)
from src.application.context_sources import sourced_message
from src.application.context_wire_projection import validate_tool_pairing


def test_plan_reuses_one_exact_call_when_another_result_changes(tmp_path):
    class Store:
        @contextmanager
        def connect(self):
            with sqlite3.connect(':memory:') as db:
                db.execute('create table operations(handle_id, owner_scope)')
                db.execute('insert into operations values (?, ?)', ('task', 'alice'))
                db.commit()
                yield db

    owner = SimpleNamespace(owner_scope='alice')
    other = SimpleNamespace(owner_scope='bob')
    plans = PlanStore(Store(), tmp_path, data_dir=tmp_path)
    tools = [{'type': 'function', 'function': {'name': 'tool.result.read'}}]

    def transcript(second='evidence B', *, locator=True):
        result = [{'role': 'user', 'content': 'Question'},
                  {'role': 'assistant', 'content': None, 'reasoning_content': 'opaque',
                   'tool_calls': [{'id': name, 'type': 'function',
                                   'function': {'name': 'memory.retrieve', 'arguments': '{}'}}
                                  for name in ('a', 'b')]}]
        for name, text in (('a', 'historical evidence A ' * 240), ('b', second)):
            ref = {'tool_id': 'tool.result.read', 'arguments': {'source_ref': f'context-compaction:{name}',
                   'expected_sha256': hashlib.sha256(text.encode()).hexdigest()}}
            result.append(sourced_message({'role': 'tool', 'tool_call_id': name,
                'content': json.dumps({'status': 'ok', 'receipts': [{'outcome': 'success'}], 'content': text})},
                kind='tool_result' if locator else 'source_revocation', source_ref=f'operation:task:tool:{name}',
                required=True, reread=ref if locator else None))
        return result

    def prepare(logical, cap, toolset=tools, expected_save=False):
        plan = plans.load(owner, 'task')
        token = current_prefix_plan.set(plan)
        try:
            wire, manifest = prepare_provider_context(logical, toolset, cap, 20000)
        finally:
            current_prefix_plan.reset(token)
        validate_tool_pairing(wire)
        assert wire[1]['reasoning_content'] == 'opaque'
        assert wire[1]['tool_calls'] == logical[1]['tool_calls']
        assert [m['tool_call_id'] for m in wire[2:]] == ['a', 'b']
        if expected_save:
            pending, = plan.pop('__pending__').values()
            assert pending['kind'] == 'call_reference'
            assert pending['unit']['call']['id'] == pending['unit']['result']['tool_call_id'] == 'a'
            assert 'reasoning_content' not in pending['unit']
            plans.save(owner, 'task', {next(iter(plan)): pending})
        else:
            assert not plan.get('__pending__')
        return wire, manifest

    original = transcript()
    first, manifest = prepare(original, 1800, expected_save=True)
    assert manifest['tool_call_plan_blocks'] == 2
    assert json.loads(first[2]['content'])['content_referenced'] is True

    current = transcript('updated evidence B')
    second, _ = prepare(current, 16000)
    assert second[:3] == first[:3]
    assert second[3] != first[3]
    with plans._db(readonly=True) as db:
        key, saved = db.execute('select block_sha256, locator_json from context_prefix_calls').fetchone()
        assert 'historical evidence A' not in saved
    with pytest.raises(DomainFault):
        plans.load(other, 'task')
    with pytest.raises(DomainFault):
        plans.read(owner, 'task', {'source_ref': 'context-prefix-plan:' + key, 'expected_sha256': key})
    with_reader_removed, _ = prepare(current, 16000, [])
    assert with_reader_removed[2]['content'] == current[2]['content']
    withdrawn = transcript('updated evidence B', locator=False)
    withdrawn[2]['content'] = '{"status":"source_revoked","valid_for_action":false}'
    revoked_wire, _ = prepare(withdrawn, 16000)
    assert revoked_wire[2]['content'] == withdrawn[2]['content']


def test_content_preparation_moves_only_current_availability_across_paired_tools():
    prefix = [{'role': 'user', 'content': 'current'}]
    availability = sourced_message({'role': 'system', 'content': 'current capability view'},
        kind='tool_availability', source_ref='operation:task:tool-availability',
        trust='platform_authority')
    batch = [{'role': 'assistant', 'reasoning_content': 'opaque',
              'tool_calls': [{'id': 'a', 'function': {'name': 'memory.retrieve', 'arguments': '{}'}}]},
             sourced_message({'role': 'tool', 'tool_call_id': 'a', 'content': '{}'},
                 kind='tool_result', source_ref='operation:task:tool:a', trust='untrusted_data')]
    original = prefix + batch + [availability]
    wire = anchor_tool_availability(original, 'task')
    assert wire[:2] == prefix + [availability]
    assert wire[2:] == batch
    validate_tool_pairing(wire)
    assert anchor_tool_availability(original, 'other') == original
    barrier = prefix + batch + [{'role': 'system', 'content': 'fresh repair'}] + [availability]
    assert anchor_tool_availability(barrier, 'task') == barrier
