"""Disposable prefix hints in the owning 009 archive. No text, credentials or source handles."""
from contextlib import closing
from hashlib import sha256
import sqlite3
from struct import Struct, error as StructError
from time import time

# The on-disk layout is versioned. Never infer movement rights from stored data.
_ITEM = Struct('>32sBI')
_KINDS = (None, 'account_memory_context', 'runtime_corpus_context', 'client_image_menu', 'client_action_menu', 'client_plugin_catalog')
_TABLE = 'provider_prefix_layout_v2'
MAX_LAYOUTS = 64
PER_SCOPE = 8
MAX_BLOCKS = 128
_RECENT='provider_fill_accept_v1'


class ArchivePrefixStore:
    def __init__(self, db_path, *, clock=time):
        self.uri = db_path.resolve().as_uri() + '?mode=rw'
        self.clock = clock

    def read(self, key, ttl):
        now = self.clock()
        try:
            with closing(sqlite3.connect(self.uri, uri=True, timeout=0)) as db:
                rows = db.execute(f'SELECT written,blocks FROM {_TABLE} WHERE scope=? '
                                 'AND written>? AND written<=? AND length(blocks)<=? '
                                 'ORDER BY written DESC,rowid DESC LIMIT ?',
                                 (key, now-ttl, now, MAX_BLOCKS*_ITEM.size,PER_SCOPE)).fetchall()
            return [(stamp+ttl-now,tuple((digest, _KINDS[kind], size)
                     for digest,kind,size in _ITEM.iter_unpack(blob))) for stamp,blob in rows]
        except (sqlite3.Error, TypeError, IndexError, ValueError, ArithmeticError, StructError):
            pass
        return []

    def recent(self,key):
        now=self.clock()
        try:
            with closing(sqlite3.connect(self.uri,uri=True,timeout=0)) as db:
                if not db.execute("SELECT 1 FROM sqlite_master WHERE name=? AND type='table'",(_RECENT,)).fetchone():return set()
                return {v[0] for v in db.execute(f'SELECT source FROM {_RECENT} WHERE scope=? AND written>? AND written<=?',
                    (key,now-30,now))}
        except sqlite3.Error:return None  # Optional additions need a readable acceptance window.

    def record(self,key,digests):
        now=self.clock()
        try:
            with closing(sqlite3.connect(self.uri,uri=True,timeout=0)) as db,db:
                db.execute('BEGIN IMMEDIATE')
                db.execute(f'CREATE TABLE IF NOT EXISTS {_RECENT} (scope TEXT NOT NULL,source BLOB NOT NULL,written REAL NOT NULL,PRIMARY KEY(scope,source))')
                db.execute(f'DELETE FROM {_RECENT} WHERE written<=? OR written>?',(now-30,now))
                db.executemany(f'INSERT OR REPLACE INTO {_RECENT} VALUES(?,?,?)',[(key,d,now) for d in digests])
                db.execute(f'DELETE FROM {_RECENT} WHERE rowid IN (SELECT rowid FROM {_RECENT} ORDER BY written DESC,rowid DESC LIMIT -1 OFFSET 4096)')
        except sqlite3.Error:pass

    def save(self, key, blocks, ttl):
        if not blocks or len(blocks)>MAX_BLOCKS:
            return
        now = self.clock()
        try:
            blob = b''.join(_ITEM.pack(d, _KINDS.index(k), s) for d,k,s in blocks)
            # Cache writes must not wait on account transactions or create a missing archive.
            with closing(sqlite3.connect(self.uri, uri=True, timeout=0)) as db, db:
                db.execute('BEGIN IMMEDIATE')
                db.execute(f'CREATE TABLE IF NOT EXISTS {_TABLE} '
                           '(scope TEXT NOT NULL, layout BLOB NOT NULL, written REAL NOT NULL, '
                           'blocks BLOB NOT NULL, PRIMARY KEY(scope,layout))')
                db.execute(f'DELETE FROM {_TABLE} WHERE written<=? OR written>?',(now-ttl,now))
                db.execute(f'INSERT OR REPLACE INTO {_TABLE} VALUES(?,?,?,?)',(key,sha256(blob).digest(),now,blob))
                db.execute(f'DELETE FROM {_TABLE} WHERE rowid IN (SELECT rowid FROM {_TABLE} WHERE scope=? '
                           'ORDER BY written DESC, rowid DESC LIMIT -1 OFFSET ?)',(key,PER_SCOPE))
                db.execute(f'DELETE FROM {_TABLE} WHERE rowid IN (SELECT rowid FROM {_TABLE} '
                           'ORDER BY written DESC, rowid DESC LIMIT -1 OFFSET ?)',(MAX_LAYOUTS,))
        except (sqlite3.Error, ValueError, OverflowError, StructError):
            return
