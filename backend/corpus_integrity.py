"""Full source verification and protected, content-addressed runtime snapshots.

Metadata never substitutes for a content hash. Cached reuse is confined to a
fresh snapshot whose Windows deny-write/delete handle has remained open since
CREATE_NEW, before any other writer or writable mapping could exist.
"""
from __future__ import annotations

from collections import OrderedDict
from contextlib import ExitStack, contextmanager
from contextvars import ContextVar
import ctypes
import hashlib
import os
from pathlib import Path
import re
import threading
import time
import uuid


class CorpusDigestMismatch(OSError):
    pass


class CorpusSnapshotsStopping(RuntimeError):
    """Lifecycle rejection must not trigger the registry's OSError fallback."""


_CORPUS_READ_STOPS = ContextVar('original_corpus_read_stops', default=())


def corpus_read_stopping():
    return any(event.is_set() for event in _CORPUS_READ_STOPS.get())


def check_corpus_read_stop():
    if corpus_read_stopping():
        raise CorpusSnapshotsStopping('Corpus read owner is stopping')


@contextmanager
def corpus_read_stop(stop_event):
    """Bind only the calling owner's read work; never stop another Runtime."""
    token = _CORPUS_READ_STOPS.set(_CORPUS_READ_STOPS.get() + (stop_event,))
    try:
        check_corpus_read_stop()
        yield
    finally:
        _CORPUS_READ_STOPS.reset(token)


def _read_chunks(stream):
    while True:
        check_corpus_read_stop()
        chunk = stream.read(1024 * 1024)
        check_corpus_read_stop()
        if not chunk:
            return
        yield chunk


class CorpusSnapshotsDrainError(OSError):
    def __init__(self, owner):
        super().__init__('Protected corpus snapshots did not drain')
        self.details = {'undrained': ['corpora:' + owner]}


def _hash(stream):
    digest = hashlib.sha256()
    for chunk in _read_chunks(stream):
        digest.update(chunk)
    check_corpus_read_stop()
    return digest.hexdigest().upper()


def _file_identity(stream):
    """Detect ordinary concurrent edits; unchanged metadata is not a byte proof."""
    stat = os.fstat(stream.fileno())
    return (stat.st_dev, stat.st_ino, stat.st_size, stat.st_mtime_ns, stat.st_ctime_ns)


class VerifiedCorpusDigests:
    """Compatibility entry point: always verify source bytes, never cache metadata."""
    def __init__(self, capacity=128):
        pass

    _hash = staticmethod(_hash)

    def sha256(self, path: Path) -> str:
        check_corpus_read_stop()
        with Path(path).open('rb') as stream:
            before = _file_identity(stream)
            result = self._hash(stream)
            if before is not None and before != _file_identity(stream):
                raise OSError('Corpus changed during integrity verification')
            check_corpus_read_stop()
            return result


verified_corpus_digests = VerifiedCorpusDigests()


def _windows_api():
    from ctypes import wintypes
    api = ctypes.WinDLL('kernel32', use_last_error=True)
    api.CreateFileW.argtypes = [wintypes.LPCWSTR, wintypes.DWORD, wintypes.DWORD,
                               ctypes.c_void_p, wintypes.DWORD, wintypes.DWORD, wintypes.HANDLE]
    api.CreateFileW.restype = wintypes.HANDLE
    api.GetCurrentProcess.restype = wintypes.HANDLE
    api.DuplicateHandle.argtypes = [wintypes.HANDLE, wintypes.HANDLE, wintypes.HANDLE,
                                   ctypes.POINTER(wintypes.HANDLE), wintypes.DWORD,
                                   wintypes.BOOL, wintypes.DWORD]
    api.DuplicateHandle.restype = wintypes.BOOL
    api.CloseHandle.argtypes = [wintypes.HANDLE]
    api.CloseHandle.restype = wintypes.BOOL
    return api


