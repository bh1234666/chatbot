"""Compare layouts of the same admitted request, with a deterministic request tokenizer."""
import hashlib
import json
import pytest

from backend.provider_prefix_match import PrefixMatcher
from src.application.context_sources import sourced_message
from src.application.context_wire_projection import project_message
from src.application.context_token_estimator import RequestTokenizer, current_request_tokenizer, estimate_bound_input


@pytest.mark.parametrize('limit,expected,matched,rejected', [
    (121,'ABCD',6,0), (100,'BADC',3,1), (99,'ABDC',3,2), (89,'DCBA',1,5),
])
def test_over_budget_best_branch_does_not_hide_an_admissible_branch(limit,expected,matched,rejected):
    cards = {v:project_message(sourced_message({'role':'user','content':v},
             kind='account_memory_context', source_ref='test:'+v, required=False))
             for v in ['A','B','C','D']}
    head=project_message({'role':'system','content':'policy'})
    tail=project_message({'role':'user','content':'now'})
    def wire(order):return [head,*(cards[v] for v in order),tail]
    def seq(messages):return ''.join(m['content'] for m in messages[1:-1])
    def count(messages,tools):
        assert tools==catalog
        return {'ABCD':121, 'BACD':160, 'BADC':100, 'DCBA':80}.get(seq(messages),90)
    catalog=[{'type':'function','function':{'name':'fixture','parameters':{'type':'object'}}}]
    token=current_request_tokenizer.set(RequestTokenizer('fixture','m','chat_completions','1','offline',count,True))
    matcher=PrefixMatcher()
    try:
        def submit(messages,budget):
            est=estimate_bound_input(messages,catalog)
            view={'token_estimator':est.estimator,'estimated_input_tokens':est.estimated_input_tokens,
                  'token_estimate':est.manifest(),'payload_bytes':est.payload_bytes}
            result,witness=matcher.finalize(messages,catalog,view,budget,endpoint='fixture',model='m',options={},
                   context={'owner_scope':'test','stage':'content_preparation','conversation_id':'c','channel':'web-local-agent'})
            return result,witness,view
        # Both layouts pass the same finalizer. BACD (160) cannot displace ABCD
        # (121) while establishing the second historical branch.
        for order,budget in [('BA',100),('ABCD',130)]:
            sent,w,_=submit(wire(order),budget)
            assert seq(sent)==order
            matcher.confirm(*w)
        original=wire('DCBA')
        result,witness,view=submit(original,limit)
        assert seq(result)==expected
        assert sorted(map(id,result))==sorted(map(id,original))
        assert view['estimated_input_tokens']==estimate_bound_input(result,catalog).estimated_input_tokens
        if result is not original:
            assert view['payload_sha256']==hashlib.sha256(json.dumps(result,ensure_ascii=False,separators=(',',':')).encode()).hexdigest()
        assert view['history_prefix_match']['matched_blocks']==matched
        assert view['history_prefix_match'].get('budget_rejected_layouts',0)==rejected
        assert view['token_estimate']['estimated_input_tokens']<=limit
        assert [d for d,_,_ in witness[1]]==[
            hashlib.sha256(json.dumps(m,ensure_ascii=False,separators=(',',':')).encode()).digest() for m in result]
    finally:
        current_request_tokenizer.reset(token)


def test_prefix_reuses_multiple_independent_runs_without_crossing_fixed_boundary():
    matcher = PrefixMatcher()
    context = dict(owner_scope='owner', conversation_id='chat', stage='content_preparation', channel='web-local-agent')
    def card(name):
        return project_message(sourced_message({'role':'user','content':name},
                               kind='account_memory_context', source_ref='memory:'+name, required=False))
    def submit(messages, **extra):
        measured = estimate_bound_input(messages, [])
        view = {'token_estimator': measured.estimator}
        sent, proof = matcher.finalize(messages, [], view, 4096, endpoint='fixture', model='m',
                                       options={}, context={**context, **extra})
        return sent, proof, view['history_prefix_match']
    head = project_message({'role':'system','content':'policy'})
    fixed = project_message({'role':'user','content':'historical point'})
    tail = project_message({'role':'user','content':'current question'})
    a, b, c, d = map(card, 'abcd')
    previous = [head,a,b,fixed,c,d,tail]
    _, witness, _ = submit(previous)
    matcher.confirm(*witness)
    current = [head,b,a,fixed,d,c,tail]
    sent, _, stats = submit(current)
    assert sent == previous and stats['matched_blocks'] == len(previous)
    assert sorted(map(id,sent)) == sorted(map(id,current))
    changed = project_message({'role':'user','content':'historical point withdrawn'})
    sent, _, stats = submit([head,b,a,changed,d,c,tail])
    assert sent == [head,a,b,changed,d,c,tail] and stats['matched_blocks'] == 3
    sent, _, stats = submit(current, owner_scope='different owner')
    assert sent == current and stats['matched_blocks'] == 0


