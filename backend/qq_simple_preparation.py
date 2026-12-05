"""Conservative optional first-pass routing inside the original R2 owner."""
import json

INSTRUCTION = (
    '按当前决定的实际难度分配思考。可以直接调用列出的工具，或按原契约给出任何参与决策；'
    '不因精简通道而倾向回复、沉默或缩小任务。工具参数完整，说明可能精简。'
    '需要完整说明或更强思考时返回{"preparation_route":"deliberate","reasoning_strength":"high"}，'
    '极复杂可选max，仅恢复完整说明可省略reasoning_strength；当前工具结果和全部来源会保留。'
    'self_quotes只引用self_quote_fragments或可见SELF原文；没有可引用原句则为空，不引用发送状态说明。'
    '准备阶段不预写最终答案；原R3继续充分思考、查证和润色。'
)


def eligible(messages, handle_id, snapshot):
    # Do not add a speculative model call before the original preparation.
    # Experiments did not establish a stable speed/quality improvement.
    # In particular, no phrase/topic whitelist selects reasoning strength.
    return False


UPGRADE_INSTRUCTION = (
    'Use the full source context, persona and original tools to decide participation and routing. '
    'Read the exchange from the Persona perspective: what matters to this person now, whom they are speaking with, and whether they have an independent reason to join. Capability and helpfulness alone do not create an invitation. Natural silence, agreement, disagreement, humor and serious work remain contextual choices, not quotas. Do not prewrite a joke or assistant-style answer to justify a route. '
    'This first preparation may run without hidden reasoning; do not solve the whole user task '
    'or draft the final answer merely to decide its route. If the evidence already settles the '
    'decision, return the original decision JSON directly. Never use phrase matching or short '
    'message length as evidence of simplicity. Missing references, media, relevant history or '
    'unfinished commitments are uncertainty, not evidence of silence or permission to skip work. '
    'Read missing evidence with the available tools, or request stronger reasoning by returning '
    '{"preparation_route":"deliberate","reasoning_strength":"high"}; use max when necessary. '
    'Escalation continues this same preparation with all original context, schemas and completed '
    'tool results. It does not accept an answer or repeat successful tools. REPLY is not a claim '
    'that the task is simple: the original execution and final response retain their tools and '
    'verification duties. SILENT, REPLY and REPEAT_PLUS_ONE remain model decisions.'
)


def compact_tools(schemas):
    from copy import deepcopy
    result = deepcopy(schemas)
    for item in result:
        function = item.get('function', {})
        description = function.get('description')
        if isinstance(description, str):
            function['description'] = description.split('\n\n', 1)[0]
    return result


def requested_upgrade(response):
    if response.get('tool_calls'):
        return False
    try:
        return json.loads(response.get('content') or '').get('preparation_route') == 'deliberate'
    except (ValueError, TypeError, AttributeError):
        return False


def direct_response(response, handle_id=None):
    # Provisional transport only. Original format, source, tool and owner checks
    # still determine whether a response can be used or an action executed.
    if requested_upgrade(response):
        return None
    if response.get('tool_calls'):
        return response
    if response.get('finish_reason') not in {None, 'stop'}:
        return None
    try:
        decision = json.loads(response.get('content') or '')
        if not isinstance(decision, dict) or decision.get('action') not in {'REPLY', 'SILENT', 'REPEAT_PLUS_ONE'}:
            return None
        decision.pop('preparation_route', None)
        return {**response, 'content': json.dumps(decision, ensure_ascii=False)}
    except (ValueError, TypeError, AttributeError):
        return None


def upgrade_options(response, original):
    """Escalation changes effort only, preserving configured model and limits."""
    options = dict(original or {})
    if options.get('thinking') == 'disabled':
        options['thinking'] = 'low'
    try:
        proposal = json.loads(response.get('content') or '')
        strength = proposal.get('reasoning_strength') if isinstance(proposal, dict) else None
        if proposal.get('preparation_route') == 'deliberate' and strength in {'high', 'max'}:
            if options.get('thinking') != 'max':
                options['thinking'] = strength
    except (ValueError, TypeError, AttributeError):
        pass
    return options
