"""Public read projections and their closed DTOs; no runtime state ownership."""
from __future__ import annotations
import json
from typing import Any, Mapping


def _object(properties):
    return {"type": "object", "additionalProperties": False,
            "properties": properties, "required": list(properties)}


_TEXT = {"type": "string"}
_INT = {"type": "integer", "minimum": 0}
_NULL_TEXT = {"type": ["string", "null"]}
_STRINGS = {"type": "array", "items": _TEXT}
_EVENT_KEYS = ("cursor", "fact_id", "task_id", "activation_epoch", "state", "kind",
               "public", "source_event_ref", "occurred_at")
_EVENT_SCHEMA = _object({key: (_INT if key == "cursor" else
    {"type": ["integer", "null"], "minimum": 0} if key == "activation_epoch" else
    _NULL_TEXT if key == "state" else
    {"type": "object"} if key == "public" else _TEXT) for key in _EVENT_KEYS})
_NODE_KEYS = ("node_id", "state", "version", "activation_epoch", "result_ref")
_NODE_SCHEMA = _object({**{key: (_INT if key in {"version", "activation_epoch"} else
    _NULL_TEXT if key == "result_ref" else _TEXT) for key in _NODE_KEYS},
    "purpose": _TEXT, "dependencies": _STRINGS})
_GRAPH_SCHEMA = _object({"graph_id": _TEXT, "version": _INT, "state": _TEXT,
    "graph_hash": _TEXT, "nodes": {"type": "array", "maxItems": 256, "items": _NODE_SCHEMA},
    "edges": {"type": "array", "items": _object({"source_node_id": _TEXT,
        "target_node_id": _TEXT, "edge_kind": _TEXT, "join_group": _NULL_TEXT})}})
_PROOF_LISTS = ("criterion_evaluation_refs", "settled_node_refs", "effect_receipt_refs",
                "resource_closure_refs")
_PROOF_SCHEMA = _object({"proof_id": _TEXT, "scope": _TEXT, "goal_id": _NULL_TEXT,
    "goal_revision": _INT, "task_id": _NULL_TEXT, "graph_version": _INT,
    **{key: _STRINGS for key in _PROOF_LISTS}, "output_validation_ref": _TEXT,
    "delivery_ref": _NULL_TEXT, "authority_snapshot_ref": _TEXT,
    "budget_snapshot_ref": _TEXT, "proof_hash": _TEXT, "created_at": _TEXT})


def declare_runtime_readback(row: dict[str, Any]) -> None:
    identity = row["contract_id"]
    additions = {}
    if identity in {"API-262", "API-291"}:
        existing = {item["name"] for item in row["request"]["query"]}
        for name, schema in (("after_cursor", _INT),
                             ("limit", {"type": "integer", "minimum": 1, "maximum": 256})):
            if name not in existing:
                row["request"]["query"].append({"name": name, "required": False,
                                               "schema": schema})
        additions = {"events": {"type": "array", "maxItems": 256, "items": _EVENT_SCHEMA},
                     "next_cursor": _INT}
    elif identity == "API-267":
        additions = {"graph": {"oneOf": [_GRAPH_SCHEMA, {"type": "null"}]}}
    elif identity == "API-268":
        additions = {"proof_ref": _NULL_TEXT,
                     "proof": {"oneOf": [_PROOF_SCHEMA, {"type": "null"}]}}
    if identity == "API-282":
        additions = {"operation_id": _NULL_TEXT, "operation_ref": _NULL_TEXT}
    if identity == "API-261":
        result = _object({"operation_id": _TEXT, "status": _TEXT,
                          "response_text": _TEXT, "response_ref": _NULL_TEXT,
                          "artifacts": {"type": "array", "items": {"type": "object"}}})
        # Additive optional fields keep older persisted/readback representations
        # valid; current native reads always project the original execution view.
        result["properties"].update({
            "mode": {"type": "string", "enum": ["DIRECT", "TASK", "GOAL", "AUTO"]},
            "completion_level": {"type": ["string", "null"],
                "enum": ["TURN_COMPLETE", "TASK_COMPLETE", "GOAL_COMPLETE", "TASK_PARTIAL", None]}})
        additions = {"result": {"oneOf": [result, {"type": "null"}]}}
    if additions:
        data = row["response"]["schema"]["properties"]["data"]
        data["properties"].update(additions)
        data["required"] = list(dict.fromkeys([*data["required"], *additions]))


def public_events(events, after_cursor: int) -> Mapping[str, Any]:
    values = [{key: event[key] for key in _EVENT_KEYS} for event in events]
    return {"events": values,
            "next_cursor": values[-1]["cursor"] if values else after_cursor}


def public_graph(graph: Mapping[str, Any] | None) -> Mapping[str, Any] | None:
    if graph is None:
        return None
    nodes = []
    for node in graph["nodes"]:
        spec = json.loads(node["node_spec_json"])
        nodes.append({**{key: node[key] for key in _NODE_KEYS},
                      "purpose": spec["purpose"], "dependencies": spec["dependencies"]})
    return {**{key: graph[key] for key in ("graph_id", "version", "state", "graph_hash")},
            "nodes": nodes, "edges": [
                {key: edge[key] for key in ("source_node_id", "target_node_id", "edge_kind", "join_group")}
                for edge in graph["edges"]]}


def public_proof(proof: Mapping[str, Any] | None) -> Mapping[str, Any] | None:
    return None if proof is None else {key: proof[key] for key in _PROOF_SCHEMA["properties"]}
