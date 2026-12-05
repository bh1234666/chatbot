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
