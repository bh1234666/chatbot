"""Content-addressed file blob adapter with recoverable staging and atomic rename."""

from __future__ import annotations

import hashlib
import os
from pathlib import Path

from src.domain.storage import BlobFact, StorageIntegrityError, StorageValidationError, exact_digest, exact_string


class FileContentAddressedBlobPort:
    def __init__(self, root: Path) -> None:
        if not isinstance(root, Path):
            raise StorageValidationError("blob root must be an exact pathlib.Path")
        self._root = root.resolve()
        self._staging = self._root / "staging"
        self._blobs = self._root / "sha256"
        self._staging.mkdir(parents=True, exist_ok=True)
        self._blobs.mkdir(parents=True, exist_ok=True)

    @staticmethod
    def _reservation_name(reservation_id: str) -> str:
        exact_string(reservation_id, "reservation_id")
        return hashlib.sha256(reservation_id.encode("utf-8")).hexdigest()

    def _stage_path(self, reservation_id: str, digest: str) -> Path:
        exact_digest(digest)
        return self._staging / f"{self._reservation_name(reservation_id)}.{digest}.part"

    def _blob_path(self, digest: str) -> Path:
        exact_digest(digest)
        return self._blobs / digest[:2] / digest[2:]

    @staticmethod
    def _verified(path: Path, expected: BlobFact) -> bytes:
        try:
            content = path.read_bytes()
        except OSError as exc:
            raise StorageIntegrityError() from exc
        expected.verify(content)
        return content

    def stage(self, *, reservation_id: str, digest: str, content: bytes) -> None:
        fact = BlobFact.from_bytes(content)
        if fact.digest != exact_digest(digest):
            raise StorageIntegrityError()
        path = self._stage_path(reservation_id, digest)
        if path.exists():
            self._verified(path, fact)
            return
        temporary = path.with_suffix(path.suffix + ".new")
        if temporary.exists():
            temporary.unlink()
        with temporary.open("xb") as stream:
            stream.write(content)
            stream.flush()
            os.fsync(stream.fileno())
        self._verified(temporary, fact)
        os.replace(temporary, path)

    def read_staged(self, *, reservation_id: str, digest: str) -> bytes | None:
        path = self._stage_path(reservation_id, digest)
        if path.exists():
            content = path.read_bytes()
            BlobFact(digest, len(content)).verify(content)
            return content
        final = self._blob_path(digest)
        if final.exists():
            content = final.read_bytes()
            BlobFact(digest, len(content)).verify(content)
            return content
        return None

    def discard_staged(self, *, reservation_id: str, digest: str) -> None:
        path = self._stage_path(reservation_id, digest)
        if path.exists():
            path.unlink()

    def commit(self, *, reservation_id: str, digest: str) -> None:
        stage = self._stage_path(reservation_id, digest)
        final = self._blob_path(digest)
        if final.exists():
            content = final.read_bytes()
            BlobFact(digest, len(content)).verify(content)
            if stage.exists():
                stage.unlink()
            return
        if not stage.exists():
            raise StorageIntegrityError()
        content = stage.read_bytes()
        BlobFact(digest, len(content)).verify(content)
        final.parent.mkdir(parents=True, exist_ok=True)
        os.replace(stage, final)

    def read(self, *, digest: str) -> bytes:
        path = self._blob_path(digest)
        if not path.exists():
            raise StorageIntegrityError()
        content = path.read_bytes()
        BlobFact(exact_digest(digest), len(content)).verify(content)
        return content

    def delete(self, *, digest: str) -> None:
        path = self._blob_path(digest)
        if path.exists():
            path.unlink()
