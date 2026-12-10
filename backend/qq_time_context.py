"""Explicit wall clocks shared by QQ participation and response preparation."""
from datetime import datetime, timedelta, timezone


CHINA_TIME = timezone(timedelta(hours=8))
INSTRUCTION = (
    'Use current_time_asia_shanghai for the present China local wall clock. '
    'Timestamps ending in Z or +00:00 are UTC, not China local time; '
    'do not read their hour as the local time of day. '
    'Message sent_at/sent_at_local and current_message_time_asia_shanghai use the QQ provider clock; '
    'received_at and delivery_recorded_at record local observation. '
    'Compare local observation timestamps for observed conversation order, '
    'not a provider timestamp against a local receipt. '
    'Local observation order does not establish when a remote participant saw a message. '
    'For the current speaker, today and tomorrow refer to the local date of '
    'current_message_time_asia_shanghai, including for a delayed or replayed message. '
    'If a day-specific archive lookup is useful, anchor calendar_day to that message, '
    'not the processing clock. Old quotations use their own original message dates. '
    'When the provider timestamp is missing, do not assume the processing date is the speaker date. '
    'Do not mention this metadata or invent a time when it is absent.'
)


def provider_time_asia_shanghai(sent_at):
    try:
        return datetime.fromtimestamp(float(sent_at), timezone.utc).astimezone(CHINA_TIME).isoformat()
    except (TypeError, ValueError, OverflowError, OSError):
        return None


def build_time_context(sent_at=None, *, now=None):
    clock_utc = datetime.now(timezone.utc) if now is None else now.astimezone(timezone.utc)
    return {
        'current_time_utc': clock_utc.isoformat().replace('+00:00', 'Z'),
        'current_time_asia_shanghai': clock_utc.astimezone(CHINA_TIME).isoformat(),
        'current_message_time_asia_shanghai': provider_time_asia_shanghai(sent_at),
        'instruction': INSTRUCTION,
    }


def explicit_calendar_day(quote, source_time, message_time):
    """Compare one unambiguous calendar mention, never infer a task or deadline."""
    import re
    if not isinstance(quote,str) or not isinstance(message_time,str):
        return None
    token = r'[零〇一二三四五六七八九十0-9]+'
    dates = list(re.finditer(r'(?:(?P<y>'+token+r')年)?(?P<m>'+token+r')月(?P<d>'+token+r')[日号]',quote))
    if len(dates)!=1:
        return None
    digits='零一二三四五六七八九'
    def number(s):
        if s.isascii() and s.isdecimal():return int(s)
        if '十' in s:
            a,b=s.split('十')
            return (digits.index(a) if a else 1)*10+(digits.index(b) if b else 0)
        return int(''.join(str(digits.index(c)) for c in s.replace('〇','零')))
    m=dates[0]
    try:
        now=datetime.fromisoformat(message_time)
        if now.tzinfo is None:return None
        today=now.astimezone(CHINA_TIME).date()
        said=datetime.fromtimestamp(float(source_time),CHINA_TIME).date()
        # Unqualified cross-year dates and relative years need interpretation by R2.
        if not m['y'] and (said.year!=today.year or re.search(r'(明年|去年|前年|后年)',quote)):return None
        day=today.replace(year=number(m['y']) if m['y'] else said.year,month=number(m['m']),day=number(m['d']))
        if not m['y'] and day<said:return None
        return {'source_span':m.group(),'calendar_date':day.isoformat(),
                'relative_to_message':'today' if day==today else 'future' if day>today else 'past'}
    except (ValueError,TypeError,OverflowError,OSError):return None

def calendar_candidate_span(text, source_time, target):
    """Return a literal date mention, not an inferred appointment or reminder."""
    import re
    from datetime import date
    try:
        ref = date.fromisoformat(target)
        said = datetime.fromtimestamp(float(source_time), CHINA_TIME).date()
    except (ValueError, TypeError, OSError, OverflowError):
        return None
    if said > ref:
        return None
    # Explicit ISO dates are common in copied notices. Match the entire
    # token, not a date-shaped prefix of an inventory code or timestamp.
    for token in re.finditer(r'(?<![A-Za-z0-9_-])[0-9]{4}-[0-9]{2}-[0-9]{2}(?![A-Za-z0-9_-])', text):
        if token.group() == ref.isoformat():
            return token.group()
    day, month = ref.day, ref.month
    def forms(n):
        digits = '零一二三四五六七八九'
        han = digits[n] if n < 10 else (digits[n//10] if n >= 20 else '')+'十'+(digits[n%10] if n%10 else '')
        return '(?:'+('0?' if n < 10 else '')+str(n)+'|'+han+')'
    # Match a whole date token. Never turn a different month or year into a bare day.
    numeral = '0-9零〇一二三四五六七八九十'
    pattern = (r'(?<!['+numeral+r'年月上下])(?:(?:(?P<year>['+numeral+r']+)年)?(?P<month>['+numeral+
               r']+)月|(?P<rel>下下个月|下下月|上上个月|上上月|下个月|下月|本月|这个月|上个月|上月|每个月|每月))?'+forms(day)+'[日号]')
    for m in re.finditer(pattern,text):
        if m.start() and text[m.start()-1] in '年月':
            continue
        # In an unqualified “N号线/桌/楼/房/柜/窗口”, 号 labels a
        # numbered object rather than a calendar day. Do not suppress
        # explicit month/day phrases or separate words after punctuation.
        if not (m['month'] or m['rel']) and m.group().endswith('号') and text.startswith(
                ('线','桌','楼','房','柜','窗口'), m.end()):
            continue
        if m['month']:
            if not re.fullmatch(forms(month),m['month']): continue
            y = m['year']
            if y is None and (said.year != ref.year or text[max(0,m.start()-2):m.start()] in ('明年','去年','前年','后年')):continue
            if y is not None and y != str(ref.year) and y.replace('零','〇') != ''.join('〇一二三四五六七八九'[int(c)] for c in str(ref.year)):continue
        elif m['rel'] not in ('每个月','每月'):
            diff = (ref.year-said.year)*12+ref.month-said.month
            offset = {'下下个月':2,'下下月':2,'下个月':1,'下月':1,'上上个月':-2,'上上月':-2,'上个月':-1,'上月':-1}.get(m['rel'], 0)
            if diff != offset:continue
        return m.group()
    # Anchor deictic days to the original message, including across months/years.
    # This only selects a passage; a cancellation mentioning tomorrow is also a hit.
    shift = (ref - said).days
    offsets = {'今天':0, '明天':1, '后天':2, '大后天':3}
    for token in re.finditer(r'(?<![大前后])(?:大后天|后天|明天|今天)', text):
        if offsets[token.group()] == shift:
            return token.group()
    return None
