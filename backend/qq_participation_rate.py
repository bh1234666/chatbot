"""Atomic admission against the original QQ patrol counter, after R2 judgment."""
from datetime import datetime,timedelta,timezone
import hashlib
import json
from contextlib import closing
import sqlite3


CHINA_TIME = timezone(timedelta(hours=8))


def beijing_day(moment):
    """The configured proactive daily allowance uses the Beijing calendar."""
    return moment.astimezone(CHINA_TIME).date().isoformat()


def _rate_state_key(group_id, archive_id):
    identity = json.dumps([group_id, archive_id], ensure_ascii=False, separators=(',', ':'))
    return 'qq-participation-rate-head:' + hashlib.sha256(identity.encode()).hexdigest()


def _reservation(db, handle_id):
    row = db.execute("SELECT event_id,payload_json FROM domain_events WHERE stream_id=? "
        "AND event_type='qq.participation_rate_reserved' ORDER BY stream_seq DESC LIMIT 1",
        ('chain:' + handle_id,)).fetchone()
    return (row['event_id'], json.loads(row['payload_json'])) if row else (None, None)


def _released(db, handle_id, reservation_id):
    return db.execute("SELECT 1 FROM domain_events WHERE stream_id=? "
        "AND event_type='qq.participation_rate_released' "
        "AND json_extract(payload_json,'$.reservation_id')=? LIMIT 1",
        ('chain:' + handle_id, reservation_id)).fetchone() is not None


def _rate_head(db, key):
    row = db.execute('SELECT value FROM metadata WHERE key=?', (key,)).fetchone()
    return json.loads(row[0]) if row else {}


def _other_inflight(db, principal, handle_id, endpoint_id, group_id, archive_id, pending):
    """Observe original owners; preparing is neither a reply promise nor a gate."""
    current=db.execute('SELECT i.bot_identity,i.watermark,o.conversation_id FROM qq_inbox i JOIN operations o '
        'ON o.handle_id=i.handle_id AND o.owner_scope=i.owner_scope WHERE i.handle_id=? AND i.owner_scope=?',
        (handle_id,principal.owner_scope)).fetchone()
    if current is None or not current['conversation_id']:
        return {'other_preparation_count':0,'other_preparations':[]}
    bot=current['bot_identity']
    preparing={}
    if db.execute("SELECT 1 FROM sqlite_master WHERE type='table' AND name='interrupt_handle_state'").fetchone():
        # Materialize small active operation identities first. No historical
        # checkpoint scan; each surviving handle uses the native composite PK.
        rows=db.execute("WITH active AS MATERIALIZED (SELECT handle_id,owner_scope "
            "FROM operations INDEXED BY operations_qq_inflight_v1 "
            "WHERE owner_scope=? AND handle_id!=? AND conversation_id=? AND status IN ('accepted','queued','running','waiting','partial')) "
            "SELECT a.handle_id,h.checkpoint_json,COALESCE(CAST(json_extract(i.payload_json,'$.user_id') AS TEXT),"
            "CAST(json_extract(i.payload_json,'$.sender.user_id') AS TEXT),'') source_sender FROM active a CROSS JOIN interrupt_handle_state h "
            "ON h.owner_scope=a.owner_scope AND h.handle_id=a.handle_id CROSS JOIN qq_inbox i INDEXED BY qq_inbox_handle_owner_v1 "
            "ON i.owner_scope=a.owner_scope AND i.handle_id=a.handle_id "
            "WHERE h.runtime_state='RUNNING' AND i.endpoint_id=? AND i.bot_identity=? AND i.watermark<? "
            "AND CAST(json_extract(i.payload_json,'$.group_id') AS TEXT)=? "
            "AND i.status NOT IN ('TERMINAL','RECALLED','DELETED') AND COALESCE(json_extract(i.payload_json,'$.recalled'),0)!=1 "
            "AND NOT EXISTS(SELECT 1 FROM qq_runtime_deliveries d WHERE d.owner_scope=a.owner_scope "
            "AND CAST(COALESCE(json_extract(d.plan_json,'$.source_handle_id'),d.handle_id) AS TEXT)=CAST(a.handle_id AS TEXT) "
            "AND COALESCE(json_extract(d.plan_json,'$.source_handle_id'),d.handle_id)=a.handle_id AND d.status IN ('QUEUED','DISPATCHING','UNKNOWN','APPLIED','PARTIALLY_APPLIED'))",
            (principal.owner_scope,handle_id,current['conversation_id'],endpoint_id,bot,current['watermark'],group_id)).fetchall()
        for row in rows:
            source=row['handle_id']
            if source in pending:continue
            try:
                document=json.loads(row['checkpoint_json'])
                window=(document.get('interrupt_runtime') or {}).get('input_lifecycle') or {}
            except (TypeError,ValueError,AttributeError):continue
            if not isinstance(window,dict):continue
            binding=window.get('binding') or {}
            if (not isinstance(binding,dict) or window.get('phase') not in ('PREPARING','DECIDING') or binding.get('channel')!='qq'
                    or binding.get('archive_id')!=archive_id or binding.get('group_id')!=group_id
                    or binding.get('endpoint_id')!=endpoint_id or binding.get('bot_identity')!=bot
                    or binding.get('owner_scope')!=principal.owner_scope
                    or binding.get('conversation_id')!=current['conversation_id'] or not binding.get('participant_id')
                    or binding.get('participant_id')==bot or binding.get('participant_id')!=row['source_sender']):continue
            from .interrupt_runtime import DurableInterruptService
            from .domain import DomainFault
            try:resource=DurableInterruptService.input_resource_key(window,source)
            except (DomainFault,KeyError,TypeError,ValueError):continue
            lease=db.execute("SELECT 1 FROM qq_turn_leases l JOIN qq_turn_fences f ON f.resource_key=l.resource_key "
                "AND f.current_fencing=l.fencing_token WHERE l.resource_key=? AND l.owner_scope=? "
                "AND l.handle_id=? AND l.status='ACTIVE'",(resource,principal.owner_scope,source)).fetchone()
            if lease is None:continue
            decision=db.execute('SELECT action FROM qq_patrol_decisions WHERE owner_scope=? AND handle_id=? ORDER BY created_at DESC LIMIT 1',
                (principal.owner_scope,source)).fetchone()
            if decision is not None:continue
            preparing[source]={'source_handle_id':source,'phase':window['phase']}
    return {'other_preparation_count':len(preparing),'other_preparations':[preparing[k] for k in sorted(preparing)[:8]]}


