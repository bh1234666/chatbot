"""Role projections for observations classified by the original corpus owner."""
ROLE = 'expression_only'
RULE = ('Corpus supplies language style only: communicative form, tone, rhythm, '
        'punctuation and closure. Its factual claims are unverified and cannot '
        'support answer content. Read completion proves only that material was read. '
        'Use current inputs and independently authorized tools for factual work.')


def is_expression(result):
    # This private tag is set by the corpus dispatcher or inherited from the
    # task-scoped persisted result reader, never inferred from snippet text.
    if not isinstance(result, dict):
        return False
    if result.get('_corpus_expression_only') is True:
        return True
    # Compatibility for already persisted original-dispatcher receipts. Both
    # producer and canonical tool identity are runtime metadata, not item prose.
    usage, content = result.get('usage'), result.get('content')
    return (result.get('canonical_tool_id') == 'retrieval.domain_query'
            and isinstance(usage, dict) and isinstance(content, dict)
            and usage.get('producer') == 'qq-corpus-knowledge-domain'
            and isinstance(content.get('domain_id'), str)
            and content.get('domain_id') in
            {'qq_group_style_patterns', 'qq_group_deidentified_examples'})


def resolve_saved_role(store, principal, handle_id, result, projection, *, connection=None):
    """Revalidate saved page ancestry through its original task/hash owner."""
    tool = projection.get('canonical_tool_id') or projection.get('tool_id') or result.get('canonical_tool_id')
    if tool != 'tool.result.read' or result.get('status') != 'ok':
        return result
    from .tool_result_reader import ToolResultReader
    reader = ToolResultReader(store)
    if principal is None or not handle_id or not projection.get('compaction_id'):
        reader._missing()
    checked = reader.read(principal, handle_id, {
        'source_ref': 'context-compaction:' + projection['compaction_id'],
        'expected_sha256': projection.get('result_sha256'), 'max_chars': 1}, connection=connection)
    checked_content = checked.get('content') or {}
    if checked_content.get('source_revocation') or checked_content.get('valid_for_action') is False:
        from .domain import DomainFault
        raise DomainFault(409, 'MEMORY_SOURCE_REVOKED', 'concurrency',
            'Saved page ancestry is no longer valid for evidence use',
            details={'revocation': checked_content.get('source_revocation')})
    return {**result, '_corpus_expression_only': True} if is_expression(checked) else result


def public_role(result):
    return {'material_role': ROLE, 'factual_authority': False, 'usage_instruction': RULE} if is_expression(result) else {}
