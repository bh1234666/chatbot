"""Bind the original context owner to its verified running provider tokenizer."""
from functools import wraps,lru_cache
from pathlib import Path
import json,urllib.request

BASE='http://127.0.0.1:8003/v1'
MODEL='local-model'
COUNTER='http://127.0.0.1:8003/v1/chat/completions/count_tokens'

def install(root):
    from backend.domain import ModelAdapter
    from src.application.context_token_estimator import RequestTokenizer,current_request_tokenizer
    if getattr(ModelAdapter,'_exact_basalt_tokenizer',False):return {'installed':True}
    original=ModelAdapter.complete
    evidence=Path(root)/'audits/exact-tokenizer-validation-20261114.json'
    @wraps(original)
    def complete(self,messages,tools=None,audit_context=None,timeout_seconds=None,options=None):
        cfg=self.config
        try:
            proof=json.loads(evidence.read_text())
        except (OSError,ValueError,TypeError):
            proof=None
        verified=(cfg.get('base_url','').rstrip('/')==BASE and cfg.get('model')==MODEL
                  and isinstance(proof,dict) and proof.get('validated') is True)
        if not verified:
            token=current_request_tokenizer.set(None)
            try:return original(self,messages,tools,audit_context,timeout_seconds,options)
            finally:current_request_tokenizer.reset(token)
        request_options=self._provider_request_options(options)
        @lru_cache(maxsize=8)
        def count_encoded(encoded):
            req=urllib.request.Request(COUNTER,data=encoded.encode(),headers={'Content-Type':'application/json'})
            with urllib.request.urlopen(req,timeout=8) as response:value=json.load(response)
            if (value.get('model')!=MODEL or value.get('renderer')!='basalt-openai-exact-v1'
                    or value.get('includes_protocol_overhead') is not True):
                raise ValueError('Tokenizer provider identity mismatch')
            count=value.get('input_tokens')
            if type(count) is not int or count<1:raise ValueError('Tokenizer count invalid')
            return count
        def count_request(wire_messages,wire_tools):
            payload={'model':MODEL,'messages':wire_messages}
            if wire_tools:payload.update(tools=wire_tools,tool_choice='auto')
            payload.update(request_options)
            return count_encoded(json.dumps(payload,ensure_ascii=False,separators=(',',':')))
        binding=RequestTokenizer(BASE,MODEL,'chat_completions','basalt-openai-exact-v1',str(evidence),count_request,True)
        token=current_request_tokenizer.set(binding)
        try:return original(self,messages,tools,audit_context,timeout_seconds,options)
        finally:current_request_tokenizer.reset(token)
    ModelAdapter.complete=complete;ModelAdapter._exact_basalt_tokenizer=True
    return {'installed':True,'provider':MODEL,'full_request_count':True,'fallback':'original_utf8_upper_bound'}
