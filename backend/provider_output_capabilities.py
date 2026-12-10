"""Explicit endpoint/model output capability evidence and optional probe entry.

No network, credentials, configuration writes, or probes occur on import or
selection. A probe is synthetic and has no tools or QQ delivery. An unsupported
strict mode falls back to the existing json_object + local/owner validation path.
"""
from __future__ import annotations

from copy import deepcopy
from dataclasses import dataclass
from datetime import datetime, timezone
import hashlib
import json
from typing import Callable, Mapping

from .model_output_contracts import OutputContract, _issues, output_contract


CAPABILITY_VERSION = "provider-output-capability-v1"


@dataclass(frozen=True)
class ProviderIdentity:
    endpoint_id: str
    model: str
    api_mode: str = "chat_completions"
    configuration_fingerprint: str = ""

    def as_dict(self):
        return {"endpoint_id": self.endpoint_id, "model": self.model, "api_mode": self.api_mode,
                "configuration_fingerprint": self.configuration_fingerprint}


def response_format_for(contract: OutputContract, identity: ProviderIdentity, *,
                        capability: Mapping | None = None, strict_requested=False) -> dict:
    """Use strict schema only with explicit exact configuration/schema evidence.

    Evidence is loaded by the configuration owner, never copied from a model
    response. A probe for one contract does not establish support for a different
    schema, endpoint, model, API mode, or provider configuration.
    """
    fallback = {"response_format": {"type": "json_object"}, "mode": "json_object",
                "reason": "strict_not_requested", "contract_fingerprint": contract.schema_fingerprint}
    if strict_requested is not True:
        return fallback
    reason = "strict_capability_unverified"
    if isinstance(capability, Mapping):
        observation = capability.get("probe_observation")
        observation = observation if isinstance(observation, Mapping) else {}
        if capability.get("identity") != identity.as_dict():
            reason = "strict_capability_identity_changed"
        elif capability.get("state") == "unsupported":
            reason = "strict_capability_unsupported"
        elif (capability.get("version") == CAPABILITY_VERSION
              and capability.get("state") == "supported"
              and capability.get("verified_schema_fingerprint") == contract.schema_fingerprint
              and isinstance(capability.get("evidence_ref"), str) and capability["evidence_ref"]
              and observation.get("response_conforms") is True
              and observation.get("request_accepted") is True):
            return {"response_format": {"type": "json_schema", "json_schema": {
                "name": contract.name, "strict": True, "schema": contract.schema}},
                "mode": "json_schema", "reason": "exact_schema_probe_verified",
                "contract_fingerprint": contract.schema_fingerprint}
    return {**fallback, "reason": reason}


def strict_format_rejected(status_code, error_body) -> bool:
    """Only a provider's explicit format/schema rejection permits that fallback.

    Rate limiting, authentication, cancellation and dependency failures stay on
    their original retry/repair paths and do not poison capability evidence.
    """
    if status_code not in {400, 404, 415, 422} or not isinstance(error_body, Mapping):
        return False
    error = error_body.get("error")
    if not isinstance(error, Mapping):
        return False
    param = str(error.get("param") or "").lower()
    code = str(error.get("code") or "").lower()
    message = str(error.get("message") or "").lower()
    names_format = (param.startswith("response_format") or "json_schema" in message
                    or "response_format" in message or "strict schema" in message)
    rejects_format = (code in {"unsupported_response_format", "invalid_json_schema", "unsupported_value", "invalid_parameter"}
                      or any(word in message for word in ("unsupported", "not support", "invalid", "not allowed")))
    return names_format and rejects_format


