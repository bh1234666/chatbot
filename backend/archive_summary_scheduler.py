"""Small helpers used by the existing scheduler and terminal lifecycle."""
import asyncio
from concurrent.futures import ThreadPoolExecutor
import contextvars
import json
import logging


async def run_owned_summary_call(function, *args):
    """Own one admitted archive call without occupying the app's shared pool.

    The existing per-archive scheduler task owns this private executor. There
    is exactly one submitted call, and leaving its context joins the real
    worker. Cancellation remains pending until that call exits, including
    cancellation after the scheduler has reported a shutdown drain timeout.
    """
    context = contextvars.copy_context()
    cancelled = False
    with ThreadPoolExecutor(max_workers=1, thread_name_prefix='afv2-archive-summary') as executor:
        pending = asyncio.get_running_loop().run_in_executor(executor, context.run, function, *args)
        while not pending.done():
            try:
                await asyncio.shield(pending)
            except asyncio.CancelledError:
                cancelled = True
            except BaseException:
                # The context manager still joins the worker before this task
                # propagates its original exception to the scheduler.
                break
        if cancelled:
            # Observe a worker error even when cancellation wins, so no Future
            # is left with an unhandled exception during event-loop shutdown.
            if not pending.cancelled():
                pending.exception()
            raise asyncio.CancelledError
        return pending.result()


def queue_silent_archive_turn(surfaces, handle_id, result):
    if result.get('classification') != 'observed_no_reply':
        return
    try:
        with surfaces.store.connect() as tx:
            row = tx.execute('SELECT q.payload_json,c.conversation_key FROM qq_inbox q '
                'JOIN qq_conversations c ON c.owner_scope=q.owner_scope '
                'AND c.endpoint_id=q.endpoint_id AND c.bot_identity=q.bot_identity '
                'WHERE q.handle_id=? AND c.conversation_id=?',
                (handle_id, result.get('conversation_id'))).fetchone()
        if row is None:
            return
        payload = json.loads(row['payload_json'] or '{}')
        prefix = 'group:' + str(payload.get('group_id') or '') + ':archive:'
        if not row['conversation_key'].startswith(prefix) or payload.get('recalled') is True:
            return
        archive_id = row['conversation_key'][len(prefix):]
        surfaces._update_archive_summary(archive_id, payload, '', result,
                                         source_handle_id=handle_id, enqueue_only=True)
    except Exception:
        logging.getLogger(__name__).exception('Could not queue silent archive observation %s', handle_id)


def discovery(surfaces, stop):
    if stop.is_set() or surfaces._activation_stopped.is_set():
        return {'state': 'stopped', 'archive_ids': []}
    from .archive_warm_memory import pending_summary_archives
    with surfaces.store.connect() as tx:
        return {'state': 'ready', 'archive_ids': list(pending_summary_archives(tx))}


def drain(surfaces, archive_id, stop):
    if stop.is_set() or surfaces._activation_stopped.is_set():
        return {'state': 'stopped', 'pending': True}
    from .archive_warm_memory import drain_archive_summary
    return drain_archive_summary(surfaces, archive_id)
