"""Short-lived workers sharing only the original Artifact owner's SQLite store."""
from types import SimpleNamespace

import pytest

from backend.control import ControlServices
from backend.domain import Principal, Store, future
from backend.standard import StandardServices


@pytest.fixture
def system(tmp_path):
    store = Store(tmp_path / 'data', 'dream-files', 'isolated')
    control = ControlServices(store)
    actor = Principal('s', 'a', 'user', 'owner:dream', (), '', future(5))
    worker = StandardServices(store, defer_worker=True)
    try:
        yield store, control, worker, actor
    finally:
        worker.close()


def run_admitted(store, worker):
    with store.connect() as db:
        waiting = db.execute("SELECT maintenance_id FROM maintenance_work WHERE status='WAITING'").fetchall()
    for row in waiting:
        worker._run_dream(row[0])


def test_short_automatic_worker_commits_metadata_within_turn_drain(tmp_path, monkeypatch):
    import threading
    from backend.control import ControlServices
    from backend.domain import Store

    store = Store(tmp_path / 'short', 'dream-short', 'isolated')
    control = ControlServices(store)
    actor = Principal('s', 'a', 'user', 'owner:short', (), '', future(5))
    control.put_artifact(actor, b'fixture', 'recent.jpg', 'image/jpeg')
    worker = StandardServices(store, defer_worker=True)
    worker.bind_artifact_content(None, control)
    claimed, completed = threading.Event(), threading.Event()
    append = store._append_event

    def observe(db, stream, event, *args, **kwargs):
        result = append(db, stream, event, *args, **kwargs)
        if event == 'maintenance.claimed':
            claimed.set()
        if event == 'maintenance.completed':
            completed.set()
        return result

    monkeypatch.setattr(store, '_append_event', observe)
    worker.start_worker()
    try:
        # Give startup its own deadline. Only the post-claim drain is short.
        assert claimed.wait(8)
        assert completed.wait(.5), 'metadata outlived the short worker'
    finally:
        worker.close()
    assert control.search_artifacts(actor, 'recent.jpg')['items'][0]['metadata_index'] == 'current'
    with store.connect() as db:
        assert [tuple(r) for r in db.execute('SELECT definition_id,status FROM maintenance_work')] == [
            ('dream.file-metadata-index', 'COMPLETED')]
        assert not db.execute("SELECT 1 FROM resource_leases WHERE status='ACTIVE'").fetchone()
        assert not db.execute("SELECT 1 FROM resource_grants WHERE capability='artifact.inspect'").fetchone()


def test_short_workers_reach_later_pages_and_revoke_under_original_scopes(system):
    store, control, worker, actor = system
    peer = Principal('other', 'b', 'user', 'owner:other', (), '', future(5))
    worker.bind_artifact_content(None, control)
    for i in range(129):
        control.put_artifact(peer if i % 2 else actor, b'fixture', f'item-{i}.txt', 'text/plain')
    worker._admit_artifact_index_changes()
    run_admitted(store, worker)
    assert control.search_artifacts(actor, 'item-128.txt')['items'][0]['metadata_index'] == 'pending'
    old = control.search_artifacts(peer, 'item-1.txt')['items'][0]['artifact_ref'].split(':', 1)[1]
    worker.close()
    row, _ = control.artifact(peer, old)
    control.delete_artifact(peer, old, row['version'])
    successor = StandardServices(store, defer_worker=True)
    try:
        successor.bind_artifact_content(None, control)
        successor._admit_artifact_index_changes()
        run_admitted(store, successor)
        assert control.search_artifacts(actor, 'item-128.txt')['items'][0]['metadata_index'] == 'current'
        assert not control.search_artifacts(peer, 'item-128.txt')['items']
        assert not control.search_artifacts(peer, 'item-1.txt')['items']
        with store.connect() as db:
            assert not db.execute('SELECT 1 FROM artifact_search_index WHERE artifact_id=?', (old,)).fetchone()
            assert dict(db.execute('SELECT owner_scope,count(*) FROM artifact_search_index GROUP BY 1')) == {
                actor.owner_scope: 65, peer.owner_scope: 63}
    finally:
        successor.close()


