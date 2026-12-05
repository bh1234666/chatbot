"""Parse patrol output, with narrow recovery of quotes inside its reason string."""
import json
import re
from dataclasses import dataclass

from .participation_prompt_parts import PARTICIPATION_CHECK, RECIPIENT_BOUNDARY, decision_instruction


def participation_check_error(decision, proposal, current_text=None, native_self_invite=False):
    value = decision.get('participation_check')
    if (type(value) is not dict or set(value) != {'exchange_without_self', 'exchange', 'contribution', 'anchor', 'reason'}
            or type(value.get('exchange_without_self')) is not str
            or value['exchange_without_self'] not in {'self', 'open_group', 'other_exchange', 'uncertain'}
            or type(value.get('exchange')) is not str
            or value['exchange'] not in {'self', 'open_group', 'other_exchange', 'uncertain'}
            or type(value.get('contribution')) is not str
            or value['contribution'] not in {'answer_invitation', 'join_open_topic', 'necessary_correction', 'unsolicited_comment', 'repeat_boundary'}
            or type(value.get('anchor')) is not str
            or type(value.get('reason')) is not str or not value['reason'].strip()):
        return 'Ordinary REPLY requires participation_check exchange_without_self/exchange/contribution/anchor/reason; determine the exchange among other participants before considering SELF interest.'
    if current_text is not None and ((str(current_text).strip() and not value['anchor']) or value['anchor'] not in str(current_text)):
        return 'participation_check.anchor must be an actual continuous excerpt of the current message.'
    exchange, contribution = value['exchange'], value['contribution']
    if not native_self_invite and value['exchange_without_self'] == 'other_exchange' and exchange in {'self', 'open_group'}:
        return 'SELF prior asides cannot turn an independently continuing third-party exchange into an invitation or open group topic. Reconsider SILENT, not the same reaction under another label.'
    if contribution in {'unsolicited_comment', 'repeat_boundary'}:
        return 'An unsolicited aside or repeated boundary is not a reply obligation. Reconsider SILENT; do not relabel the same intent to pass validation.'
    if exchange in {'other_exchange', 'uncertain'} and contribution != 'necessary_correction':
        return 'Another exchange or uncertain ownership does not warrant this contribution. Reconsider SILENT without inventing an invitation.'
    if contribution == 'answer_invitation' and exchange != 'self':
        return 'answer_invitation requires evidence that this message actually invites SELF.'
    if contribution == 'join_open_topic' and exchange != 'open_group':
        return 'join_open_topic requires an open group exchange, not merely a publicly visible third-party operation.'
    for act in (proposal or {}).get('acts', []):
        role = act.get('participation_role', {})
        if exchange == 'self' and (role.get('incoming_addressee') != 'self' or role.get('self_position') != 'addressee'):
            return 'participation_check self exchange must agree with the act recipient; voluntary interest does not prove invitation.'
        if exchange != 'self' and role.get('self_position') == 'addressee':
            return 'An act cannot claim SELF as addressee while participation_check identifies a different or uncertain exchange.'
    return None



