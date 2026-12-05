"""Verify a provider reference against its original QQ conversation."""


def _identifier(value):
    return str(value) if type(value) in (str, int) and str(value) else None


def matches_get_msg(message, reference, *, bot_identity, group_id, private_user_id):
    """No absent field or account self_id can supply a private peer identity.

    NapCat get_msg user_id/sender.user_id describe the author. A bot-authored
    private result has no recipient field, so it needs an existing local
    conversation proof rather than this provider-only fallback.
    """
    if not isinstance(message, dict) or _identifier(message.get('message_id')) != _identifier(reference):
        return False
    if _identifier(reference) is None:
        return False
    bot = str(bot_identity)
    if 'self_id' in message and _identifier(message['self_id']) != bot:
        return False
    sender = message.get('sender')
    author = _identifier(message.get('user_id'))
    sender_author = _identifier(sender.get('user_id')) if isinstance(sender, dict) else None
    if author is not None and sender_author is not None and author != sender_author:
        return False
    group = str(group_id or '')
    if group:
        return message.get('message_type') == 'group' and _identifier(message.get('group_id')) == group
    if message.get('message_type') != 'private':
        return False
    peer = str(private_user_id or '')
    return bool(peer and peer != bot and (author or sender_author) == peer)
