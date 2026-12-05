"""Observed QQ delivery content and ordering, independent of model judgement."""
from datetime import datetime, timezone
import json


def visible_delivery_text(result, status):
    if not isinstance(result, dict):
        return None
    delivery = result.get("delivery")
    delivery = delivery if isinstance(delivery, dict) else {}
    if status == "PARTIALLY_APPLIED":
        value = delivery.get("visible_output")
    elif status == "APPLIED":
        value = delivery.get("visible_output") or result.get("output")
    else:
        return None
    return value if isinstance(value, str) and value.strip() else None


def observation_time(value):
    try:
        stamp = datetime.fromisoformat(str(value or "").replace("Z", "+00:00"))
        return (stamp if stamp.tzinfo else stamp.replace(tzinfo=timezone.utc)).timestamp()
    except (ValueError, OverflowError, OSError):
        return 0.0


def provider_message_ids(value):
    if not isinstance(value, str) or not value:
        return []
    try:
        parsed = json.loads(value)
    except ValueError:
        parsed = value
    if isinstance(parsed, list):
        return [str(item) for item in parsed if isinstance(item, (str, int)) and not isinstance(item, bool)]
    return [str(parsed)] if isinstance(parsed, (str, int)) and not isinstance(parsed, bool) else []


def has_intervening_delivery(connection, endpoint_id, group_id, after, *,
                             before=None, exclude_handle=None, include_inflight=True):
    """Physical group boundary, including replies to older native sources.

    An unbounded read protects an imminent +1 from concurrent/uncertain sends.
    A bounded read locates a persisted insertion between two human receipts;
    an in-flight intent alone does not establish that historical ordering.
    """
    where = "endpoint_id=? AND group_id=?"
    values = [endpoint_id, str(group_id)]
    if exclude_handle is not None:
        where += " AND handle_id<>?"
        values.append(exclude_handle)
    timed = "status IN ('APPLIED','PARTIALLY_APPLIED','UNKNOWN') AND updated_at>=?"
    values.append(after)
    if before is not None:
        timed += " AND updated_at<=?"
        values.append(before)
    where += (" AND (status='DISPATCHING' OR (" + timed + "))"
              if include_inflight else " AND (" + timed + ")")
    if connection.execute("SELECT 1 FROM qq_runtime_deliveries WHERE " + where + " LIMIT 1", values).fetchone():
        return True
    # The final handle exclusion must not hide its earlier public emissions.
    columns = {row[1] for row in connection.execute('PRAGMA table_info(qq_runtime_feedback)')}
    if not {'endpoint_id','group_id','updated_at'} <= columns:
        return False
    progress_values = [endpoint_id, str(group_id), after]
    if before is not None:
        progress_values.append(before)
    progress_where = ("status='DISPATCHING' OR (" + timed + ")" if include_inflight else timed)
    return connection.execute("SELECT 1 FROM qq_runtime_feedback WHERE endpoint_id=? AND group_id=? AND (" + progress_where + ") LIMIT 1", progress_values).fetchone() is not None


def history_scope_predicate(scope, *, progress=False):
    """Shared pre-selection predicate for the original history and progress readers."""
    if scope is None:
        return '', []
    if scope.get('status') != 'bounded':
        return ' AND 0', []
    boundary = ("(q.watermark<? OR q.handle_id IN (SELECT value FROM json_each(?)))" if progress else "q.watermark<?")
    boundary_values = [scope['context_watermark']]
    if progress:
        boundary_values.append(json.dumps(scope['admitted_source_ids']))
    return (" AND q.owner_scope=? AND q.endpoint_id=? AND q.bot_identity=? "
            "AND CAST(json_extract(q.payload_json,'$.group_id') AS TEXT)=? AND " + boundary + " "
            "AND COALESCE(json_extract(q.payload_json,'$.recalled'),0)!=1 "
            "AND q.handle_id NOT IN (SELECT value FROM json_each(?))",
            [scope['owner_scope'], scope['endpoint_id'], scope['bot_identity'], scope['group'],
             *boundary_values, json.dumps(scope['unadopted_source_ids'] if progress else scope['excluded_source_ids'])])