def decision_contract_error(decision, *, communication_message, require_reply_handoff=False, visible_self_fragments=None, current_authored_text=None, execution_admission=True, require_participation_check=False, native_self_invite=False):
    """Reject routing ambiguity; preserve historical non-authoritative metadata."""
    if type(decision) is not dict or decision.get('action') not in ('REPLY','SILENT','REPEAT_PLUS_ONE'):
        return 'Decision must contain a supported action.'
    if 'participation_basis' in decision:
        basis = decision['participation_basis']
        if (type(basis) is not dict or set(basis) != {'self_quotes', 'current_quote', 'content_relation'}
                or type(basis['self_quotes']) is not list or type(basis['current_quote']) is not str
                or basis['content_relation'] not in ('adds_or_updates_information', 'restates_information', 'uncertain')):
            return 'participation_basis must separate source-backed information from the original action.'
        if current_authored_text is not None:
            text = str(current_authored_text)
            if (text.strip() and not basis['current_quote']) or basis['current_quote'] not in text:
                return 'participation_basis current_quote must be an actual current-text excerpt.'
        for quote in basis['self_quotes']:
            if (type(quote) is not dict or set(quote) != {'source_handle_id', 'quote'}
                    or any(type(value) is not str or not value.strip() for value in quote.values())):
                return 'participation_basis SELF quotes must contain a source and excerpt.'
            if visible_self_fragments is not None:
                fragments = visible_self_fragments.get(quote['source_handle_id'])
                if fragments is None:
                    return 'participation_basis may reference only currently visible SELF sources.'
                if not any(quote['quote'] in fragment for fragment in fragments):
                    return 'participation_basis SELF quote must occur within one referenced visible fragment.'
    if 'mode' in decision:
        return 'mode is an authoritative task field and belongs only inside top-level execution_request.'
    execution = 'execution_request' in decision
    communication = 'communication' in decision
    if execution and communication:
        return 'execution_request and communication are mutually exclusive top-level fields.'
    if decision['action'] != 'REPLY':
        if execution or communication:
            return 'SILENT and REPEAT_PLUS_ONE cannot propose task admission or communication routing.'
        return None
    if execution:
        if not execution_admission:
            return 'This source has no native task admission: omit execution_request and use an ordinary REPLY handoff with the available execution tools.'
        value=decision['execution_request']
        if (type(value) is not dict or set(value)!={'mode'} or type(value.get('mode')) is not str
                or value['mode'] not in {'TASK','GOAL'}):
            return 'execution_request must be exactly one top-level mode TASK or GOAL.'
        if communication_message:
            return 'An original task communication message cannot also admit a new task.'
    if communication:
        from .communication import valid_proposal
        if not valid_proposal(decision['communication']):
            return 'communication must use its original kind/intent/control schema; mode is not a communication field.'
        if not communication_message:
            return 'A new work/reply decision has no communication route; use only the applicable top-level field.'
    elif communication_message:
        return 'An original task communication REPLY must include communication.'
    if require_participation_check and requires_communication_plan(decision):
        error = participation_check_error(decision, None, current_authored_text, native_self_invite)
        if error:
            return error
    if require_reply_handoff and requires_communication_plan(decision):
        # Resolve whether to speak before repairing a handoff for an unwanted
        # reply. Otherwise malformed role/target fields consume the final slot
        # and keep the model committed to its earlier REPLY decision.
        from .r2_handoff import parse_proposal
        try:
            proposal = parse_proposal(decision.get('handoff'))
        except (ValueError, TypeError) as exc:
            return 'A new ordinary REPLY needs a valid handoff from the supplied owner catalog. ' + str(exc)
        if any('participation_role' not in act for act in proposal['acts']):
            return 'Each new ordinary reply act needs participation_role: resolve the incoming addressee separately from SELF participation. SILENT remains available if the proposed reply only substitutes SELF for somebody else.'
        if any('communicative_intent' not in act for act in proposal['acts']):
            return 'Each ordinary reply act needs its selected communicative_intent, not only a broad kind.'
        if require_participation_check:
            return participation_check_error(decision, proposal, current_authored_text, native_self_invite)
    return None


def requires_communication_plan(decision):
    """New ordinary replies render a plan; original task routes keep their owner."""
    route = decision.get('communication') if isinstance(decision, dict) else None
    return (isinstance(decision, dict) and decision.get('action') == 'REPLY'
            and 'execution_request' not in decision
            and (route is None or (isinstance(route, dict) and route.get('kind') == 'STANDALONE_REPLY')))


@dataclass(frozen=True)
class PatrolOutcome:
    """The current call's proposal, never a prior handle's stored decision."""
    action: str
    quote_current_message: bool = False
    adopt_source_ids: tuple[str, ...] = ()
    handoff_ref: str | None = None
    communication: dict | None = None
    execution_request: dict | None = None

    def __bool__(self):
        return self.action in {"REPLY", "REPEAT_PLUS_ONE"}


_REASON_ONLY = re.compile(
    r'\s*\{\s*"action"\s*:\s*"(REPLY|SILENT|REPEAT_PLUS_ONE)"\s*,\s*'
    r'"reason"\s*:\s*"(.*)"\s*,\s*"quote_current_message"\s*:\s*(true|false)\s*\}\s*',
    re.DOTALL,
)


def parse_patrol_decision(content, *, finish_reason=None):
    text = str(content or "")
    try:
        return json.loads(text), None
    except json.JSONDecodeError:
        # Complete fixed framing is essential. Never recover an action from
        # a fragment, prose, incomplete response, or an ambiguous extra field.
        match = _REASON_ONLY.fullmatch(text) if finish_reason == "stop" and len(text)<=16000 else None
        if match is None:
            raise
        action, raw_reason, quote = match.groups()
        if re.search(r'"\s*:', raw_reason):
            raise
        escaped, cursor, repaired = [], 0, False
        while cursor < len(raw_reason):
            char = raw_reason[cursor]
            if char == "\\":
                # Keep original escapes intact; json.loads below validates
                # them. Do not turn an invalid escape into new literal wording.
                escaped.append(raw_reason[cursor:cursor+2])
                cursor += 2
                continue
            if char == '"':
                escaped.append('\\"')
                repaired = True
            else:
                escaped.append(char)
            cursor += 1
        if not repaired:
            raise
        reason = json.loads('"'+"".join(escaped)+'"')
        return {"action":action,"reason":reason,"quote_current_message":quote=="true"}, "reason_string_quotes"


_MENTION_LIKE_TEXT = re.compile(r'\[(?:提及|mention)\s*QQ\s*[:：][^\]]*\]|@[^\s@]+', re.IGNORECASE)
_ACT_LEVEL_FIELDS = frozenset({'participation_role', 'target_source_ids', 'act_target_source_ids',
                               'communicative_intent', 'response_extent', 'act', 'acts', 'kind', 'intent'})
