"""Decaying participation effort: private preference evidence, never admission."""
from datetime import datetime, timezone, timedelta
import hashlib,json,math
from contextlib import closing, nullcontext
from copy import deepcopy

DEFAULTS = {'enabled': False, 'capacity': 100.0, 'r2_round_cost': 0.4,
            'output_round_cost': 8.0, 'recovery_half_life_minutes': 8.0}
INSTRUCTION = ('This is a flexible participation preference, NEVER a reply quota, random probability, '
 'cooldown, tool/time/token budget or admission threshold. A full balance means you can speak, '
 'not that speaking is worthwhile. Casual conversation and jokes can be worthwhile without '
 'inventing a novel fact. energy_balance and available_fraction preserve accumulated effort '
 'below zero; deficit is that unrecovered effort, not a separate charge. The clamped value of '
 'zero does not erase it. As balance falls or becomes negative, prefer letting optional '
 'interjections pass and leaving conversational space, especially after your own recent replies. '
 'Recent delivered output and pending proactive replies describe the current rhythm separately '
 'from the effort ledger: even with a high balance, prefer yielding over piling on with another '
 'variant of a joke, courtesy comeback or replaceable comment. A new topic does not reset '
 'accumulated fatigue, and being able to think of another line is not a reason to send it. '
 'A real @SELF defaults to responding unless the main model judges a reply unnecessary. '
 'Questions actually addressed to SELF, necessary unanswered follow-ups with substantive need, '
 'and unfinished accepted tasks can outweigh low or negative balance. A follow-up label alone '
 'does not establish this need: another bot replying politely or extending the same joke is '
 'not an automatic exception. Judge the actual exchange. Never abandon, pause or reduce an '
 'accepted task to recover stamina; do not shorten its reasoning, tools, polish or answer. '
 'Decide relevance and conversational need yourself; stamina and recent rhythm cannot force '
 'REPLY or SILENT. Never tell users you are blocked, tired or awaiting recovery because of this metric.')

def validate_parameters(value):
    if not isinstance(value,dict) or set(value)-set(DEFAULTS):
        raise ValueError('Invalid participation stamina fields')
    result={**DEFAULTS,**value}
    if type(result['enabled']) is not bool:
        raise ValueError('Stamina enabled must be boolean')
    for key in set(DEFAULTS)-{'enabled'}:
        number=result[key]
        if type(number) not in (int,float) or not math.isfinite(number) or number<0:
            raise ValueError('Stamina parameters must be finite nonnegative numbers')
    if result['capacity']<=0 or result['recovery_half_life_minutes']<=0:
        raise ValueError('Stamina capacity and recovery half-life must be positive')
    return result

def stream(scope, endpoint, group, archive):
    return 'qq-stamina:'+hashlib.sha256(json.dumps([scope,endpoint,str(group),archive],separators=(',',':')).encode()).hexdigest()

def record_rounds(store,db,principal,handle_id,binding,count):
    if not all(binding.get(k) for k in ('endpoint_id','group_id','archive_id')):
        return
    # Same owner transaction as the monotonically increasing advisory counters:
    # rereads/restarts cannot charge again, including refresh/final decision calls.
    store._append_event(db,stream(principal.owner_scope,binding['endpoint_id'],binding['group_id'],binding['archive_id']),
        'qq.participation_effort',principal.principal_id,{'r2_rounds':count,'handle_id':handle_id},correlation_id=handle_id)

def energy(parameters, events, now):
    p=validate_parameters(parameters);debt=0.0;counts={'r2_rounds':0,'output_rounds':0}
    for stamp,r2,output in events:
        age=max(0.0,now-stamp)
        decay=2.0**(-age/(60*p['recovery_half_life_minutes']))
        debt+=(r2*p['r2_round_cost']+output*p['output_round_cost'])*decay
        counts['r2_rounds']+=r2;counts['output_rounds']+=output
    balance=p['capacity']-debt
    return {'value':round(max(0.0,balance),3),'capacity':p['capacity'],
            'energy_balance':round(balance,3),'deficit':round(max(0.0,-balance),3),
            'available_fraction':round(balance/p['capacity'],6),
            'decayed_effort':round(debt,3),**counts}


