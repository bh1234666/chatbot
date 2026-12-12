"""The wording request has no original archive data. Review still owns the bound plan."""
from copy import deepcopy
import json

from backend import qq_content_realization as realization, qq_cost_projection, qq_persona_render
from backend.domain import ModelAdapter
from backend.model_output_contracts import inspect_output, output_contract
from backend.provider_prefix_match import PrefixMatcher
from backend.qq_reply_policy import reply_policy
from src.application.context_sources import sourced_message


def test_final_provider_only_gets_wording_and_review_keeps_sources():
    matcher = PrefixMatcher()
    def turn(handle, text):
        plan = {'intent':'report', 'points':[text]}
        prepared = dict(content_plan=plan,content_plan_sha256=realization.sha(plan),
                        text=text,text_sha256=realization.sha(text))
        data = {'request_context':{'records':[{'record_id':'source-a','text':'internal history'}]},
                'reply_policy':reply_policy(), 'contextual_evidence':[]}
        payload = {'attribution_context':data, 'render_binding':realization.binding(prepared,data),
                   'prepared_result':{'content_plan':plan}}
        def msg(kind,content,system=True):
            return sourced_message({'role':'system' if system else 'user','content':content},kind=kind,
                source_ref='operation:'+handle+':'+kind,trust='platform_authority' if system else 'untrusted_data')
        original = [msg('persona_render_identity','Use a concise style.'),
                    msg('persona_render_policy','Internal audit.'),
                    msg('prepared_result',json.dumps(payload),False)]
        saved = deepcopy(original)
        projected = qq_cost_projection.render(original)
        wire,view = ModelAdapter._prepare_provider_messages(projected,[],64000)
        final,witness = matcher.finalize(wire,[],view,64000,endpoint='fixture',model='fixture',options={},
            context={'operation_id':handle,'owner_scope':'a','conversation_id':'conv','channel':'qq',
                     'group_id':'group','archive_id':'archive','stage':'persona_render'})
        matcher.confirm(*witness)
        assert original == saved and 'internal history' not in str(final)
        assert json.loads(final[-1]['content'])=={'prepared_result':{'content_plan':plan},'reply_policy':data['reply_policy']}
        answer = {'content':json.dumps({'schema':'qq.wording.v1','status':'rendered','segments':[text]}),
                  'finish_reason':'stop'}
        assert inspect_output(answer,output_contract('persona_render',content_plan=True)).structurally_valid
        assert qq_persona_render.parse(answer,prepared,render_messages=original)==(text,None)
        payload['attribution_context']['request_context']['records'].clear()
        original[-1]['content']=json.dumps(payload)
        assert qq_persona_render.parse(answer,prepared,render_messages=original)[0] is None
        return final,view

    old,_=turn('A','It is raining.')
    new,view=turn('B','It is sunny.')
    assert old[:-1]==new[:-1] and view['history_prefix_match']['matched_blocks']==len(old)-1
