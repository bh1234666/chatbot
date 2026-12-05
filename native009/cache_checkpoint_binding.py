"""Mark the native owner's ephemeral tool tail for the verified Basalt route.

Only JSON protocol metadata is added. Messages, schemas and permissions are
neither rewritten nor inferred from user/tool text.
"""
from pathlib import Path
from collections.abc import Mapping
import json

BASE = 'http://127.0.0.1:8003/v1'
MODEL = 'local-model'
RENDERER = 'basalt-openai-exact-v1'
FIELD = 'cache_checkpoint_messages'


def checkpoint_fields(config, messages, request_body, audit_context, evidence):
    from src.application.context_wire_projection import restore_logical_messages, project_message
    if (config.get('base_url', '').rstrip('/') != BASE
            or config.get('model') != MODEL or request_body.get('model') != MODEL):
        return {}
    try:
        proof = json.loads(Path(evidence).read_text())
        if (proof.get('validated') is not True or proof.get('model') != MODEL
                or proof.get('renderer') != RENDERER):
            return {}
        logical = restore_logical_messages(messages)
    except (OSError, ValueError, TypeError, AttributeError):
        return {}
    operation = (audit_context or {}).get('operation_id')
    wire = request_body.get('messages')
    if (not isinstance(operation, str) or not operation or len(logical) < 2
            or not isinstance(wire, list) or len(wire) < 2):
        return {}
    # The first engine protocol only locates text token boundaries. Never send
    # a text-only boundary for a prompt whose vision embeddings expand IDs.
    for message in wire:
        content = message.get('content')
        if isinstance(content, list) and any(
                isinstance(part, Mapping) and (
                    part.get('type') in {'image_url', 'input_image', 'image', 'video', 'input_video'}
                    or any(key in part for key in ('image_url', 'image', 'video')))
                for part in content):
            return {}
    # Both owner-issued observations are ephemeral. Exclude the entire tail
    # from the engine checkpoint; changing the clock must not consume the
    # reusable boundary or disable the existing tool-tail checkpoint hint.
    clock = logical[-1]
    clock_source = clock.get('_context_source')
    trailing_clock = isinstance(clock_source, Mapping) and clock_source.get('kind') == 'runtime_execution_observation'
    if trailing_clock:
        if (clock.get('role') != 'system' or clock_source.get('version') != 1
                or clock_source.get('source_ref') != 'operation:' + operation + ':boundary-clock'
                or clock_source.get('source_type') != 'platform_authority'
                or clock_source.get('trust') != 'platform_authority'
                or clock_source.get('native_role') != 'system'
                or clock_source.get('required') is not True
                or dict(wire[-1]) != dict(project_message(clock, index=len(logical)-1))):
            return {}
    tail_index = len(logical) - (2 if trailing_clock else 1)
    wire_tail_index = len(wire) - (2 if trailing_clock else 1)
    if tail_index < 0 or wire_tail_index < 0:
        return {}
    tagged = [(i, m) for i, m in enumerate(logical)
              if isinstance(m.get('_context_source'), Mapping)
              and m['_context_source'].get('kind') == 'tool_availability']
    if len(tagged) != 1 or tagged[0][0] != tail_index:
        return {}
    _, tail = tagged[0]
    source = tail['_context_source']
    if (tail.get('role') != 'system' or source.get('version') != 1
            or source.get('source_ref') != 'operation:' + operation + ':tool-availability'
            or source.get('source_type') != 'platform_authority'
            or source.get('trust') != 'platform_authority'
            or source.get('native_role') != 'system' or source.get('required') is not True):
        return {}
    # The final provider view can legitimately canonicalize an owner's JSON.
    # Compare the actual projection, never a substring or a JSON text heuristic.
    expected = dict(project_message(tail, index=tail_index))
    if dict(wire[wire_tail_index]) != expected or wire[wire_tail_index].get('role') != 'system':
        return {}
    return {FIELD: wire_tail_index}


def install(root):
    from backend.domain import ModelAdapter
    if getattr(ModelAdapter, '_native_tail_cache_checkpoint', False):
        return {'installed': True, 'field': FIELD}
    evidence = Path(root) / 'audits/exact-tokenizer-validation-20261114.json'

    def fields(self, messages, request_body, audit_context=None):
        return checkpoint_fields(self.config, messages, request_body, audit_context, evidence)

    ModelAdapter._provider_cache_checkpoint_fields = fields
    ModelAdapter._native_tail_cache_checkpoint = True
    return {'installed': True, 'field': FIELD, 'provider': MODEL,
            'scope': 'owner-tagged final tool_availability only'}
