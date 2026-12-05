"""Exact calculator shape validation backed by persisted native catalog pins.

This adapter is intentionally not a general JSON Schema engine. It has no
Artifact writer, authority owner or execution method. Canonical values returned
here must be persisted by the original F2 argument/result owner transaction.
"""
from __future__ import annotations

import math
from .generic_catalog_owner import CALCULATOR_RESULT_SCHEMA, _hash, _json


CALCULATOR_INPUT_SCHEMA = {
    "type": "object", "required": ["expression"],
    "properties": {"expression": {"type": "string"}}, "additionalProperties": False,
}


class NativeSchemaError(ValueError):
    pass


class NativeCalculatorSchemaOwner:
    def __init__(self, pins):
        self.pins = pins

    def _schema(self, binding, *, output):
        if binding.capability_id != "python.calculate":
            raise NativeSchemaError("unsupported native schema capability")
        durable = self.pins.resolve_invocation_binding(
            view_fingerprint=binding.view_fingerprint, capability_id=binding.capability_id,
            capability_version=binding.capability_version, input_schema_hash=binding.input_schema_hash)
        if durable is None or durable != binding:
            raise NativeSchemaError("binding is not the exact durable calculator view")
        schema_hash = binding.output_schema_hash if output else binding.input_schema_hash
        schema = self.pins.schema(owner_scope=binding.owner_scope,
            view_fingerprint=binding.view_fingerprint, capability_id=binding.capability_id,
            schema_hash=schema_hash)
        expected = CALCULATOR_RESULT_SCHEMA if output else CALCULATOR_INPUT_SCHEMA
        if schema != expected or _hash(schema) != schema_hash.lower():
            raise NativeSchemaError("unknown or mismatched exact calculator schema")
        return schema

    def validate_arguments(self, binding, arguments):
        """Return canonical JSON text and SHA-256; no defaults exist in this schema."""
        self._schema(binding, output=False)
        if type(arguments) is not dict or set(arguments) != {"expression"}:
            raise NativeSchemaError("calculator arguments require exactly expression")
        if type(arguments["expression"]) is not str:
            raise NativeSchemaError("calculator expression must be a string")
        # Do not trim, evaluate, or rewrite the expression. Original _calculate
        # owns AST authorization and resource/length limits at execution time.
        try:
            return _json(arguments), _hash(arguments)
        except (TypeError, ValueError, UnicodeError) as error:
            raise NativeSchemaError("calculator arguments are not canonical JSON") from error

    def validate_native_result(self, binding, result):
        """Validate raw successful ToolDispatcher.execute output, including usage."""
        self._schema(binding, output=True)
        if type(result) is not dict or set(result) != {"status", "content", "receipts", "usage"}:
            raise NativeSchemaError("calculator success output fields differ")
        if type(result["status"]) is not str or result["status"] != "ok":
            raise NativeSchemaError("native failure is not a successful calculator result")
        content = result["content"]
        if type(content) is not dict or set(content) != {"value"}:
            raise NativeSchemaError("calculator content requires exactly value")
        value = content["value"]
        if type(value) not in {int, float} or (type(value) is float and not math.isfinite(value)):
            raise NativeSchemaError("calculator value must be finite numeric, not boolean")
        if type(result["receipts"]) is not list or result["receipts"]:
            raise NativeSchemaError("calculator read-only result has no effect receipts")
        usage = result["usage"]
        if (type(usage) is not dict or set(usage) != {"producer", "side_effect"}
                or type(usage["producer"]) is not str or usage["producer"] != "runtime"
                or type(usage["side_effect"]) is not str or usage["side_effect"] != "none"):
            raise NativeSchemaError("calculator original usage owner fields differ")
        try:
            return _json(result), _hash(result)
        except (TypeError, ValueError, UnicodeError) as error:
            raise NativeSchemaError("calculator output is not canonical JSON") from error