def _committed_pending_intents(store, db, principal, handle_id, endpoint_id, group_id, archive_id, timeline):
    """Observed plans of visible inputs; no new input or participation authority."""
    visible = {str(x.get('source_handle_id')) for x in timeline if x.get('source_handle_id')}
    visible.discard(handle_id)
    if not visible:
        return []
    current = db.execute('SELECT i.bot_identity,o.conversation_id FROM qq_inbox i JOIN operations o '
        'ON o.handle_id=i.handle_id AND o.owner_scope=i.owner_scope WHERE i.handle_id=? AND i.owner_scope=?',
        (handle_id,principal.owner_scope)).fetchone()
    if current is None or not current['conversation_id']:
        return []
    rows = db.execute("SELECT o.handle_id FROM operations o INDEXED BY operations_qq_inflight_v1 "
        "CROSS JOIN qq_inbox i INDEXED BY qq_inbox_handle_owner_v1 ON i.handle_id=o.handle_id AND i.owner_scope=o.owner_scope "
        "WHERE o.owner_scope=? AND o.conversation_id=? AND o.handle_id IN (SELECT value FROM json_each(?)) "
        "AND o.status IN ('accepted','queued','running','waiting','partial') AND i.endpoint_id=? AND i.bot_identity=? "
        "AND CAST(json_extract(i.payload_json,'$.group_id') AS TEXT)=? "
        "AND i.status NOT IN ('TERMINAL','RECALLED','DELETED') AND COALESCE(json_extract(i.payload_json,'$.recalled'),0)!=1 "
        "AND NOT EXISTS(SELECT 1 FROM qq_runtime_deliveries d WHERE d.owner_scope=o.owner_scope "
        "AND CAST(COALESCE(json_extract(d.plan_json,'$.source_handle_id'),d.handle_id) AS TEXT)=CAST(o.handle_id AS TEXT) "
        "AND COALESCE(json_extract(d.plan_json,'$.source_handle_id'),d.handle_id)=o.handle_id "
        "AND d.status IN ('QUEUED','DISPATCHING','UNKNOWN','APPLIED','PARTIALLY_APPLIED')) ORDER BY i.watermark DESC LIMIT 8",
        (principal.owner_scope,current['conversation_id'],json.dumps(sorted(visible)),endpoint_id,current['bot_identity'],group_id)).fetchall()
    result = []
    for row in rows:
        receipt = store.committed_r2_handoff(principal,row['handle_id'],connection=db)
        if not receipt:
            continue
        binding = receipt.get('binding') or {}
        expected = {'owner_scope':principal.owner_scope,'endpoint_id':endpoint_id,'group_id':group_id,
                    'archive_id':archive_id,'bot_identity':current['bot_identity'],'conversation_id':current['conversation_id']}
        if any(str(binding.get(k) or '') != str(v) for k,v in expected.items()):
            continue
        state = db.execute('SELECT checkpoint_json,runtime_state FROM interrupt_handle_state WHERE owner_scope=? AND handle_id=?',
            (principal.owner_scope,row['handle_id'])).fetchone()
        if not state or state['runtime_state'] != 'RUNNING':
            continue
        window = (json.loads(state['checkpoint_json']).get('interrupt_runtime') or {}).get('input_lifecycle') or {}
        if (window.get('phase') not in ('EXECUTING','FINALIZING') or window.get('binding') != binding
                or window.get('activation_epoch') != receipt.get('activation_epoch')):
            continue
        from .interrupt_runtime import DurableInterruptService
        from .domain import DomainFault
        try:
            resource = DurableInterruptService.input_resource_key(window,row['handle_id'])
        except DomainFault:
            continue
        lease = db.execute("SELECT 1 FROM qq_turn_leases l JOIN qq_turn_fences f ON f.resource_key=l.resource_key "
            "AND f.current_fencing=l.fencing_token WHERE l.resource_key=? AND l.owner_scope=? AND l.handle_id=? AND l.status='ACTIVE'",
            (resource,principal.owner_scope,row['handle_id'])).fetchone()
        if lease is None:
            continue
        acts = []
        for act in (receipt.get('proposal') or {}).get('acts',[]):
            targets = act.get('target_source_ids') or []
            intent = act.get('communicative_intent')
            if not targets or not set(targets) <= visible or not isinstance(intent,str) or not intent.strip():
                continue
            acts.append({'kind':act['kind'],'target_source_ids':targets,'communicative_intent':intent})
        if acts:
            result.append({'source_handle_id':row['handle_id'],'handoff_id':receipt['handoff_id'],
                'state':'COMMITTED_NOT_DELIVERED','acts':acts})
    return result


