"""Explicit current-operator citation permission management contracts."""
from copy import deepcopy
from .retrieval_domain_contract import retrieval_domain_contract

def retrieval_permissions_contracts():
    result=[]
    for api,method in (("API-425","GET"),("API-426","POST")):
        row=deepcopy(retrieval_domain_contract())
        row.update(contract_id=api,method=method,path="/api/retrieval/permissions",
            transaction="Original ControlServices principal CAS and domain-event audit",
            semantics="Read or explicitly change the current operator citation permission")
        row["request"]["path"]=[]
        if method=="GET":
            row["request"]["body"]=None
            row["request"]["headers"]=[h for h in row["request"]["headers"] if h["name"]=="X-Contract-Version"]
        else:
            row["request"]["body"]["schema"]={"type":"object","additionalProperties":False,
                "required":["request_id","expected_permissions_hash","capability","enabled"],"properties":{
                    "request_id":{"type":"string","format":"uuid"},
                    "expected_permissions_hash":{"type":"string","pattern":"^[0-9a-f]{64}$"},
                    "capability":{"const":"retrieval.explain_citation"},"enabled":{"type":"boolean"}}}
        row["response"]["schema"]["properties"]["data"]={"type":"object","additionalProperties":False,
            "required":["principal_id","owner_scope","permissions_hash","capabilities"],"properties":{
                "principal_id":{"type":"string","minLength":1},"owner_scope":{"type":"string","minLength":1},
                "permissions_hash":{"type":"string","pattern":"^[0-9a-f]{64}$"},
                "capabilities":{"type":"array","uniqueItems":True,"items":{"const":"retrieval.explain_citation"}}}}
        result.append(row)
    return result