def configured_output_format(config, stage, request_options, *, rejected=(), content_plan=False, memory_consideration=False):
    """Use the configuration owner's opt-in evidence only on existing JSON calls."""
    if (stage not in {'preparation_advisory', 'content_preparation', 'persona_render'}
            or request_options.get('response_format') != {'type': 'json_object'}):
        return None, None
    contract = output_contract(stage, content_plan=content_plan, memory_consideration=memory_consideration)
    setting = config.get('structured_output') or {}
    identity = ProviderIdentity(str(config.get('endpoint_id') or config.get('base_url') or ''),
        str(config.get('model') or ''), configuration_fingerprint=hashlib.sha256(
            json.dumps({key: value for key, value in config.items() if key != 'structured_output'},
                       ensure_ascii=False, sort_keys=True, separators=(',', ':')).encode()).hexdigest())
    capability = next((value for value in setting.get('capabilities', [])
        if isinstance(value, dict) and value.get('identity') == identity.as_dict()
        and value.get('verified_schema_fingerprint') == contract.schema_fingerprint), None)
    key = (identity.endpoint_id, identity.model, identity.configuration_fingerprint, contract.schema_fingerprint)
    if key in rejected:
        capability = {'identity': identity.as_dict(), 'state': 'unsupported'}
    result = response_format_for(contract, identity, capability=capability,
                                 strict_requested=setting.get('strict_enabled') is True)
    return contract, {**result, 'capability_key': key, 'identity': identity.as_dict()}


def probe_request(contract: OutputContract, identity: ProviderIdentity, *, example: dict) -> dict:
    """A previewable synthetic request; caller must supply a conforming fixture."""
    if identity.api_mode != "chat_completions":
        raise ValueError("The probe entry only implements the existing chat_completions API")
    issues = _issues(example, contract.schema)
    if issues:
        raise ValueError("Probe fixture does not conform to the selected contract: " + str(issues[0]))
    return {"model": identity.model, "stream": False, "temperature": 0, "max_tokens": 4096,
        "messages": [
            {"role": "system", "content": "This is an isolated synthetic output-format probe. Return exactly the JSON fixture as an object, without prose or tools. It does not represent a real user or task."},
            {"role": "user", "content": json.dumps(example, ensure_ascii=False, sort_keys=True)}],
        "response_format": {"type": "json_schema", "json_schema": {
            "name": contract.name, "strict": True, "schema": contract.schema}}}


def probe_output_capability(contract: OutputContract, identity: ProviderIdentity, *, example: dict,
                            send: Callable[[dict], Mapping], evidence_ref: str) -> dict:
    """Send exactly one isolated request through an explicitly supplied transport.

    This observes acceptance and output conformance; it does not prove a provider
    will always enforce the schema. Local structural and business validation
    remain required on every response, including when strict mode is selected.
    """
    if not evidence_ref:
        raise ValueError("A caller-owned evidence reference is required")
    request = probe_request(contract, identity, example=example)
    evidence = {"version": CAPABILITY_VERSION, "identity": identity.as_dict(),
        "state": "unknown", "verified_schema_fingerprint": contract.schema_fingerprint,
        "evidence_ref": evidence_ref, "observed_at": datetime.now(timezone.utc).isoformat(),
        "request_fingerprint": hashlib.sha256(json.dumps(request, sort_keys=True, separators=(",", ":")).encode()).hexdigest(),
        "probe_observation": {"request_accepted": False, "response_conforms": False,
                              "synthetic": True, "tool_count": 0, "request_count": 1}}
    try:
        response = send(deepcopy(request))
    except Exception as exc:
        # Exception strings can contain URL credentials or API error bodies.
        evidence["probe_observation"]["error_type"] = type(exc).__name__
        evidence["reason"] = "probe_transport_unavailable"
        return evidence
    status = response.get("status_code") if isinstance(response, Mapping) else None
    body = response.get("body") if isinstance(response, Mapping) else None
    evidence["probe_observation"]["status_code"] = status
    if status != 200:
        evidence["state"] = "unsupported" if strict_format_rejected(status, body) else "unknown"
        evidence["reason"] = "explicit_format_rejection" if evidence["state"] == "unsupported" else "probe_request_failed"
        return evidence
    observation = evidence["probe_observation"]
    observation["request_accepted"] = True
    choices = body.get("choices") if isinstance(body, Mapping) else None
    first = choices[0] if isinstance(choices, list) and choices and isinstance(choices[0], dict) else {}
    message = first.get("message") if isinstance(first.get("message"), dict) else {}
    if (first.get("finish_reason") != "stop" or message.get("tool_calls") or message.get("refusal")
            or not isinstance(message.get("content"), str)):
        evidence["reason"] = "probe_response_incomplete_or_refused"
        return evidence
    try:
        value = json.loads(message["content"])
    except (TypeError, ValueError, RecursionError):
        evidence["reason"] = "probe_response_not_json"
        return evidence
    issues = _issues(value, contract.schema)
    observation["response_conforms"] = not issues
    evidence["state"] = "supported" if not issues else "unsupported"
    evidence["reason"] = "accepted_conforming_response" if not issues else "accepted_but_nonconforming_response"
    if issues:
        observation["shape_error_kinds"] = sorted({issue["kind"] for issue in issues})
    evidence["validation_limit"] = "One synthetic observation; enforce local shape and original business checks on every response."
    return evidence


