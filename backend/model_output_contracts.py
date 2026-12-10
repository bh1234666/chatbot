"""Structural contracts for the existing three-stage QQ output protocols.

These schemas do not establish source truth, tool completion, delivery,
attribution, current review tokens or force-pass eligibility. The existing
parsers/owners must run after structure validation. In particular, a structurally
valid ``rendered`` response is not an accepted review or permission to send.
"""
from __future__ import annotations

from copy import deepcopy
from dataclasses import dataclass
import hashlib
import json
from typing import Any, Mapping


VERSION = "model-output-contracts-v1"


def _string(*, nonempty=False, enum=None, maximum=None):
    value = {"type": "string"}
    if nonempty:
        value.update(minLength=1, pattern=r"\S")
    if enum is not None:
        value["enum"] = list(enum)
    if maximum is not None:
        value["maxLength"] = maximum
    return value


def _object(properties, required=None, *, extra=False):
    return {"type": "object", "properties": properties,
            "required": list(properties) if required is None else list(required), "additionalProperties": extra}


def _array(items, *, minimum=0, maximum=None, unique=False):
    value = {"type": "array", "items": items, "minItems": minimum}
    if maximum is not None:
        value["maxItems"] = maximum
    if unique:
        value["uniqueItems"] = True
    return value


def _nullable_string():
    return {"type": ["string", "null"]}


def _refs(minimum=0, maximum=16):
    return _array(_string(nonempty=True, maximum=240), minimum=minimum, maximum=maximum, unique=True)


def _handoff():
    role = _object({"incoming_addressee": _string(enum=("self", "other", "group", "undetermined")),
                    "self_position": _string(enum=("addressee", "voluntary_participant")),
                    "basis": _string(enum=("protocol", "context", "undetermined"))})
    act = _object({"kind": _string(enum=("answer", "acknowledge", "react", "clarify", "explain_scope", "deliver", "continue_intent")),
                   "target_source_ids": _refs(1), "behavior_refs": _refs(), "evidence_refs": _refs(),
                   "communicative_intent": _string(nonempty=True, maximum=400), "participation_role": role,
                   "response_extent": _string(enum=("single_point", "focused", "expanded"))},
                  ("kind", "target_source_ids", "behavior_refs", "evidence_refs"))
    addressing = _object({"source_handle_id": _string(nonempty=True, maximum=240),
                          "reply_to_incoming": {"type": "boolean"}, "mention_targets": _refs()})
    return _object({"schema": {"const": "qq.r2-handoff.v1"}, "acts": _array(act, minimum=1, maximum=4),
                    "evidence_refs": _refs(), "behavior_refs": _refs(), "addressing": addressing},
                   ("schema", "acts", "evidence_refs", "behavior_refs"))


def _r1(*, allow_upgrade, legacy_metadata):
    communication = {"anyOf": [
        _object({"kind": _string(enum=("QUERY", "STANDALONE_REPLY", "CONTINUE"))}),
        _object({"kind": {"const": "MAILBOX"}, "intent": _string(enum=("APPEND", "STEER", "REPLACE", "CANCEL", "NEW_WORK", "ACK"))}),
        _object({"kind": {"const": "MAILBOX"}, "intent": {"const": "CANCEL"}, "control": _string(enum=("PAUSE", "CANCEL"))}),
    ]}
    exchange = _string(enum=("self", "open_group", "other_exchange", "uncertain"))
    properties = {
        "action": _string(enum=("REPLY", "SILENT", "REPEAT_PLUS_ONE")),
        "reason": _string(), "quote_current_message": {"type": "boolean"},
        "adopt_source_ids": _array(_string(nonempty=True)), "handoff": _handoff(),
        "execution_request": _object({"mode": _string(enum=("TASK", "GOAL"))}),
        "communication": communication,
        "participation_basis": _object({
            "self_quotes": _array(_object({"source_handle_id": _string(nonempty=True), "quote": _string(nonempty=True)})),
            "current_quote": _string(),
            "content_relation": _string(enum=("adds_or_updates_information", "restates_information", "uncertain"))}),
        "participation_check": _object({"exchange_without_self": exchange, "exchange": deepcopy(exchange),
            "contribution": _string(enum=("answer_invitation", "join_open_topic", "necessary_correction", "unsolicited_comment", "repeat_boundary")),
            "anchor": _string(), "reason": _string(nonempty=True)}),
    }
    decision = _object(properties, ("action",), extra=legacy_metadata)
    # A top-level mode has never been legacy metadata: the original route owner
    # rejects it because task authority belongs inside execution_request.
    decision["properties"]["mode"] = {"not": {}}
    if not allow_upgrade:
        return decision
    upgrade = _object({"preparation_route": {"const": "deliberate"},
                       "reasoning_strength": _string(enum=("high", "max"))}, ("preparation_route",))
    return {"anyOf": [decision, upgrade]}