def _new_protected_snapshot(source: Path, target: Path, expected: str):
    """Create and verify under one uninterrupted Windows sharing protection."""
    if os.name != 'nt':
        raise OSError('Protected snapshot reuse is unavailable on this platform')
    import msvcrt
    from ctypes import wintypes
    api = _windows_api()
    # CREATE_NEW, GENERIC_READ|WRITE, FILE_SHARE_READ. No writable opener,
    # writable mapping or replacement can predate or overlap this new file.
    handle = api.CreateFileW(str(target), 0xC0000000, 1, None, 1, 0x80, None)
    if handle == wintypes.HANDLE(-1).value:
        raise ctypes.WinError(ctypes.get_last_error())
    try:
        descriptor = msvcrt.open_osfhandle(handle, os.O_BINARY | os.O_RDWR)
    except BaseException:
        api.CloseHandle(handle)
        target.unlink(missing_ok=True)
        raise
    retained = None
    try:
        try:
            output = os.fdopen(descriptor, 'w+b')
        except BaseException:
            os.close(descriptor)
            raise
        with output:
            digest = hashlib.sha256()
            with source.open('rb') as stream:
                for chunk in _read_chunks(stream):
                    output.write(chunk)
                    digest.update(chunk)
            output.flush()
            # This cache is disposable and never reopened across processes.
            # flush publishes bytes to OS readers; disk durability is unnecessary
            # for an uninterrupted deny-write/delete protected file object.
            check_corpus_read_stop()
            if digest.hexdigest().upper() != expected:
                raise CorpusDigestMismatch('Corpus source does not match the registered digest')
            duplicate = wintypes.HANDLE()
            process = api.GetCurrentProcess()
            # FILE_GENERIC_READ; duplicate the same protected file object before
            # closing its writer. Never reopen a previously unprotected snapshot.
            if not api.DuplicateHandle(process, handle, process, ctypes.byref(duplicate),
                                       0x120089, False, 0):
                raise ctypes.WinError(ctypes.get_last_error())
            try:
                read_fd = msvcrt.open_osfhandle(duplicate.value, os.O_BINARY | os.O_RDONLY)
            except BaseException:
                api.CloseHandle(duplicate)
                raise
            try:
                retained = os.fdopen(read_fd, 'rb')
            except BaseException:
                os.close(read_fd)
                raise
        return retained
    except BaseException:
        if retained is not None:
            retained.close()
        # Only this call's successfully CREATE_NEW-created file is removed.
        target.unlink(missing_ok=True)
        raise


