"""Separate OneBot private-session origin from the reply conversation."""
from copy import deepcopy


def project_inbound(payload):
    result = deepcopy(payload)
    # Reserved projection field is derived solely from the authenticated event.
    result.pop('private_origin_group_id', None)
    if result.get('message_type') == 'private':
        origin = result.pop('group_id', None)
        if result.get('sub_type') == 'group' and type(origin) in (str, int):
            value = str(origin)
            if value.isascii() and value.isdigit() and 0 < int(value) and len(value) <= 32:
                result['private_origin_group_id'] = value
    return result


def private_origin(payload):
    if payload.get('message_type') != 'private' or payload.get('sub_type') != 'group':
        return None
    value = payload.get('private_origin_group_id')
    return value if isinstance(value, str) and value.isascii() and value.isdigit() and 0 < int(value) and len(value) <= 32 else None
