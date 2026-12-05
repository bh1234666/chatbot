"""Shared content-only handoff; its points are data, never final QQ wording."""
from collections.abc import Mapping
import re


SCHEMA = 'qq.prepared-content.v1'
_ARTIFACT_REF = re.compile(r'artifact:[A-Za-z0-9][A-Za-z0-9_.-]{0,199}\Z')


def valid_artifact_refs(refs) -> bool:
    """Only syntax belongs here; the existing Artifact owner verifies each selected ref."""
    return (type(refs) is list and len(refs) <= 16
            and all(type(ref) is str and _ARTIFACT_REF.fullmatch(ref) is not None for ref in refs)
            and len(set(refs)) == len(refs))


def validate_plan(plan) -> bool:
    """Validate the private content_plan shape without interpreting its prose."""
    return (isinstance(plan, Mapping) and set(plan) in (
                {'intent', 'points'}, {'intent', 'points', 'artifact_refs'})
            and type(plan['intent']) is str and bool(plan['intent'].strip())
            and type(plan['points']) is list and bool(plan['points'])
            and all(type(point) is str and bool(point.strip()) for point in plan['points'])
            and ('artifact_refs' not in plan or valid_artifact_refs(plan['artifact_refs'])))


def canonical_text(plan) -> str:
    """Stable semantic text for legacy evidence/hash owners; not a send shortcut.

    Keep exact point bytes, including code indentation and line endings. R3
    produces the participant-facing wording from this complete semantic input.
    """
    if not validate_plan(plan):
        raise ValueError('Invalid QQ prepared content plan')
    return '\n'.join(plan['points'])