def test_ocr_recovery_replays_skipped_image_once_after_restart(system):
    store, control, worker, actor = system
    worker.bind_artifact_content(None, control)
    control.put_artifact(actor, b'source', 'first.jpg', 'image/jpeg')
    worker._admit_artifact_index_changes()
    run_admitted(store, worker)
    with store.connect() as db:
        assert not db.execute("SELECT 1 FROM maintenance_work WHERE definition_id='dream.file-searchability'").fetchone()
    worker.close()
    # No image job/candidate existed when OCR was missing. Only the stored
    # deferral can recover first.jpg.
    router = SimpleNamespace(dependencies={'model_ocr': SimpleNamespace(configured=True)})
    for _ in range(2):
        successor = StandardServices(store, defer_worker=True)
        try:
            successor.bind_artifact_content(router, control)
            successor._admit_artifact_index_changes()
            with store.connect() as db:
                assert dict(db.execute('SELECT definition_id,count(*) FROM maintenance_work GROUP BY 1')) == {
                    'dream.file-searchability': 1, 'dream.file-metadata-index': 1}
        finally:
            successor.close()


def test_interrupted_content_page_only_advances_after_durable_admission(system, monkeypatch):
    store, control, worker, actor = system
    worker.bind_artifact_content(None, control)
    control.put_artifact(actor, b'one', 'first.pdf', 'application/pdf')
    worker._admit_artifact_index_changes()
    control.put_artifact(actor, b'two', 'second.pdf', 'application/pdf')
    def unavailable(*args, **kwargs):
        raise RuntimeError('lost before content admission')
    monkeypatch.setattr(worker._artifact_content_bridge, 'admit_source_event', unavailable)
    with pytest.raises(RuntimeError, match='lost before content admission'):
        worker._admit_artifact_index_changes()
    worker.close()
    successor = StandardServices(store, defer_worker=True)
    try:
        successor.bind_artifact_content(None, control)
        successor._admit_artifact_index_changes()
        with store.connect() as db:
            assert db.execute("SELECT count(*) FROM maintenance_work WHERE definition_id='dream.file-pdf-index'").fetchone()[0] == 2
    finally:
        successor.close()


@pytest.mark.parametrize("pending_candidate", [False, True])
def test_reenabled_metadata_replays_previously_skipped_sources(system, pending_candidate):
    store, control, worker, actor = system
    admin = Principal('admin', 'root', 'user', 'deployment/' + store.deployment_id, (), '', future(5))
    definition = 'dream.file-metadata-index'
    version = worker.maintenance_definition_get(admin, definition)['version']
    control.put_artifact(actor, b'example', 'waiting.txt', 'text/plain')
    if pending_candidate:
        with store.connect() as db:
            db.execute('INSERT INTO maintenance_circuits VALUES(?,?,?,?,?,?,?)',
                       (definition, actor.owner_scope, 'OPEN', 'fixture', 1, future(-1), future(5)))
        assert worker._admit_artifact_index_changes() == 0
        with store.connect() as db:
            db.execute("UPDATE maintenance_circuits SET expires_at=?", (future(-1),))
    disabled = worker.maintenance_definition_action(admin, definition, version, 'disable')
    assert worker._admit_artifact_index_changes() == 0
    worker.close()
    successor = StandardServices(store, defer_worker=True)
    try:
        successor.maintenance_definition_action(admin, definition, disabled['version'], 'enable')
        assert successor._admit_artifact_index_changes() == 1
        run_admitted(store, successor)
        assert control.search_artifacts(actor, 'waiting.txt')['items'][0]['metadata_index'] == 'current'
    finally:
        successor.close()