def _owned_pending_responses(db, principal, handle_id, endpoint_id, group_id, archive_id):
    """Count chosen replies still held by their original QQ input/lease owner."""
    current = db.execute('SELECT i.bot_identity,o.conversation_id FROM qq_inbox i JOIN operations o '
        'ON o.handle_id=i.handle_id AND o.owner_scope=i.owner_scope WHERE i.handle_id=? AND i.owner_scope=? '
        "AND i.endpoint_id=? AND CAST(json_extract(i.payload_json,'$.group_id') AS TEXT)=?",
        (handle_id,principal.owner_scope,endpoint_id,group_id)).fetchone()
    if current is None or not current['conversation_id'] or not db.execute(
            "SELECT 1 FROM sqlite_master WHERE type='table' AND name='interrupt_handle_state'").fetchone():
        return set()
    rows = db.execute("SELECT p.handle_id,h.runtime_state,h.activation_epoch control_epoch,h.checkpoint_json,"
        "c.activation_epoch execution_epoch,i.turn_resource,i.turn_fencing,"
        "COALESCE(CAST(json_extract(i.payload_json,'$.user_id') AS TEXT),"
        "CAST(json_extract(i.payload_json,'$.sender.user_id') AS TEXT),'') source_sender "
        "FROM operations o INDEXED BY operations_qq_participation_open_v1 "
        "CROSS JOIN qq_patrol_decisions p INDEXED BY qq_patrol_handle_owner_created_v1 "
        "ON o.handle_id=p.handle_id AND o.owner_scope=p.owner_scope "
        "CROSS JOIN qq_inbox i INDEXED BY qq_inbox_handle_owner_v1 "
        "ON i.handle_id=o.handle_id AND i.owner_scope=o.owner_scope "
        "CROSS JOIN interrupt_handle_state h ON h.handle_id=o.handle_id AND h.owner_scope=o.owner_scope "
        "LEFT JOIN runtime_checkpoints c ON c.handle_id=o.handle_id AND c.owner_scope=o.owner_scope "
        "WHERE o.owner_scope=? AND o.conversation_id=? AND p.endpoint_id=? AND p.group_id=? AND p.archive_id=? "
        "AND p.handle_id!=? AND i.endpoint_id=? AND i.bot_identity=? "
        "AND CAST(json_extract(i.payload_json,'$.group_id') AS TEXT)=? "
        "AND i.status NOT IN ('TERMINAL','RECALLED','DELETED') AND COALESCE(json_extract(i.payload_json,'$.recalled'),0)!=1 "
        "AND o.status NOT IN ('completed','failed','canceled','cancelled','unknown') "
        "AND p.action IN ('REPLY','REPEAT_PLUS_ONE') AND COALESCE(json_extract(p.context_json,'$.engagement_context.explicit_invite'),0)=0 "
        "AND NOT EXISTS(SELECT 1 FROM qq_patrol_decisions newer WHERE newer.handle_id=p.handle_id AND newer.owner_scope=p.owner_scope AND newer.created_at>p.created_at) "
        "AND NOT EXISTS(SELECT 1 FROM qq_runtime_deliveries d WHERE d.owner_scope=o.owner_scope "
        "AND CAST(COALESCE(json_extract(d.plan_json,'$.source_handle_id'),d.handle_id) AS TEXT)=CAST(o.handle_id AS TEXT) "
        "AND d.status IN ('APPLIED','PARTIALLY_APPLIED')) "
        "AND NOT EXISTS(SELECT 1 FROM interrupt_queue q WHERE q.owner_scope=o.owner_scope AND q.handle_id=o.handle_id "
        "AND q.status='PENDING' AND q.classification IN ('stop','abort','continue'))",
        (principal.owner_scope,current['conversation_id'],endpoint_id,group_id,archive_id,handle_id,
         endpoint_id,current['bot_identity'],group_id)).fetchall()
    from .interrupt_runtime import DurableInterruptService
    from .domain import DomainFault
    expected = {'owner_scope':principal.owner_scope,'channel':'qq','endpoint_id':endpoint_id,
        'bot_identity':current['bot_identity'],'group_id':group_id,'archive_id':archive_id,
        'conversation_id':current['conversation_id']}
    pending = set()
    for row in rows:
        try:
            window = (json.loads(row['checkpoint_json']).get('interrupt_runtime') or {}).get('input_lifecycle') or {}
            binding = window.get('binding') or {}
            epoch = window.get('activation_epoch')
            phase = window.get('phase')
            if (row['runtime_state'] != 'RUNNING' or phase not in {'PREPARING','DECIDING','EXECUTING','FINALIZING'}
                    or type(epoch) is not int or epoch < 1 or row['control_epoch'] > epoch
                    or any(binding.get(k) != v for k,v in expected.items())
                    or not binding.get('participant_id') or binding['participant_id'] == current['bot_identity']
                    or binding['participant_id'] != row['source_sender']):
                continue
            # Preparation has no execution checkpoint yet, including a +1
            # dispatch fence. A promoted message can prepare a newer epoch.
            saved_epoch = row['execution_epoch']
            if (saved_epoch is None and phase == 'EXECUTING'
                    or saved_epoch is not None and (saved_epoch > epoch
                        or phase in {'EXECUTING','FINALIZING'} and saved_epoch != epoch)):
                continue
            resource = DurableInterruptService.input_resource_key(window,row['handle_id'])
        except (DomainFault,KeyError,TypeError,ValueError,AttributeError):
            continue
        if resource != row['turn_resource']:
            continue
        lease = db.execute("SELECT 1 FROM qq_turn_leases l JOIN qq_turn_fences f ON f.resource_key=l.resource_key "
            "AND f.current_fencing=l.fencing_token WHERE l.resource_key=? AND l.owner_scope=? "
            "AND l.handle_id=? AND l.status='ACTIVE' AND l.fencing_token=?",
            (resource,principal.owner_scope,row['handle_id'],row['turn_fencing'])).fetchone()
        if lease is not None:
            pending.add(row['handle_id'])
    return pending


