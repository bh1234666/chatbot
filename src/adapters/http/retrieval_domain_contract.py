"""Explicit domain selection by the existing local control-plane operator."""
from .native_generic_contracts import native_generic_contracts

def retrieval_domain_contract():
    row = native_generic_contracts()[0]
    row.update(contract_id="API-424", path="/api/retrieval/domains/{domain_id}:select",
        permission="AUTHENTICATED", transaction="Original ControlServices domain and principal transaction",
        semantics="Local operator explicitly selects or deselects a domain within their own scope")
    row["request"]["path"] = [{"name":"domain_id","required":True,"schema":{
        "type":"string","pattern":"^[A-Za-z0-9][A-Za-z0-9_.:-]{0,79}$"}}]
    row["request"]["body"]["schema"] = {"type":"object","additionalProperties":False,
        "required":["expected_version","enabled"],"properties":{
            "expected_version":{"type":"integer","minimum":0},"enabled":{"type":"boolean"}}}
    row["response"]["status"] = 200
    return row