def _readings(*, rejected=False):
    anchor = _object({"record_id": _string(), "span": _string(), "speaker_qq": _nullable_string()})
    source = _object({"focus_record_id": _string(), "requested_proposition": _string(nonempty=True),
        "topic_qq": _nullable_string(), "explicit_current_subject": _nullable_string(),
        "source_spans": _array(anchor, maximum=32)})
    fields = {"span": _string(nonempty=True), "proposition": _string(nonempty=True),
        "claim_scope": _string(enum=("external_fact", "speech_report", "current_expression", "explicit_hypothesis")),
        "subject_qq": _nullable_string(),
        "relation": _string(enum=("answers_request", "necessary_context", "unasked", "conflicts", "uncertain")),
        "source_spans": _array(deepcopy(anchor), maximum=32),
        "evidence_status": _string(enum=("sufficient", "insufficient", "nonfactual")),
        "source_entailment": _string(nonempty=True)}
    required = tuple(key for key in fields if key not in {"source_entailment", "claim_scope"})
    reading = _object(fields, required)
    if not rejected:
        reading["anyOf"] = [
            {"properties": {"evidence_status": {"const": "nonfactual"}}},
            {"required": ["source_entailment"]},
        ]
    return source, _array(reading, minimum=1, maximum=64)


def _attribution(*, rejected=False):
    source, readings = _readings(rejected=rejected)
    fields = {"prepared_text_sha256": _string(), "context_sha256": _string(),
        "source_reading": source, "candidate_readings": readings,
        "speaker_and_target": _string() if rejected else {"const": "consistent"},
        "claim_ownership": _string() if rejected else {"const": "consistent"},
        "identity_and_method": _string() if rejected else {"const": "appropriate"},
        "no_added_content": {"type": "boolean"} if rejected else {"const": True},
        "historical_claims": _array(_object({"span": _string(nonempty=True), "speaker_qq": _string(nonempty=True),
            "source_record_ids": _array(_string(), minimum=1, maximum=8)}), maximum=64),
        "delivery_review": _object({"user_goal": _string(nonempty=True), "user_next_step": _string(nonempty=True),
            "appropriate": {"type": "boolean"}, "reason": _string(nonempty=True)}, extra=True),
    }
    if not rejected:
        fields["rendered_readings"] = deepcopy(readings)
    required = (("prepared_text_sha256", "context_sha256", "source_reading", "candidate_readings")
                if rejected else tuple(key for key in fields if key != "rendered_readings"))
    return _object(fields, required)


def _r3(*, require_attribution):
    rendered = _object({"schema": {"const": "qq.persona-render.v1"}, "status": {"const": "rendered"},
                        "text": _string(nonempty=True), "attribution_review": _attribution()},
                       ("schema", "status", "text", "attribution_review") if require_attribution else ("schema", "status", "text"))
    rejection = _object({"schema": {"const": "qq.persona-render.v1"}, "status": {"const": "needs_preparation"},
                         "reason": _string(nonempty=True), "attribution_review": _attribution(rejected=True)},
                        ("schema", "status", "reason"))
    return {"anyOf": [rendered, rejection]}