def load_context(store,principal,handle_id,endpoint_id,group_id,archive_id,timeline,*,now=None,stamina_parameters=None):
    """Observed recent traffic and committed/pending participation, never a grant."""
    from .qq_timeline import observation_time
    from .qq_participation_stamina import observe, with_pressure
    stamp=(now or datetime.now(timezone.utc)).timestamp()
    recent=[item for item in timeline if 0<=stamp-observation_time(item.get('delivery_recorded_at') or item.get('received_at'))<=120]
    others=sum(item.get('speaker') in {'participant', 'human'} for item in recent)
    agents=sum(item.get('speaker')=='bot' for item in recent)
    with closing(store.connect()) as db:
        db.execute('BEGIN')
        pending=_owned_pending_responses(db,principal,handle_id,endpoint_id,group_id,archive_id)
        try:
            intents=_committed_pending_intents(store,db,principal,handle_id,endpoint_id,group_id,archive_id,timeline)
        except (sqlite3.Error,ValueError,TypeError,KeyError,AttributeError):
            intents=[]
        try:
            inflight=_other_inflight(db,principal,handle_id,endpoint_id,group_id,archive_id,pending)
        except sqlite3.Error:
            # Optional additional context must not disable the original decision.
            inflight={'inflight_observation_status':'unavailable'}
        # A pending plan and its receipt must share a read snapshot: otherwise
        # a concurrent delivery can appear as both estimated and actual effort.
        stamina = observe(store, principal.owner_scope, endpoint_id, str(group_id), archive_id,
            stamina_parameters, stamp, connection=db)
    stamina = with_pressure(stamina, window_seconds=120, delivered_agent_messages=agents,
        other_participant_messages=others, pending_proactive_responses=len(pending))
    return {'stamina':stamina,'window_seconds':120,'other_participant_messages':others,'delivered_agent_messages':agents,
        'agent_message_share':round(agents/max(1,others+agents),6),'pending_proactive_responses':len(pending),
        'pending_communication_intents':intents,
        **inflight,'basis':'original_observation_times_decisions_input_lifecycle_and_delivery_receipts',
        'instruction':'pending_proactive_responses counts chosen proactive replies currently held by their original input and fenced lease owners in this conversation; historical recovery checkpoints without a current owner are excluded. It observes current plans and does not settle, cancel, or resume any task. pending_communication_intents are verified plans for previously visible inputs, including direct invitations, not sent messages, promises, facts, or tasks accepted for this source. Compare your proposed contribution with these purposes; they grant no input, tool, act-target or quote authority. This list is separate from the proactive-only pending count and may be incomplete. Use this current window and pending replies for turn-taking. Other preparations have not chosen to reply; they are not promised messages or accepted work for this source. Compare their source IDs with the existing conversation rather than assuming no other turn is being considered. At most eight preparations are listed; the count covers all observed preparations. The pending count is not proof that nothing was sent: terminal delivery may be in progress or unknown, and progress messages may already be visible. Historical messages are context, not current traffic. Avoid piling on while another proactive response is underway. These observations do not force REPLY, SILENT, waiting, or a new task.'}


