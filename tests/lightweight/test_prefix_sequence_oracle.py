"""Offline exact oracle for small, ordered prefix-fill replay fixtures.

Each round supplies alternatives with the same required blocks. One character
stands for one equally priced block. Cold blocks cost one unit, warm ones zero;
total input breaks ties. Layouts stay warm throughout this short trace.
"""
from functools import lru_cache


def replay(seed, rounds, cap, *, lookahead):
    def shared(a, b):
        return next((i for i, (x, y) in enumerate(zip(a, b)) if x != y), min(len(a), len(b)))

    @lru_cache(None)
    def solve(i, history):
        if i == len(rounds):
            return (0, 0), ()
        candidates = []
        for wire in sorted(set(rounds[i])):
            if len(wire) > cap:
                continue
            hit = max((shared(wire, prior) for prior in history), default=0)
            now = len(wire) - hit, len(wire)
            if lookahead:
                future, tail = solve(i + 1, history | {wire})
                cost = tuple(a + b for a, b in zip(now, future))
                candidates.append((cost, (wire,) + tail))
            else:
                candidates.append((now, (wire,)))
        cost, path = min(candidates)
        if not lookahead:
            future, tail = solve(i + 1, history | {path[0]})
            return tuple(a + b for a, b in zip(cost, future)), path + tail
        return cost, path

    return solve(0, frozenset(seed))


def test_current_hit_can_force_an_avoidable_prefix_rebuild():
    rounds = [('abcde', 'axbcde'), ('abcdef', 'axbcdef'), ('abcdeg', 'axbcdeg')]
    seed = ('axbcdy',)
    assert replay(seed, rounds, 6, lookahead=False) == ((7, 18), ('axbcde', 'abcdef', 'abcdeg'))
    assert replay(seed, rounds, 6, lookahead=True) == ((6, 17), ('abcde', 'abcdef', 'abcdeg'))


def test_with_headroom_the_same_old_block_pays_for_itself():
    rounds = [('abcde', 'axbcde'), ('abcdef', 'axbcdef'), ('abcdeg', 'axbcdeg')]
    assert replay(('axbcdy',), rounds, 7, lookahead=True) == ((3, 20), ('axbcde', 'axbcdef', 'axbcdeg'))

def test_online_rebuild_cost_flips_fill_choice_at_capacity_boundary():
    from backend.provider_history_fill import continuation_cost
    def blocks(text):
        return tuple((x, None, 1) for x in text)
    base, filled, prior = map(blocks, ('abcde','axbcde','axbcdy'))
    def gain(cap):
        return 5 - 1 - 1 - continuation_cost(base, filled, (prior,), base_tokens=5,
            candidate_tokens=6, cap=cap, growth=1)
    assert gain(6) < 0 < gain(7)
    assert continuation_cost(base, filled, (base, prior), base_tokens=5,
        candidate_tokens=6, cap=6, growth=1) == 0

def test_history_fill_selection_replays_same_required_sequence(monkeypatch):
    from types import SimpleNamespace
    from backend import provider_history_fill as fill
    from backend.provider_prefix_match import PrefixMatcher, _block
    from src.application.context_sources import sourced_message
    from src.application.context_wire_projection import project_message
    from unittest.mock import patch
    import json

    def msg(x):
        return sourced_message({'role':'user','content':json.dumps({'qq_message':
            {'group_id':'g','message_id':x,'sender_qq':'u'}})+'\n'+x},
            kind='conversation_history',source_ref='row:'+x,required=False)
    def run(cap):
        call=object.__new__(fill.Call)
        call.web=False
        call.matcher=PrefixMatcher()
        call.key='fixture'; call.binding=None
        call.used=set();call.sent_rows={}
        call.current=lambda rows: True
        def blocks(seq):return tuple(_block(project_message(msg(x))) for x in seq)
        call.paths={blocks('axbcdy'):'process'}
        sent=[];miss=0
        for required in ('abcde','abcdef','abcdeg'):
            order=required[0]+'x'+required[1:]
            units=[[msg(k)] for k in order]
            selected=set(range(len(order)))-{1}
            project=lambda unit:[project_message(m) for m in unit]
            trial=lambda indices:[project(units[i])[0] for i in sorted(indices)]
            chosen=call.choose(units,{1},selected,project,trial,
                lambda wire: SimpleNamespace(estimated_input_tokens=len(wire)),cap)
            final=''.join(order[i] for i in sorted(selected.union(chosen)))
            assert final.replace('x','')==required
            seq=blocks(final)
            miss+=len(seq)-max(PrefixMatcher._shared(p,seq)[0] for p in call.paths)
            call.matcher.accepted(call.key, call.binding, [units[i][0]['content'] for i in chosen])
            call.paths[seq]='process';sent.append(final)
        return miss,sent
    monkeypatch.setattr(fill.Call,'output_preserving_cap',7,raising=False)
    assert run(6)==(6,['abcde','abcdef','abcdeg'])
    # A confirmed exact extension competes with the append-only forecast.
    assert run(7)==(3,['axbcde','axbcdef','axbcdeg'])
    with patch.object(fill,'continuation_cost',return_value=0):
        assert run(6)==(7,['axbcde','abcdef','abcdeg'])
        assert run(7)==(3,['axbcde','axbcdef','axbcdeg'])

def test_nine_fill_rows_can_unlock_a_long_required_prefix():
    import json
    from types import SimpleNamespace
    from backend.provider_history_fill import Call
    from backend.provider_prefix_match import PrefixMatcher, _block
    from src.application.context_sources import sourced_message
    from src.application.context_wire_projection import project_message

    def row(i):
        header = {'qq_message': {'group_id':'g', 'message_id':str(i), 'sender_qq':'u'}}
        return sourced_message({'role':'user', 'content':json.dumps(header)+'\n'+str(i)},
            kind='conversation_history', source_ref='row:'+str(i), required=False)
    units = [[row(i)] for i in range(30)]
    project = lambda u: [project_message(m) for m in u]
    trial = lambda selected: [project(units[i])[0] for i in sorted(selected)]
    required, gaps = set(range(9,30)), set(range(9))
    path = tuple(map(_block, trial(required | gaps)))
    call = object.__new__(Call)
    call.web=False; call.key='fixture'; call.binding=None; call.matcher=PrefixMatcher()
    call.paths={path:'process'}; call.used=set(); call.sent_rows={}; call.current=lambda rows: True
    call.output_preserving_cap=40
    def choose(cap):
        return call.choose(units,gaps,required,project,trial,
            lambda wire:SimpleNamespace(estimated_input_tokens=len(wire)),cap)
    assert choose(31)==tuple(range(9))
    assert choose(29)==()
    assert len(trial(required))==21