def _r2(*, memory_consideration=False):
    resolution = _object({"review_id": _string(nonempty=True, maximum=2000),
        "disposition": _string(enum=("resolved", "not_applicable", "reviewer_protocol_error")),
        "explanation": _string(nonempty=True, maximum=2000), "basis": _string(nonempty=True, maximum=2000)})
    force = _object({"review_token": _string(nonempty=True, maximum=128), "no_unresolved_issues": {"const": True},
                     "objection_resolutions": _array(resolution, minimum=1, maximum=4)})
    response = _object({"action": _string(enum=("revised", "reconsider")), "reason": _string(nonempty=True),
                        "force_pass": force}, ("action", "reason"))
    artifact_ref = {"type": "string", "minLength": 10, "maxLength": 209,
                    "pattern": r"^artifact:[A-Za-z0-9][A-Za-z0-9_.-]{0,199}(?![\s\S])"}
    content = _object({"schema": {"const": "qq.prepared-content.v1"}, "audience": _string(enum=("group", "internal")),
                    "intent": _string(nonempty=True), "points": _array(_string(nonempty=True), minimum=1),
                    "artifact_refs": _array(artifact_ref, maximum=16, unique=True),
                    "review_response": response}, ("schema", "audience", "intent", "points", "artifact_refs"))
    if memory_consideration:
        content['properties'].update({"memory_consideration": _array(_object({
                        "source_ref": _string(nonempty=True, maximum=200),
                        "status": _string(enum=("relevant","cancelled","irrelevant","needs_lookup")),
                        "point_ids": _array({"type":"integer","minimum":0}, maximum=32)
                    }), maximum=4)})
        content['required'].append('memory_consideration')
    request = _object({'preparation_request': _object({
        'tool_ids': _array(_string(nonempty=True, maximum=200), minimum=1, maximum=32, unique=True),
        'reason': _string(nonempty=True, maximum=4000),
        'source_quote': _string(nonempty=True, maximum=4000),
        'source_handle_id': _string(nonempty=True, maximum=200)})})
    return {'anyOf': [content, request]}


def _r3_content():
    binding={key:_string(nonempty=True) for key in ('prepared_text_sha256','content_plan_sha256','context_sha256')}
    check=_object({'point_id':{'type':'integer'},'claim_scope':_string(enum=(
        'external_fact','speech_report','current_expression','explicit_hypothesis')),
        'evidence_status':_string(enum=('sufficient','nonfactual','insufficient')),
        'source_record_ids':_array(_string(nonempty=True)), 'reason':_string(nonempty=True)})
    review=_object({**binding,'covered_point_ids':_array({'type':'integer'},unique=True),
        'source_checks':_array(check),'no_added_content':{'const':True},
        'ownership_consistent':{'const':True}})
    return {'anyOf':[
        _object({'schema':{'const':'qq.content-realization.v1'},'status':{'const':'rendered'},
                 'text':_string(nonempty=True),
                 'segments':_array(_string(nonempty=True),minimum=1,maximum=8),
                 'semantic_review':review}, ('schema','status','segments','semantic_review')),
        # Historical frozen/compatibility envelopes may still include text.
        _object({'schema':{'const':'qq.content-realization.v1'},'status':{'const':'rendered'},
                 'text':_string(nonempty=True),
                 'segments':_array(_string(nonempty=True),minimum=1,maximum=8),
                 'semantic_review':review}, ('schema','status','text','semantic_review')),
        _object({'schema':{'const':'qq.content-realization.v1'},'status':{'const':'needs_preparation'},
                 'reason':_string(nonempty=True),'content_plan_sha256':_string(nonempty=True),
                 'context_sha256':_string(nonempty=True)})]}


@dataclass(frozen=True)
class OutputContract:
    stage: str
    name: str
    schema_fingerprint: str
    _schema_json: str
    allow_tools: bool
    version: str = VERSION

    @property
    def schema(self):
        return json.loads(self._schema_json)


