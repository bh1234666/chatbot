"""Small factual feedback at a model boundary; no scheduler or stop policy."""
import json
import math
if __package__:
    from .tool_repair_feedback import collect as collect_repair_notes
else:
    from tool_repair_feedback import collect as collect_repair_notes

VERSION = 'native009.workflow-feedback.v2'

INSTRUCTION = (
    'For implementation or optimization work, establish an executable baseline '
    'early and use measured results to choose the next change. Keep speculative '
    'planning proportional to the next concrete action; do not spend a large '
    'generation designing an entire untested solution. Preserve a working candidate '
    'before experiments, compare meaningful alternatives and varied opponents or '
    'inputs where relevant, and distinguish correctness checks from quality scores. '
    'A higher score against one weak baseline is not evidence of general strength. '
    'Use existing evidence for unchanged artifacts rather than rereading or rerunning '
    'only for presentation. The response cost below is an observation, not a token, '
    'time or iteration limit. Choose the next useful step using the actual objective '
    'and current clock. If blocked, explain the concrete issue and alternatives. '
    'For workspace.write, use the actual schema: creating an absent file requires '
    'expected_absent=true; changing an existing file requires its observed sha256 '
    'in expected_sha256. Use a fresh idempotency_key for a changed request, and '
    'reuse a key only for an identical retry. Never invent hashes, use placeholder '
    'paths/keys, overwrite a concurrent edit or relax CAS to make a call pass. '
    'For a repair, compare the actual failed arguments with the required argument '
    'edits below before submitting; changing only a key cannot add a missing field. '
    'In a stopped batch, skipped calls did not run. Replan their contribution after '
    'repairing the blocker; do not count them as checks or blindly replay the entire '
    'batch. Recovered failures are historical and do not by themselves require new work. '
    'For expensive experiments, use the observed execution durations to plan a '
    'meaningful next comparison. Prefer resumable scripts that save intermediate '
    'results and return after a useful comparison group, so you can inspect results, '
    'the clock and new input before choosing the next group. Choose the group by '
    'the scientific question and observed cost, not a fixed iteration allowance. '
    'When trials are independent and the actual resource policy and current load '
    'allow it, run them in parallel instead of a long serial sweep. Choose concurrency '
    'from measured resources, not a fixed worker count. Preserve each trial seed and '
    'deterministic aggregation order. A low CPU/wall ratio is an observation, not '
    'evidence that more cores are free or that permission was granted. '
    'Do not lower a timeout to kill work or introduce a hard task deadline. '
    'Repeated identical deterministic trajectories add no independent quality '
    'evidence; vary the inputs or opponent behavior when relevant, while preserving '
    'all user-required correctness checks. A script snapshot below identifies that '
    'script version only, not every imported dependency or a successful test suite.')


def latest_tool_call_ids(messages):
    for message in reversed(messages or []):
        if message.get('role') == 'assistant':
            return {c['id'] for c in message.get('tool_calls') or [] if isinstance(c,dict) and c.get('id')}
    return set()


def execution_observation(fact):
    if fact.get('tool_id') not in {'python.execute','process.run','compile.c','compile.cpp'}:
        return None
    if fact.get('status') == 'skipped' or fact.get('side_effect_state') != 'RECEIPT_PRESENT':
        return None
    receipts = [r for r in fact.get('receipts') or [] if isinstance(r,dict)]
    durations = [r['duration_ms'] for r in receipts if type(r.get('duration_ms')) in (int,float)
        and math.isfinite(r['duration_ms']) and r['duration_ms']>=0]
    value = {k:fact[k] for k in ('attempt_id','tool_id','status') if k in fact}
    value['process_receipt_wall_seconds'] = round(max(durations)/1000,3) if durations else None
    measured = next((r for r in receipts if durations and r.get('duration_ms')==max(durations)),None)
    if measured is not None:
        usage = measured.get('usage') or {}
        if isinstance(usage,dict):
            for source,target,scale in [('job_user_time_100ns','process_cpu_user_seconds',1e7),
                    ('job_kernel_time_100ns','process_cpu_kernel_seconds',1e7),
                    ('peak_job_memory_bytes','peak_job_memory_bytes',1),
                    ('total_processes','observed_processes_lower_bound',1)]:
                number=usage.get(source)
                if type(number) in (int,float) and math.isfinite(number) and number>=0:
                    value[target]=round(number/scale,3) if scale!=1 else number
            wall=value['process_receipt_wall_seconds']
            if wall and 'process_cpu_user_seconds' in value:
                value['cpu_user_to_wall_ratio']=round(value['process_cpu_user_seconds']/wall,3)
    value['exit_codes'] = sorted({r['exit_code'] for r in receipts if type(r.get('exit_code')) is int})
    value['scripts'] = list(dict.fromkeys(r['script'] for r in receipts if isinstance(r.get('script'),str)))
    value['script_snapshots'] = [{k:r[k] for k in ('kind','path','sha256') if k in r}
        for r in fact.get('snapshot_refs') or [] if isinstance(r,dict)
        and r.get('kind') in {'project_before','project_after'} and r.get('path') in value['scripts']]
    return value