def progress_receipts(connection, owner_scope, *, endpoint_id=None, group_id=None,
                      bot_identity=None, conversation_id=None, after=None, limit=100, history_scope=None):
    """Read observed progress through existing inbox ownership, including legacy rows."""
    columns = {r[1] for r in connection.execute('PRAGMA table_info(qq_runtime_feedback)')}
    if not columns:
        return []
    # This owner's read snapshot can prove the join empty before traversing
    # unrelated inbox history. Visible rows still take every original check.
    if connection.execute("SELECT 1 FROM qq_runtime_feedback "
            "WHERE status IN ('APPLIED','PARTIALLY_APPLIED') LIMIT 1").fetchone() is None:
        return []
    receipt = 'f.receipt_json' if 'receipt_json' in columns else "'{}'"
    recorded = 'COALESCE(f.updated_at,f.created_at)' if 'updated_at' in columns else 'f.created_at'
    where = ["q.owner_scope=?", "f.status IN ('APPLIED','PARTIALLY_APPLIED')"]
    values = [owner_scope]
    if 'emission_key' in columns:
        where.append('(f.emission_key IS NULL OR (f.owner_scope=q.owner_scope AND o.owner_scope=q.owner_scope))')
    for field,value in [('q.endpoint_id',endpoint_id),
                        ("CAST(json_extract(q.payload_json,'$.group_id') AS TEXT)",group_id),
                        ('q.bot_identity',bot_identity),('o.conversation_id',conversation_id)]:
        if value is not None:
            where.append(field+'=?'); values.append(str(value))
    if after is not None:
        where.append(recorded+'>=?');values.append(after)
    scope_sql, scope_values = history_scope_predicate(history_scope, progress=True)
    rows = connection.execute('SELECT f.*, '+receipt+' observed_result_json, '+recorded+' recorded_at '
        'FROM qq_runtime_feedback f JOIN qq_inbox q ON q.handle_id=f.handle_id '
        'LEFT JOIN operations o ON o.handle_id=q.handle_id AND o.owner_scope=q.owner_scope WHERE '
        +' AND '.join(where)+scope_sql+' ORDER BY '+recorded+' DESC,f.feedback_id DESC LIMIT ?',
        (*values,*scope_values,limit)).fetchall()
    observed=[]
    for source in reversed(rows):
        row=dict(source)
        try:
            result=json.loads(row['observed_result_json'] or '{}')
            if row.get('emission_key'):
                visible=visible_delivery_text(result,row['status'])
            else:
                visible=row['message_text'] if row['status']=='APPLIED' else None
        except (ValueError,TypeError):
            continue
        if visible:
            observed.append({**row,'visible_text':visible,'observed_result':result,
                             'message_ids':provider_message_ids(row['provider_message_id'])})
    return observed



def project_visible_reply(text, status, *, limit=None):
    """Describe an excerpt of receipt-confirmed visible text, not a send failure."""
    projected = text if limit is None else text[:limit]
    return {'text': projected, 'delivery_status': status,
            'context_projection': {'source_visible_characters': len(text),
                'projected_text_characters': len(projected),
                'projected_text_truncated': len(projected) < len(text)}}


def indexed_reply_projections(messages, records):
    """Keep existing string lists while associating receipt/excerpt metadata."""
    indices = {text: index for index, text in enumerate(messages)}
    return [{'message_index': indices[record['text']],
             **{key: record[key] for key in ('source_handle_id', 'emission_id',
                 'delivery_status', 'context_projection') if key in record}}
            for record in records if record.get('text') in indices
            and 'context_projection' in record]


def without_redundant_bot_echoes(context):
    """Omit only fully source-covered duplicate bot lists from a prompt copy."""
    messages = context.get('recent_agent_messages')
    projections = context.get('recent_agent_message_projections')
    timeline = context.get('conversation_timeline')
    if not (isinstance(messages, list) and messages and isinstance(projections, list)
            and projections and isinstance(timeline, list)):
        return context
    covered = set()
    for projection in projections:
        if not isinstance(projection, dict):
            return context
        index = projection.get('message_index')
        if (type(index) is not int or not 0 <= index < len(messages)
                or not isinstance(messages[index], str)
                or not isinstance(projection.get('source_handle_id'), str)
                or not projection['source_handle_id']):
            return context
        metadata = {k: v for k, v in projection.items() if k != 'message_index'}
        if not any(isinstance(item, dict) and item.get('speaker') == 'bot'
                   and item.get('text') == messages[index]
                   and all(k in item and item[k] == v for k, v in metadata.items())
                   for item in timeline):
            return context
        covered.add(index)
    if covered != set(range(len(messages))):
        return context
    return {k: v for k, v in context.items()
            if k not in {'recent_agent_messages', 'recent_agent_message_projections'}}