def output_contract(stage: str, *, require_attribution=True, allow_preparation_upgrade=True,
                    legacy_r1_metadata=True, content_plan=False, memory_consideration=False) -> OutputContract:
    stage = {"R1": "preparation_advisory", "R2": "content_preparation", "R3": "persona_render"}.get(stage, stage)
    if stage == "preparation_advisory":
        schema = _r1(allow_upgrade=allow_preparation_upgrade, legacy_metadata=legacy_r1_metadata)
    elif stage == "content_preparation":
        schema = _r2(memory_consideration=memory_consideration)
    elif stage == "persona_render":
        if content_plan:
            schema = _r3_content()
        else:
            schema = _r3(require_attribution=require_attribution)
    else:
        raise ValueError("No structured-output contract for stage " + str(stage))
    raw = json.dumps(schema, ensure_ascii=False, sort_keys=True, separators=(",", ":"), allow_nan=False)
    digest = hashlib.sha256(raw.encode()).hexdigest()
    return OutputContract(stage, "qq_" + stage + "_v1", digest, raw, stage != "persona_render")


def _issues(value, schema, path="$", *, depth=0):
    """Validate only the schema keywords emitted above; no external dependency."""
    import re
    if depth > 64:
        return [{"kind": "invalid_structure", "path": path, "reason": "Output nesting is invalid"}]
    def error(kind, reason, at=path):
        return [{"kind": kind, "path": at, "reason": reason}]
    if "not" in schema and not _issues(value, schema["not"], path, depth=depth + 1):
        return error("unexpected_field", "This field is not part of this protocol")
    if "const" in schema and (type(value) is not type(schema["const"]) or value != schema["const"]):
        return error("invalid_enum", "Expected the declared protocol constant")
    if "enum" in schema and value not in schema["enum"]:
        return error("invalid_enum", "Value is outside the protocol enumeration")
    types = schema.get("type")
    checks = {"object": lambda v: type(v) is dict, "array": lambda v: type(v) is list,
              "string": lambda v: type(v) is str, "boolean": lambda v: type(v) is bool,
              "null": lambda v: v is None, "integer": lambda v: type(v) is int,
              "number": lambda v: type(v) in (int, float)}
    if types is not None and not any(checks[t](value) for t in ([types] if isinstance(types, str) else types)):
        return error("invalid_type", "Value has the wrong JSON type")
    issues = []
    if isinstance(value, dict):
        props = schema.get("properties", {})
        for name in schema.get("required", []):
            if name not in value:
                issues += error("missing_field", "Required protocol field is missing", path + "." + name)
        if schema.get("additionalProperties") is False:
            for name in sorted(set(value) - set(props)):
                issues += error("unexpected_field", "Unexpected protocol field", path + "." + name)
        for name in sorted(set(value) & set(props)):
            issues += _issues(value[name], props[name], path + "." + name, depth=depth + 1)
    elif isinstance(value, list):
        if len(value) < schema.get("minItems", 0) or len(value) > schema.get("maxItems", float("inf")):
            issues += error("invalid_cardinality", "Array length is outside the existing protocol range")
        if schema.get("uniqueItems") and len({json.dumps(v, sort_keys=True) for v in value}) != len(value):
            issues += error("duplicate_value", "Reference list contains a duplicate")
        if "items" in schema:
            for index, item in enumerate(value):
                issues += _issues(item, schema["items"], f"{path}[{index}]", depth=depth + 1)
    elif isinstance(value, str):
        if len(value) < schema.get("minLength", 0) or len(value) > schema.get("maxLength", float("inf")):
            issues += error("invalid_length", "String length is outside the existing protocol range")
        if "pattern" in schema and re.search(schema["pattern"], value) is None:
            issues += error("invalid_string", "Expected a nonblank string")
    if "anyOf" in schema:
        alternatives = [_issues(value, item, path, depth=depth + 1) for item in schema["anyOf"]]
        if all(alternatives):
            # Prefer the branch whose discriminator actually matches. This keeps
            # e.g. a missing rendered audit from being reported as an invalid
            # needs_preparation status just because that branch is shorter.
            matched = [i for i, item in enumerate(schema["anyOf"])
                       if isinstance(value, dict) and any(
                           isinstance(spec, dict) and "const" in spec and value.get(key) == spec["const"]
                           for key, spec in item.get("properties", {}).items() if key != "schema")]
            if not matched and isinstance(value, dict) and isinstance(value.get('schema'), str):
                matched = [i for i, item in enumerate(schema["anyOf"])
                           if item.get("properties", {}).get("schema", {}).get("const") == value['schema']]
            candidates = [alternatives[i] for i in matched] if matched else alternatives
            issues += min(candidates, key=len)
    return issues