def summarize(facts, responses, latest, *, latest_call_ids=None):
    counts = {}
    failures = []
    writes = {}
    executions = []
    latest_batch = []
    recovered_count = 0
    skipped_count = 0
    for fact in facts:
        key = str(fact.get('tool_id') or 'unknown')
        counts.setdefault(key, {})
        status = str(fact.get('status') or 'unknown')
        counts[key][status] = counts[key].get(status, 0) + 1
        if status=='skipped':
            skipped_count += 1
        if status=='failed' and fact.get('recovered'):
            recovered_count += 1
        if status=='failed' and not fact.get('recovered'):
            failures.append({k: fact.get(k) for k in
                ('attempt_id', 'tool_id', 'error_code', 'recovered') if fact.get(k) is not None})
        if fact.get('call_id') in (latest_call_ids or set()):
            latest_batch.append({k:fact.get(k) for k in ('call_id','attempt_id','tool_id','status','error_code')})
        execution = execution_observation(fact)
        if execution is not None:
            executions.append(execution)
        if key == 'workspace.write' and status == 'ok':
            for receipt in fact.get('receipts') or []:
                if receipt.get('path') and receipt.get('sha256'):
                    writes[receipt['path']] = receipt['sha256']
    # Byte bounds apply to observation size, never the task's iterations or work.
    selected, used = [], 0
    for item in reversed(executions):
        size=len(json.dumps(item,ensure_ascii=False).encode())
        if used+size<=6000:
            selected.append(item);used+=size
    selected.reverse()
    return {'version':VERSION,'main_model_responses': responses['count'],
        'main_model_wall_seconds': round((responses['latency_ms'] or 0) / 1000, 3),
        'main_model_output_tokens': responses['output_tokens'] or 0,
        'latest_main_response': latest, 'tool_outcomes': counts,
        'recent_failed_attempts': failures[-4:],
        'unrecovered_failed_attempt_count':len(failures),
        'recovered_failed_attempt_count':recovered_count,
        'recorded_not_dispatched_attempt_count':skipped_count,
        'latest_batch_outcomes':latest_batch,
        'recent_executions':selected,
        'execution_observations_omitted':len(executions)-len(selected),
        'longest_recorded_process_seconds':max((e['process_receipt_wall_seconds'] for e in executions
            if e['process_receipt_wall_seconds'] is not None),default=None),
        'latest_written_versions': [{'path':p, 'sha256':h} for p,h in list(writes.items())[-4:]],
        'workspace_write_checklist':{
            'create':'path + intended content + idempotency_key + expected_absent=true',
            'replace_or_delete':'path + intended content/delete + idempotency_key + observed expected_sha256; omit expected_absent',
            'resume_artifact_only':'Use the original native recovery instruction: path + original idempotency_key + resume_artifact=true, without content/CAS.',
            'not_a_tool_call':'This is a checklist, not extra tool arguments or permission to overwrite.'},
        'evidence_note': ('Counts describe recorded attempts, not acceptance or proof of competitive quality. '
            'An unrecovered record is not by itself an open user obligation; original completion owners decide that. '
            'Apply repair guidance only if that contribution is still needed.'),
        'instruction': INSTRUCTION}


def observation(tx, handle, owner, *, messages=None):
    row = tx.execute("SELECT json_extract(checkpoint_json,'$.completed_tools') FROM runtime_checkpoints "
        'WHERE handle_id=? AND owner_scope=?', (handle, owner)).fetchone()
    if row is None:
        return summarize([],{'count':0,'latency_ms':0,'output_tokens':0},None)
    facts = json.loads(row[0] or '[]')
    # Exclude advisory reviews and other helper calls from main-worker costs.
    where = "correlation_id=? AND event_type='model.responded' AND json_type(payload_json,'$.iteration')='integer'"
    totals = tx.execute("SELECT count(*) AS count, sum(json_extract(payload_json,'$.latency_ms')) AS latency_ms, "
        "sum(json_extract(payload_json,'$.usage.completion_tokens')) AS output_tokens FROM domain_events WHERE "
        + where, (handle,)).fetchone()
    row = tx.execute("SELECT json_extract(payload_json,'$.iteration') AS iteration, "
        "json_extract(payload_json,'$.latency_ms') AS latency_ms, "
        "json_extract(payload_json,'$.usage.completion_tokens') AS output_tokens, "
        "json_extract(payload_json,'$.tool_call_count') AS tool_call_count "
        'FROM domain_events WHERE ' + where + ' ORDER BY rowid DESC LIMIT 1', (handle,)).fetchone()
    value = summarize(facts, dict(totals), dict(row) if row else None,
        latest_call_ids=latest_tool_call_ids(messages))
    value['workspace_repair_guidance'] = collect_repair_notes(tx,handle,owner,facts)
    return value