def test_tail_only_lists_exceptions_and_never_changes_normal_prefix(tmp_path):
    from src.application.context_wire_projection import validate_tool_pairing
    matcher = PrefixMatcher()
    context = {'owner_scope': 'owner', 'conversation_id': 'conv', 'stage': 'content_preparation',
               'channel': 'web-local-agent'}
    head = [project_message({'role': 'user', 'content': 'question'}),
            project_message({'role': 'assistant', 'reasoning_content': 'ordered', 'tool_calls': [
                {'id': 'x', 'function': {'name': 'memory_retrieve', 'arguments': '{}'}}]})]
    def result(content, kind):
        return project_message(sourced_message({'role': 'tool', 'tool_call_id': 'x', 'content': content},
            kind=kind, source_ref='operation:op:tool:x', trust='untrusted_data'))
    normal = head + [result('{"status":"ok","content":"old"}','tool_result')]
    gone = head + [result('{"status":"source_revoked","valid_for_action":false}','source_revocation')]

    def send(messages, budget=10000, **kw):
        est = estimate_bound_input(messages, [])
        return matcher.finalize(messages, [], {'token_estimator': est.estimator}, budget,
            endpoint='fixture', model='m', options={}, context=context, **kw)

    archive = tmp_path / 'layouts.sqlite'
    archive.touch()
    matcher.bind_archive(archive)
    ordinary, _ = send(normal)
    assert ordinary == normal
    indexed, witness = send(gone, prefix_added=lambda item: item is head[0])
    assert indexed[:-1] == gone
    table = json.loads(indexed[-1]['content'])
    assert table['information_block_exceptions'] == [[1, 'prefix_added'],[3, 'unavailable']]
    assert '"old"' not in json.dumps(indexed)
    validate_tool_pairing(indexed)
    assert len(witness[1]) == len(indexed)
    limited, _ = send(gone, budget=estimate_bound_input(gone, []).estimated_input_tokens)
    assert limited == gone
    # Only an owner-authorized historical view with a confirmed prefix qualifies.
    logical = gone[-1].logical_message()
    logical['_context_source']['withdrawn_prefix_bytes'] = normal[-1]['content']
    readable = head + [project_message(logical)]
    assert send(readable)[0][:-1] == gone
    matcher.confirm(*send(normal)[1])
    matcher = PrefixMatcher()
    matcher.bind_archive(archive)  # simulate a fresh worker with only the durable witness
    retained, _ = send(readable)
    assert retained[:-1] == normal
    assert json.loads(retained[-1]['content'])['information_block_exceptions'] == [[3,'unavailable']]
    validate_tool_pairing(retained)
    assert send(gone)[0][:-1] == gone
    assert send(readable, budget=estimate_bound_input(gone, []).estimated_input_tokens)[0] == gone



def test_withdrawn_candidate_bytes_survive_projection_but_do_not_enter_manifest():
    logical = sourced_message({'role':'tool', 'tool_call_id':'a', 'content':'withdrawn'},
                             kind='source_revocation', source_ref='operation:o:tool:a')
    logical['_context_source']['withdrawn_prefix_bytes'] = 'historical fixture'
    projected = project_message(logical)
    assert projected.logical_message() == logical
    assert 'historical fixture' not in json.dumps(projected.source.manifest())
    assert 'historical fixture' not in json.dumps(projected)

def test_live_match_can_reorder_after_128_fixed_messages():
    from backend.provider_prefix_match import _block
    matcher = PrefixMatcher()
    head = [project_message({'role':'user', 'content':str(i)}) for i in range(128)]
    a,b = [project_message(sourced_message({'role':'user','content':s},
            kind='account_memory_context',source_ref=s,required=False)) for s in ('a','b')]
    previous = head+[a,b]
    matcher.confirm('scope',tuple(map(_block,previous)),None)
    current=head+[b,a]
    _,paths=matcher.paths('scope')
    chosen,_,stats=matcher._arrange(current,tuple(map(_block,current)),paths)
    assert chosen==previous and stats['matched_blocks']==130
