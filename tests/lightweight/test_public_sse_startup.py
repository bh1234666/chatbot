"""Restart checks use real SQLite transactions and separate Store lifetimes."""
import json
import sqlite3

import pytest

from backend import public_projection as projection
from backend.domain import Store, utc_now


@pytest.fixture
def dbdir(tmp_path):
    store = Store(tmp_path, 'sse-restart', 'first')
    with store.connect() as db:
        db.execute('BEGIN IMMEDIATE')
        for handle in ('a', 'z', '中文🙂'):
            db.execute('INSERT INTO operations VALUES(?,?,?,?,?,?,?,?,?,?)',
                (handle, 'owner:test', 'chat', 'running', '/', None, None, None, utc_now(), utc_now()))
        store._append_public_event(db, 'z', 'output_delta', {'text': 'initial'}, 'test')
    store.rebuild_public_sse_projection()
    store.close_connections()
    return tmp_path


def test_non_public_replace_displacing_source_cannot_escape_revision(dbdir, monkeypatch):
    original = projection.record_full_check
    rebuilt = []
    def audit(*args):
        rebuilt.append(args[1])
        original(*args)
    monkeypatch.setattr(projection, 'record_full_check', audit)
    with sqlite3.connect(dbdir/'agent-framework.db') as db:
        db.execute('PRAGMA recursive_triggers=OFF')
        prior = db.execute('SELECT revision FROM public_sse_revision').fetchone()
        db.execute("INSERT OR REPLACE INTO domain_events VALUES('replacement','sse:z',1,"
                   "'internal','2.0.0','z','test',?,'{}')", (utc_now(),))
        assert prior == db.execute('SELECT revision FROM public_sse_revision').fetchone()
    db.close()
    store = reopen(dbdir)
    assert rebuilt == [0] and store.public_sse_observation()['source_count'] == 0
    with store.connect() as db:
        assert db.execute('SELECT COUNT(*) FROM operation_events').fetchone()[0] == 1
    store.close_connections()


def reopen(path):
    return Store(path, 'sse-restart', 'another')


def test_verified_suffix_includes_out_of_order_streams_and_refresh(dbdir, monkeypatch):
    original = projection.record_full_check
    full = []
    def audit(*args):
        full.append(args[1])
        original(*args)
    monkeypatch.setattr(projection, 'record_full_check', audit)
    first = reopen(dbdir)
    with first.connect() as db:
        db.execute('BEGIN IMMEDIATE')
        first._append_public_event(db, 'z', 'done', {}, 'test')
        db.rollback()
        db.execute('BEGIN IMMEDIATE')
        for name in ('中文🙂', 'a', 'z'):
            first._append_public_event(db, name, 'output_delta', {'text': name}, 'test')
    assert not first.refresh_public_sse_projection()['cached']
    before = first.public_sse_observation()
    first.close_connections()
    final = reopen(dbdir)
    assert not full
    assert final.public_sse_observation()['source_count'] == 4
    rebuilt = final.rebuild_public_sse_projection()
    assert full == [4] and not rebuilt['rebuilt']
    for name in ('source_count', 'public_count', 'cursor_hash', 'watermark'):
        assert before[name] == rebuilt[name]
    final.close_connections()


@pytest.mark.parametrize('mutation', ['projection', 'source', 'replace', 'new_mismatch',
                                      'revision_reset', 'missing_trigger', 'replaced_trigger'])
def test_same_identity_corruption_survives_no_restart(dbdir, mutation):
    old = reopen(dbdir)
    with old.connect() as db:
        db.execute('BEGIN IMMEDIATE')
        revision = db.execute('SELECT revision FROM public_sse_revision').fetchone()[0]
        if mutation in ('missing_trigger', 'replaced_trigger'):
            name = 'public_sse_revision_operation_events_update'
            db.execute('DROP TRIGGER ' + name)
            if mutation == 'replaced_trigger':
                db.execute('CREATE TRIGGER ' + name + ' AFTER UPDATE ON operation_events BEGIN SELECT 1; END')
        if mutation == 'source':
            db.execute("UPDATE domain_events SET payload_json=json_set(payload_json,'$.data.text','bad') "
                       "WHERE event_type='projection.sse_event'")
        elif mutation == 'replace':
            db.execute("INSERT OR REPLACE INTO operation_events(rowid,handle_id,seq,event,data_json,created_at) "
                       "SELECT rowid,handle_id,seq,event,'{}',created_at FROM operation_events")
        elif mutation == 'new_mismatch':
            old._append_event(db, 'sse:a', 'projection.sse_event', 'test',
                              {'handle_id': 'a', 'event': 'done', 'data': {'foo': 1}})
            db.execute("INSERT INTO operation_events VALUES('a',1,'done','{}',?)", (utc_now(),))
        else:
            db.execute("UPDATE operation_events SET data_json='{}'")
            if mutation == 'revision_reset':
                db.execute('UPDATE public_sse_revision SET revision=?', (revision,))
    # The health snapshot compares public identities and could report success.
    old.refresh_public_sse_projection()
    old.close_connections()
    with pytest.raises(ValueError, match='Public SSE projection cursor conflict'):
        reopen(dbdir)


@pytest.mark.parametrize('change', ['delete', 'clock_removed', 'legacy', 'lost_append', 'peer_row'])
def test_repairs_and_unknown_changes_force_full_replay(dbdir, monkeypatch, change):
    previous = projection.record_full_check
    full = []
    def audit(*args):
        full.append(args[1])
        previous(*args)
    monkeypatch.setattr(projection, 'record_full_check', audit)
    with sqlite3.connect(dbdir/'agent-framework.db') as db:
        if change == 'delete':
            db.execute('DELETE FROM operation_events')
        if change == 'clock_removed':
            db.execute('DELETE FROM public_sse_revision')
        if change == 'legacy':
            db.execute('DROP TABLE public_sse_verified_v1')
        if change == 'lost_append':
            db.execute("INSERT INTO domain_events VALUES('added','sse:a',1,'projection.sse_event',"
                       "'2.0.0','a','test',?,?)", (utc_now(), json.dumps(
                           {'handle_id': 'a', 'event': 'done', 'data': {}})))
        if change == 'peer_row':
            db.execute("INSERT INTO operation_events VALUES('a',1,'other','{}',?)", (utc_now(),))
    db.close()
    store = reopen(dbdir)
    assert full == [2 if change == 'lost_append' else 1]
    with store.connect() as db:
        assert json.loads(db.execute("SELECT data_json FROM operation_events WHERE handle_id='z'").fetchone()[0]) == {'text': 'initial'}
        if change in ('peer_row', 'lost_append'):
            assert db.execute("SELECT event FROM operation_events WHERE handle_id='a'").fetchone()[0] == (
                'other' if change == 'peer_row' else 'done')
    store.close_connections()