class CorpusSnapshots:
    """Disposable bounded snapshot cache; the registry remains the version owner."""
    def __init__(self, root: Path, capacity=128):
        self.root = Path(root).resolve() / uuid.uuid4().hex
        self.capacity = max(1, int(capacity))
        self._guard = threading.RLock()
        self._drained = threading.Condition(self._guard)
        self._stopping = threading.Event()
        self._entries = OrderedDict()
        self._building = set()
        self._verification_readers = 0

    def _discard(self, key):
        entry = self._entries.pop(key)
        entry['stream'].close()
        path = entry['path']
        if path.parent.resolve() != self.root:
            raise OSError('Snapshot cleanup path escaped its process generation')
        path.unlink(missing_ok=True)

    @contextmanager
    def _read_admission(self):
        # Wait on the original guard, but abandon only this unstarted reader.
        # Cleanup and admitted owners continue to use the original guard.
        acquired = False
        try:
            while not acquired:
                check_corpus_read_stop()
                if self._stopping.is_set():
                    raise CorpusSnapshotsStopping('Corpus snapshots are stopping')
                acquired = self._guard.acquire(timeout=.05)
            check_corpus_read_stop()
            if self._stopping.is_set():
                raise CorpusSnapshotsStopping('Corpus snapshots are stopping')
            yield
        finally:
            if acquired:
                self._guard.release()

    @contextmanager
    def acquire(self, source: Path, expected: str):
        check_corpus_read_stop()
        if self._stopping.is_set():
            raise CorpusSnapshotsStopping('Corpus snapshots are stopping')
        expected = str(expected).upper()
        if not re.fullmatch('[0-9A-F]{64}', expected):
            raise CorpusDigestMismatch('Invalid registered corpus digest')
        build = False
        with self._read_admission():
            while expected in self._building:
                check_corpus_read_stop()
                if self._stopping.is_set():
                    raise CorpusSnapshotsStopping('Corpus snapshots are stopping')
                self._drained.wait(.05)
            check_corpus_read_stop()
            if self._stopping.is_set():
                raise CorpusSnapshotsStopping('Corpus snapshots are stopping')
            entry = self._entries.get(expected)
            if entry is None:
                while len(self._entries) + len(self._building) >= self.capacity:
                    victim = next((key for key, item in self._entries.items() if not item['users']), None)
                    if victim is None:
                        raise OSError('All protected corpus snapshot slots are in use')
                    self._discard(victim)
                self._building.add(expected)
                build = True
            else:
                entry['users'] += 1
                self._entries.move_to_end(expected)
        if build:
            stream = None
            path = self.root / (expected + '.corpus')
            try:
                self.root.mkdir(parents=True, exist_ok=True)
                # Different digests may copy concurrently; cache hits never wait
                # for another digest's disk I/O. Only publication owns the guard.
                with corpus_read_stop(self._stopping):
                    stream = _new_protected_snapshot(Path(source), path, expected)
                    check_corpus_read_stop()
                with self._guard:
                    check_corpus_read_stop()
                    if self._stopping.is_set():
                        raise CorpusSnapshotsStopping('Corpus snapshots are stopping')
                    entry = {'path': path, 'stream': stream, 'users': 1}
                    self._entries[expected] = entry
                    stream = None  # The cache now owns the protected handle.
            finally:
                try:
                    if stream is not None:
                        stream.close()
                        path.unlink(missing_ok=True)
                finally:
                    with self._guard:
                        self._building.remove(expected)
                        self._drained.notify_all()
        try:
            check_corpus_read_stop()
            yield entry['path']
        finally:
            with self._guard:
                entry['users'] -= 1
                try:
                    if self._stopping.is_set() and not entry['users']:
                        self._discard(expected)
                finally:
                    self._drained.notify_all()

    @contextmanager
    def pin_verified_bytes(self, source: Path, expected: str):
        """Pin exact bytes before entering a writer; never return a hash-only proof.

        Prefer the existing protected cache. If its idle capacity is occupied,
        build a one-use protected file without taking a cache slot. Both paths
        copy/hash in bounded chunks and keep the verified file protected for the
        full caller lifetime. Unavailable protection propagates as an error;
        neither raw-source hashes nor unbounded memory copies replace it.
        """
        with ExitStack() as resources:
            try:
                resources.enter_context(self.acquire(source, expected))
            except CorpusDigestMismatch:
                raise
            except OSError:
                pass
            else:
                yield
                return
            with self._read_admission():
                self._verification_readers += 1
            stream = None
            try:
                path = self.root / (uuid.uuid4().hex + '.verification')
                with corpus_read_stop(self._stopping):
                    self.root.mkdir(parents=True, exist_ok=True)
                    stream = _new_protected_snapshot(Path(source), path, str(expected).upper())
                    check_corpus_read_stop()
                    yield
            finally:
                try:
                    if stream is not None:
                        stream.close()
                        path.unlink(missing_ok=True)
                finally:
                    with self._guard:
                        self._verification_readers -= 1
                        self._drained.notify_all()

    def request_stop(self):
        self._stopping.set()

    def close(self, timeout=3.0):
        self.request_stop()
        deadline = time.monotonic() + max(0.0, float(timeout))
        # Drain both published readers and copies that have not published yet.
        if not self._guard.acquire(timeout=max(0.0, deadline - time.monotonic())):
            raise CorpusSnapshotsDrainError('snapshot-creation')
        try:
            while (self._building or self._verification_readers
                   or any(entry['users'] for entry in self._entries.values())):
                remaining = deadline - time.monotonic()
                if remaining <= 0:
                    raise CorpusSnapshotsDrainError('snapshot-creation' if self._building else 'snapshot-readers')
                self._drained.wait(remaining)
            for key in list(self._entries):
                self._discard(key)
        finally:
            self._guard.release()

    def __del__(self):
        try:
            self.close(timeout=0)
        except (OSError, AttributeError):
            pass