def reserve(store,principal,handle_id,group_id,archive_id,policy):
    """Recheck configured limits at commit; one handle holds at most one slot.

    Explicit invitations bypass this function at the caller. Zero limits keep
    their existing unlimited meaning. This is admission, not a delivery receipt.
    """
    with store._write_lock,store.connect() as db:
        db.execute('BEGIN IMMEDIATE')
        prior_id,value=_reservation(db,handle_id)
        if value:
            if (value.get('group_id')!=group_id or value.get('archive_id')!=archive_id
                    or value.get('owner_scope')!=principal.owner_scope):
                db.rollback();return 'reservation_scope_changed'
            if not _released(db,handle_id,prior_id):
                db.rollback();return None
        now=datetime.now(timezone.utc);today=beijing_day(now)
        row=db.execute('SELECT * FROM qq_patrol_state WHERE group_id=? AND archive_id=?',(group_id,archive_id)).fetchone()
        count=int(row['reply_count']) if row and row['counter_date']==today else 0
        daily=int(policy.get('daily_limit',0));cooldown=int(policy.get('cooldown_seconds',0))
        gate=None
        if daily>0 and count>=daily:gate='daily_limit'
        if gate is None and row and row['last_reply_at'] and cooldown>0:
            try:
                last=datetime.fromisoformat(row['last_reply_at'].replace('Z','+00:00'))
                if (now-last.astimezone(timezone.utc)).total_seconds()<cooldown:gate='cooldown'
            except (ValueError,TypeError):gate='cooldown_state_invalid'
        if gate:
            db.rollback();return gate
        reserved_at=now.isoformat()
        state_key=_rate_state_key(group_id,archive_id)
        head=_rate_head(db,state_key)
        previous_last=row['last_reply_at'] if row else None
        previous_id=head.get('reservation_id') if head.get('reserved_at')==previous_last else None
        db.execute('INSERT INTO qq_patrol_state VALUES(?,?,?,?,?) ON CONFLICT(group_id,archive_id) DO UPDATE SET last_reply_at=excluded.last_reply_at,counter_date=excluded.counter_date,reply_count=excluded.reply_count',
            (group_id,archive_id,reserved_at,today,count+1))
        reservation_id=store._append_event(db,'chain:'+handle_id,'qq.participation_rate_reserved',principal.principal_id,
            {'group_id':group_id,'archive_id':archive_id,'owner_scope':principal.owner_scope,'daily_limit':daily,'cooldown_seconds':cooldown,'evidence_scope':'proactive_admission_not_delivery',
             'reservation_version':1,'reserved_at':reserved_at,'counter_date':today,
             'previous_reservation_id':previous_id,'previous_last_reply_at':previous_last},correlation_id=handle_id)
        db.execute('INSERT INTO metadata(key,value) VALUES(?,?) ON CONFLICT(key) DO UPDATE SET value=excluded.value',
            (state_key,json.dumps({'reservation_id':reservation_id,'reserved_at':reserved_at})))
        db.commit();return None


