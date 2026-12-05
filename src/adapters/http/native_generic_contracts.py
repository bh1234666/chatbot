"""Current native Generic HTTP contracts; full plugin routes remain owner-gated."""
from copy import deepcopy

CONTRACT_REVISION = "5.1.1-native-generic"
NATIVE_ROUTES = (
    ("API-419", "POST", "/api/generic/invocations"),
    ("API-420", "GET", "/api/generic/invocations/{invocation_id}"),
    ("API-421", "GET", "/api/generic/catalog"),
    ("API-422", "GET", "/api/generic/observations"),
    ("API-423", "GET", "/api/generic/readiness"),
)


def native_generic_contracts():
    identifier = {"type": "string", "minLength": 1, "maxLength": 200}
    rows = []
    for api_id, method, path in NATIVE_ROUTES:
        headers = [{"name": "X-Contract-Version", "required": True, "schema": {"const": "1.0"}}]
        request = {"headers": headers, "path": [], "query": [], "body": None,
                   "additional_headers": False, "additional_path_parameters": False,
                   "additional_query_parameters": False}
        if "{invocation_id}" in path:
            request["path"] = [{"name": "invocation_id", "required": True, "schema": identifier}]
        if api_id == "API-422":
            request["query"] = [{"name": "invocation_id", "required": False, "schema": identifier}]
        if method == "POST":
            headers.append({"name": "X-CSRF-Token", "required": True,
                            "schema": {"type": "string", "minLength": 16}})
            request["body"] = {"content_type": "application/json", "schema": {
                "type": "object", "additionalProperties": False,
                "required": ["capability_id", "arguments", "task_id", "call_id"],
                "properties": {"capability_id": {"const": "python.calculate"},
                               "arguments": {"type": "object", "additionalProperties": False,
                                             "required": ["expression"], "properties": {
                                                 "expression": {"type": "string", "maxLength": 200}}},
                               "task_id": identifier, "call_id": identifier}}}
        rows.append({"contract_id": api_id, "method": method, "path": path,
                     "permission": "AUTHENTICATED", "request": deepcopy(request),
                     "response": {"status": 201 if method == "POST" else 200,
                                  "content_type": "application/json", "schema": {
                                      "type": "object", "required": ["contract_version", "request_id", "data"],
                                      "additionalProperties": False, "properties": {
                                          "contract_version": {"const": "1.0"},
                                          "request_id": {"type": "string"}, "data": {"type": "object"}}}},
                     "errors": [{"status": status, "code": code} for status, code in (
                         (401,"AUTH_REQUIRED"),(403,"FORBIDDEN"),(403,"CSRF_INVALID"),
                         (404,"NOT_FOUND"),(409,"VERSION_CONFLICT"),(409,"GENERIC_RUNTIME_REQUIRED"),
                         (409,"GENERIC_RUNTIME_FENCE_STALE"),(422,"VALIDATION_ERROR"),
                         (501,"GENERIC_INVOCATIONS_UNAVAILABLE"),(503,"DEPENDENCY_UNAVAILABLE"))],
                     "transaction": "Original Runtime/Store ownership and existing committed projections",
                     "semantics": "Read original Generic facts; execution requires original admitted Runtime identity"})
    return rows