def with_pressure(stamina, *, window_seconds, delivered_agent_messages,
                  other_participant_messages, pending_proactive_responses):
    """Combine one observed rhythm window with a stamina snapshot, without charging.

    The caller owns the native timeline and current fenced pending observations.
    Lifetime round counters cannot stand in for these recent observations. This
    function owns no persistence, scheduling, admission or participation decision.
    """
    result=deepcopy(stamina)
    if not result.get('enabled'):
        return result
    if type(window_seconds) not in (int,float) or not math.isfinite(window_seconds) or window_seconds<=0:
        raise ValueError('Participation rhythm window must be finite and positive')
    counts=(delivered_agent_messages,other_participant_messages,pending_proactive_responses)
    if any(type(value) is not int or value<0 for value in counts):
        raise ValueError('Participation rhythm counts must be nonnegative integers')
    parameters=validate_parameters(result['parameters'])
    pending_effort=pending_proactive_responses*parameters['output_round_cost']
    projected_balance=result['energy_balance']-pending_effort
    result['hard_gate']=False
    result['contextual_pressure']={
        'window_seconds':window_seconds,
        'delivered_agent_messages':delivered_agent_messages,
        'other_participant_messages':other_participant_messages,
        'pending_proactive_responses':pending_proactive_responses,
        'recent_output_pace_per_minute':round(delivered_agent_messages*60/window_seconds,6),
        'agent_message_share':round(delivered_agent_messages/max(1,delivered_agent_messages+other_participant_messages),6),
        'pending_output_effort_estimate':round(pending_effort,3),
        'projected_energy_balance':round(projected_balance,3),
        'after_one_more_optional_output':round(projected_balance-parameters['output_round_cost'],3),
        'basis':'caller_observed_current_window_and_fenced_pending_owners',
        'instruction':'These are recent turn-taking observations, not additional effort charges or reply limits. '
            'projected_energy_balance estimates the current balance after one output for each observed '
            'pending proactive response; after_one_more_optional_output also estimates one proposed '
            'optional output. These unsent-load estimates use the existing output cost, are not ledger '
            'deductions, and disappear when the pending observation retires. Already delivered output '
            'is not subtracted again. They cover only the observed proactive pending owners, not other '
            'communication intents, unknown delivery effects or every possible in-flight message. '
            'Recent output and pending proactive replies increase the preference to leave room for others, '
            'including when energy is high. Weigh the particular proposed contribution against what you '
            'already said or plan to say; another wording, joke variant or other-bot courtesy reply alone '
            'does not create a need to speak. Zero observations are not proof of an invitation, nor proof '
            'that there is no ongoing delivery. Apply the stamina instruction without canceling accepted work.'}
    return result

def observe(store,scope,endpoint,group,archive,parameters=None,now=None,*,connection=None):
    """Read effort in the caller's snapshot, or own a standalone read transaction.

    A borrowed connection's transaction and lifetime remain with its owner. The
    participation owner uses this to read pending plans and delivered receipts
    from one snapshot rather than counting a concurrent delivery in both views.
    """
    p=validate_parameters(parameters or DEFAULTS)
    if not p['enabled']:return {'enabled':False,'parameters':p}
    now=datetime.now(timezone.utc).timestamp() if now is None else now
    events=[]
    with (closing(store.connect()) if connection is None else nullcontext(connection)) as db:
        if connection is None:
            db.execute('BEGIN')
        # Exact per-archive event stream is indexed by the original event owner.
        # Full stream preserves long half-life configurations; no truncated ledger.
        for row in db.execute('SELECT occurred_at,payload_json FROM domain_events WHERE stream_id=? AND event_type=?',
                (stream(scope,endpoint,group,archive),'qq.participation_effort')):
            payload=json.loads(row['payload_json']);events.append((datetime.fromisoformat(row['occurred_at'].replace('Z','+00:00')).timestamp(),int(payload['r2_rounds']),0))
        # Each acknowledged final/progress emission is one output round. Parts,
        # retries, and PARTIAL -> APPLIED changes never create extra rounds.
        # Use the immutable emission creation time. Reconciliation can update an
        # old row today; that must not make an old output consume fresh stamina.
        # Keep the exact ledger: append order does not prove monotonic timestamps.
        for table,key in [('qq_runtime_deliveries','handle_id'),('qq_runtime_feedback','feedback_id')]:
            if not {'owner_scope','endpoint_id','group_id','archive_id','created_at','status'} <= {r[1] for r in db.execute('PRAGMA table_info('+table+')')}:
                continue
            for row in db.execute('SELECT '+key+',created_at FROM '+table+
                    " WHERE owner_scope=? AND endpoint_id=? AND group_id=? AND archive_id=? AND status IN ('APPLIED','PARTIALLY_APPLIED')",
                    (scope,endpoint,str(group),archive)):
                events.append((datetime.fromisoformat(row['created_at'].replace('Z','+00:00')).timestamp(),0,1))
    return {'enabled':True,'parameters':p,**energy(p,events,now),'observed_at':datetime.fromtimestamp(now,timezone.utc).isoformat(),
            'scope':'this bot archive and group only','accounting':'R2 admitted rounds (including silence/refresh), acknowledged public output rounds; no token or length cost',
            'hard_gate':False,'instruction':INSTRUCTION}