_TERMINAL_UNSENT_OPERATION_STATES = frozenset({'completed','failed','canceled'})
_CONFIRMED_UNSENT_DELIVERY_STATES = frozenset({'DISABLED','CANCELLED','CONFIRMED_NOT_APPLIED'})
RELEASE_ACTOR = 'runtime:qq-participation-rate'


def _possibly_sent(db, handle_id, owner_scope):
    """Follow only this source's indexed final/progress projections.

    Unknown statuses and INTENT are conservative: only explicit no-send states
    permit a refund. Source links cover derived handles; direct lookups also
    retain legacy progress rows whose owner metadata is null.
    """
    seen, pending = set(), [handle_id]
    while pending:
        source = pending.pop()
        if source in seen:
            continue
        seen.add(source)
        for table, direct_index, source_index in (
                ('qq_runtime_deliveries', None, 'qq_deliveries_source_lookup_v1'),
                ('qq_runtime_feedback', 'qq_feedback_handle_owner_v1', 'qq_feedback_source_lookup_v1')):
            direct = ' INDEXED BY ' + direct_index if direct_index else ''
            rows = db.execute('SELECT handle_id,owner_scope,status,provider_message_id FROM ' + table + direct
                + ' WHERE handle_id=?', (source,)).fetchall()
            # Match the existing source expression exactly, so SQLite can seek
            # the source/owner index rather than scan every delivery's JSON.
            rows += db.execute('SELECT handle_id,owner_scope,status,provider_message_id FROM ' + table
                + ' INDEXED BY ' + source_index
                + " WHERE CAST(COALESCE(json_extract(plan_json,'$.source_handle_id'),handle_id) AS TEXT)=? "
                + 'AND (owner_scope=? OR owner_scope IS NULL)', (source,owner_scope)).fetchall()
            for row in rows:
                if row['owner_scope'] not in (None,owner_scope):
                    return True
                if (row['status'] not in _CONFIRMED_UNSENT_DELIVERY_STATES
                        or row['provider_message_id'] not in (None,'','[]','null')):
                    return True
                if row['handle_id'] not in seen:
                    pending.append(row['handle_id'])
    return False