@dataclass(frozen=True)
class OutputInspection:
    kind: str
    value: dict | None
    diagnostic: dict | None = None
    parser_repair: str | None = None

    @property
    def structurally_valid(self):
        return self.kind in {"final", "tool_calls", "preparation_upgrade", "repair_request", "preparation_request"}


def inspect_output(response: Mapping[str, Any], contract: OutputContract, *, allow_legacy_r1_repair=True) -> OutputInspection:
    """Classify protocol failures without deciding whether the content is true."""
    def invalid(kind, reason, **details):
        code = "RENDER_PROTOCOL_INVALID" if contract.stage == "persona_render" else "MODEL_OUTPUT_PROTOCOL_INVALID"
        return OutputInspection("protocol_error", None, {"code": code, "category": "protocol", "kind": kind,
            "reason": reason, "repair_owner": contract.stage, "continue_same_task": True, **details})
    if not isinstance(response, Mapping):
        return invalid("invalid_response", "Model response must be an object")
    if contract.stage == 'content_preparation':
        from .qq_preparation_request import parse
        try:
            parse(response)
        except ValueError as exc:
            return invalid('invalid_preparation_request', str(exc))
    if response.get("tool_calls"):
        if contract.allow_tools:
            return OutputInspection("tool_calls", None)
        return invalid("tool_request", "Round3 has no tool authority")
    if response.get("finish_reason") not in (None, "stop"):
        return invalid("incomplete_output", "Model output is not a complete final object")
    content = response.get("content")
    if not isinstance(content, str):
        return invalid("invalid_content_type", "Expected JSON text in content")
    repair = None
    try:
        # The original R1 parser has a narrow, complete-envelope quote repair.
        # Keep it; do not recover an action from a partial or ambiguous object.
        if contract.stage == "preparation_advisory" and allow_legacy_r1_repair:
            from .patrol_decision import parse_patrol_decision
            value, repair = parse_patrol_decision(content, finish_reason=response.get("finish_reason"))
        else:
            value = json.loads(content)
    except (ValueError, TypeError, RecursionError) as exc:
        detail = {key: getattr(exc, key) for key in ("lineno", "colno", "pos") if hasattr(exc, key)}
        return invalid("invalid_json", "Expected one complete JSON object", json_error=detail)
    if not isinstance(value, dict):
        return invalid("invalid_type", "Expected a JSON object at the top level")
    issues = _issues(value, contract.schema)
    if issues:
        return invalid(issues[0]["kind"], issues[0]["reason"], issues=issues)
    if contract.stage == 'content_preparation' and 'preparation_request' in value:
        kind = 'preparation_request'
    elif value.get("status") == "needs_preparation":
        kind = "repair_request"
    else:
        kind = "preparation_upgrade" if value.get("preparation_route") == "deliberate" else "final"
    return OutputInspection(kind, deepcopy(value), parser_repair=repair)


def classify_business_diagnostic(diagnostic: Mapping[str, Any] | None, *, stage: str) -> dict | None:
    """Annotate an existing owner's result; never replace that result or accept it."""
    if diagnostic is None:
        return None
    code = diagnostic.get("code")
    protocol = {"RENDER_PROTOCOL_INVALID", "RENDER_ATTRIBUTION_REVIEW_INVALID", "RENDER_TOOL_REQUEST_REJECTED",
                "RENDER_NOT_FINISHED", "RENDER_LITERAL_CHANGED", "MODEL_OUTPUT_PROTOCOL_INVALID"}
    stale = {"INPUT_WINDOW_STALE", "RENDER_BINDING_STALE", "QQ_EFFECTIVE_INPUT_STALE"}
    category = "protocol" if code in protocol else "stale_binding" if code in stale else "content"
    owner = "persona_render" if code in protocol and str(code).startswith("RENDER_") else stage
    return {**deepcopy(dict(diagnostic)), "category": category, "repair_owner": owner, "continue_same_task": True}
