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
    'Interpret relative phrases against the relevant timestamp. '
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
