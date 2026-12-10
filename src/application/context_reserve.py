"""Soft and hard input limits for the shared provider context."""
from contextvars import ContextVar
from dataclasses import dataclass
from json import dumps

current_prefill_target = ContextVar('context_prefill_target',default=None)

@dataclass(frozen=True)
class Reserve:
    prefill_percent: int
    final_percent: int

    def admission(self, window, max_output, output_reserve, safety, schema):
        hard=min(window*self.final_percent//100, window-min(max_output,output_reserve)-safety)
        return min(window*self.prefill_percent//100,hard)-schema, hard-schema

def parse_context_reserve(value):
    if value is None:return None
    if (type(value)!=dict or set(value)!={'prefill_percent','final_percent'} or
        any(type(n)!=int for n in value.values()) or
        not 1<=value['prefill_percent']<=value['final_percent']<=100):
        raise ValueError('context_reserve requires ordered integer percentages from 1 to 100')
    return Reserve(**value)

def schema_charge(body):
    fmt=body.get('response_format') or {}
    return len(dumps(fmt,ensure_ascii=False,separators=(',',':')).encode()) if fmt.get('type')=='json_schema' else 0