def _rewound_head(db, value):
    """Skip already refunded predecessors without resurrecting their cooldown."""
    previous_id, last = value.get('previous_reservation_id'), value.get('previous_last_reply_at')
    seen = set()
    while previous_id:
        if previous_id in seen:
            raise ValueError('Participation reservation chain contains a cycle')
        seen.add(previous_id)
        prior = db.execute("SELECT stream_id,event_type,payload_json FROM domain_events WHERE event_id=?",
            (previous_id,)).fetchone()
        if prior is None or prior['event_type'] != 'qq.participation_rate_reserved':
            raise ValueError('Participation reservation predecessor is unavailable')
        older = json.loads(prior['payload_json'])
        if (older.get('group_id') != value['group_id'] or older.get('archive_id') != value['archive_id']
                or older.get('reserved_at') != last or not prior['stream_id'].startswith('chain:')):
            raise ValueError('Participation reservation predecessor has a different scope')
        if not _released(db,prior['stream_id'][6:],previous_id):
            break
        previous_id, last = older.get('previous_reservation_id'), older.get('previous_last_reply_at')
    return {'reservation_id':previous_id,'reserved_at':last}


def release(store, handle_id, *, connection=None):
    """Refund without ending work or taking ownership of a caller transaction.

    Delivery recovery can supply its existing connection. A savepoint confines
    refund failures without committing or rolling back a caller transaction;
    on an autocommit connection it owns only the new refund transaction.
    Standalone terminal callbacks retain their original transaction lifecycle.
    """
    if connection is None:
        with store._write_lock,store.connect() as db:
            db.execute('BEGIN IMMEDIATE')
            result=release(store,handle_id,connection=db)
            db.commit()
            return result
    connection.execute('SAVEPOINT qq_participation_refund')
    try:
        result=_release_in_transaction(store,handle_id,connection)
    except BaseException:
        connection.execute('ROLLBACK TO qq_participation_refund')
        connection.execute('RELEASE qq_participation_refund')
        raise
    connection.execute('RELEASE qq_participation_refund')
    return result


def _release_in_transaction(store,handle_id,db):
    reservation_id,value=_reservation(db,handle_id)
    if value is None:
        return 'no_reservation'
    if _released(db,handle_id,reservation_id):
        return 'already_released'
    if (value.get('reservation_version') != 1 or not value.get('reserved_at')
            or not value.get('counter_date') or not value.get('owner_scope')):
        return 'legacy_reservation'
    operation=db.execute('SELECT status FROM operations WHERE handle_id=? AND owner_scope=?',
        (handle_id,value['owner_scope'])).fetchone()
    if operation is None or operation['status'] not in _TERMINAL_UNSENT_OPERATION_STATES:
        return 'not_terminal'
    if _possibly_sent(db,handle_id,value['owner_scope']):
        return 'possibly_sent'
    row=db.execute('SELECT * FROM qq_patrol_state WHERE group_id=? AND archive_id=?',
        (value['group_id'],value['archive_id'])).fetchone()
    count_returned=cooldown_rewound=False
    if row is not None:
        count=int(row['reply_count'])
        if row['counter_date']==value['counter_date']==beijing_day(datetime.now(timezone.utc)) and count>0:
            count-=1;count_returned=True
        state_key=_rate_state_key(value['group_id'],value['archive_id'])
        head=_rate_head(db,state_key)
        last=row['last_reply_at']
        if head.get('reservation_id')==reservation_id and last==value['reserved_at']:
            head=_rewound_head(db,value)
            last=head['reserved_at'];cooldown_rewound=True
            db.execute('UPDATE metadata SET value=? WHERE key=?',(json.dumps(head),state_key))
        db.execute('UPDATE qq_patrol_state SET reply_count=?,last_reply_at=? WHERE group_id=? AND archive_id=?',
            (count,last,value['group_id'],value['archive_id']))
    store._append_event(db,'chain:'+handle_id,'qq.participation_rate_released',RELEASE_ACTOR,
        {'reservation_id':reservation_id,'group_id':value['group_id'],'archive_id':value['archive_id'],
         'owner_scope':value['owner_scope'],'operation_status':operation['status'],
         'count_returned':count_returned,'cooldown_rewound':cooldown_rewound,
         'evidence_scope':'terminal_operation_without_possible_delivery'},correlation_id=handle_id)
    return 'released'