def _main():
    """Read-only synthetic model probe; default invocation previews the request."""
    import argparse
    import os
    from pathlib import Path
    import urllib.error
    import urllib.request
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--stage", choices=("R1", "R2", "R3"), required=True)
    parser.add_argument("--endpoint-id", required=True)
    parser.add_argument("--model", required=True)
    parser.add_argument("--configuration-fingerprint", required=True)
    parser.add_argument("--fixture", type=Path, required=True, help="Synthetic conforming JSON only")
    parser.add_argument("--base-url", help="Explicit provider chat API base URL")
    parser.add_argument("--api-key-env", default="AFV2_MODEL_API_KEY")
    parser.add_argument("--evidence-output", type=Path)
    parser.add_argument("--run-probe", action="store_true", help="Actually send one synthetic model request")
    args = parser.parse_args()
    contract = output_contract(args.stage)
    identity = ProviderIdentity(args.endpoint_id, args.model, configuration_fingerprint=args.configuration_fingerprint)
    example = json.loads(args.fixture.read_text(encoding="utf-8"))
    request = probe_request(contract, identity, example=example)
    if not args.run_probe:
        print(json.dumps({"preview_only": True, "request": request}, ensure_ascii=False, indent=2))
        return
    if not args.base_url or args.evidence_output is None:
        parser.error("--run-probe requires --base-url and --evidence-output")
    api_key = os.environ.get(args.api_key_env)
    if not api_key:
        parser.error("The selected API key environment variable is empty")
    def send(payload):
        req = urllib.request.Request(args.base_url.rstrip("/") + "/chat/completions",
            data=json.dumps(payload, ensure_ascii=False).encode(), method="POST",
            headers={"Content-Type": "application/json", "Authorization": "Bearer " + api_key})
        try:
            with urllib.request.urlopen(req, timeout=45) as result:
                raw, status = result.read(1048577), result.status
        except urllib.error.HTTPError as exc:
            raw, status = exc.read(1048577), exc.code
        if len(raw) > 1048576:
            raise ValueError("Synthetic probe response exceeded its read limit")
        return {"status_code": status, "body": json.loads(raw)}
    result = probe_output_capability(contract, identity, example=example, send=send,
                                     evidence_ref=str(args.evidence_output.resolve()))
    args.evidence_output.parent.mkdir(parents=True, exist_ok=True)
    args.evidence_output.write_text(json.dumps(result, ensure_ascii=False, indent=2), encoding="utf-8")
    print(json.dumps({"state": result["state"], "reason": result["reason"],
                      "evidence_output": str(args.evidence_output.resolve())}, ensure_ascii=False))


if __name__ == "__main__":
    _main()