_EXCERPT_INSTRUCTION = (
    'Copy one contiguous span verbatim from the named source, preserving its spaces and line breaks; '
    'do not paraphrase, insert ellipses or join separate fragments. Literal @ and ellipses already in '
    'that span are valid. Native mention/reply attribution comes from owner source metadata, not from '
    'the spelling of a quote. Keep attribution evidence in participation_check.reason. '
    'This diagnostic does not select an action or establish an invitation.'
)


def excerpt_defect(excerpt, text):
    """Describe a literal mismatch; never infer semantics or normalize validation."""
    if type(excerpt) is not str or type(text) is not str:
        return 'not_text'
    if excerpt in text and (excerpt or not text.strip()):
        return None
    if excerpt == '':
        return 'empty'
    if any(mark in excerpt and mark not in text for mark in ('…', '...')):
        return 'ellipsis_difference'
    without_markers = _MENTION_LIKE_TEXT.sub('', excerpt).strip()
    if without_markers != excerpt.strip() and without_markers and without_markers in text:
        # A lexical resemblance cannot prove this was a native QQ mention.
        return 'mention_like_text_difference'
    compact_excerpt, compact_text = re.sub(r'\s+', '', excerpt), re.sub(r'\s+', '', text)
    if compact_excerpt and compact_excerpt in compact_text:
        return 'whitespace_difference'
    pieces = excerpt.split()
    if len(pieces) > 1 and all(piece in text for piece in pieces):
        return 'separate_pieces'
    return 'not_in_source'


def participation_repair_hint(decision, *, contract_error=None, current_authored_text=None,
                              visible_self_fragments=None):
    """Explain only the actual first rejection from the unchanged owner validator.

    No field is filled or rewritten. Route/policy errors keep their original
    feedback; a malformed optional quote must not distract from that rejection.
    """
    if type(decision) is not dict:
        return None
    if contract_error == 'Decision must contain a supported action.':
        if decision.get('action') in ('REPLY', 'SILENT', 'REPEAT_PLUS_ONE'):
            return None
        return {'field': 'action',
                'defect': 'missing_top_level_action' if 'action' not in decision else 'unsupported_top_level_action',
                'misplaced_top_level_fields': sorted(key for key in decision if key in _ACT_LEVEL_FIELDS),
                'instruction': 'Choose a supported top-level action REPLY, SILENT or REPEAT_PLUS_ONE under the current route contract. Do not copy an input index or put handoff act fields at decision top level. No action has been selected for you.'}
    basis = decision.get('participation_basis')
    check = decision.get('participation_check')
    current_fields = {
        'participation_basis current_quote must be an actual current-text excerpt.':
            ('participation_basis.current_quote', basis, 'current_quote'),
        'participation_check.anchor must be an actual continuous excerpt of the current message.':
            ('participation_check.anchor', check, 'anchor'),
    }
    selected = current_fields.get(contract_error) if type(contract_error) is str else None
    if selected is not None:
        field, container, key = selected
        if type(container) is not dict or key not in container or type(current_authored_text) is not str:
            return None
        defect = excerpt_defect(container[key], current_authored_text)
        return {'field': field, 'defect': defect, 'instruction': _EXCERPT_INSTRUCTION} if defect else None
    source_error = 'participation_basis may reference only currently visible SELF sources.'
    quote_error = 'participation_basis SELF quote must occur within one referenced visible fragment.'
    if (contract_error not in (source_error, quote_error) or type(visible_self_fragments) is not dict
            or type(basis) is not dict or type(basis.get('self_quotes')) is not list):
        return None
    for index, quote in enumerate(basis['self_quotes']):
        if (type(quote) is not dict or type(quote.get('source_handle_id')) is not str
                or type(quote.get('quote')) is not str):
            return None  # Structural errors are explained by the original validator.
        source, value = quote['source_handle_id'], quote['quote']
        fragments = visible_self_fragments.get(source)
        field = 'participation_basis.self_quotes[%d].' % index
        if fragments is None:
            if contract_error != source_error:
                return None
            return {'field': field + 'source_handle_id', 'defect': 'unknown_self_source',
                    'instruction': 'Copy a currently visible source_handle_id from self_quote_source_ids. If no relevant SELF quote is needed, use an empty self_quotes list. Do not invent a source or substitute a current act target.'}
        if type(fragments) not in (list, tuple) or any(type(fragment) is not str for fragment in fragments):
            return None
        if any(value in fragment for fragment in fragments):
            continue
        if contract_error != quote_error:
            return None
        defect = 'spans_fragments' if value and value in '\n'.join(fragments) else 'not_in_one_visible_fragment'
        return {'field': field + 'quote', 'defect': defect,
                'instruction': 'A SELF quote must occur within one visible fragment of that exact source; copying across separate fragments is not valid. ' + _EXCERPT_INSTRUCTION}
    return None
