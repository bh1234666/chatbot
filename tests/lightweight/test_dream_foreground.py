"""A foreground submission must not allocate a lease per unclaimed Dream job."""
import pytest

from backend.control import ControlServices
from backend.domain import Principal, Store, future
from backend.standard import StandardServices


@pytest.fixture
def system(tmp_path):
    store = Store(tmp_path / 'data', 'dream-files', 'isolated')
    control = ControlServices(store)
    actor = Principal('s', 'a', 'user', 'owner:dream', (), '', future(5))
    standard = StandardServices(store, defer_worker=True)
    try:
        yield store, control, standard, actor
    finally:
        standard.close()


def current(store, maintenance_id):
    with store.connect() as db:
        return db.execute('SELECT * FROM maintenance_work WHERE maintenance_id=?', (maintenance_id,)).fetchone()


def test_foreground_blocks_pending_and_new_work_without_rewriting_backlog(system):
    store, control, standard, actor = system
    for n in range(8):
        control.put_artifact(actor, b'text', f'pending-{n}.txt', 'text/plain')
        standard._admit_artifact_index_changes()
    with store.connect() as db:
        original = list(map(tuple, db.execute('SELECT * FROM maintenance_work ORDER BY maintenance_id')))
        assert len(original) == 8
    op, _ = store.create_chat(actor, {'message': 'pause', 'client_message_id': 'admission'})
    handle = op['handle_id']
    standard._preempt_dream_for_interactive(handle, actor)
    standard._preempt_dream_for_interactive(handle, actor)
    with store.connect() as db:
        assert list(map(tuple, db.execute('SELECT * FROM maintenance_work ORDER BY maintenance_id'))) == original
        assert db.execute('SELECT COUNT(*) FROM dream_preemptions').fetchone()[0] == 0
        assert db.execute('SELECT COUNT(*) FROM resource_grants').fetchone()[0] == 0
        assert db.execute("SELECT COUNT(*) FROM domain_events WHERE event_type='maintenance.preempted'").fetchone()[0] == 0
    control.put_artifact(actor, b'late', 'late.txt', 'text/plain')
    standard._admit_artifact_index_changes()
    with store.connect() as db:
        ids = [r[0] for r in db.execute('SELECT maintenance_id FROM maintenance_work')]
    assert len(ids) == 9
    for work_id in ids:
        standard._run_dream(work_id)
        assert current(store, work_id)['status'] == 'WAITING'
    store.set_operation(handle, 'completed', result={'output': 'done'})
    # A crash between terminal commit and notification cannot block Dream.
    standard._run_dream(ids[-1])
    assert current(store, ids[-1])['status'] == 'COMPLETED'
    standard._interactive_terminal(handle)
    with store.connect() as db:
        assert db.execute('SELECT COUNT(*) FROM dream_foreground').fetchone()[0] == 0
