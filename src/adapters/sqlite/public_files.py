"""Allowlisted static public-file adapter; callers never supply filesystem paths."""

from __future__ import annotations

from dataclasses import dataclass
from pathlib import Path

from src.domain.storage import (
    BlobFact,
    OwnerScope,
    PublicFileId,
    PublicFileRecord,
    StorageNotFound,
    StoragePermissionDenied,
    StorageValidationError,
    exact_string,
)


@dataclass(frozen=True, slots=True)
class PublicFileBinding:
    file_id: PublicFileId
    relative_path: str
    media_type: str
    owner_scope: OwnerScope
    version: int

    def __post_init__(self) -> None:
        if type(self.file_id) is not PublicFileId or type(self.owner_scope) is not OwnerScope:
            raise StorageValidationError("public file binding identity must be exact")
        exact_string(self.relative_path, "relative_path", maximum=300, identifier=False)
        exact_string(self.media_type, "media_type", maximum=120, identifier=False)
        if type(self.version) is not int or self.version < 1:
            raise StorageValidationError("public file version is invalid")


class StaticPublicFilePort:
    def __init__(self, root: Path, bindings: tuple[PublicFileBinding, ...]) -> None:
        if not isinstance(root, Path) or type(bindings) is not tuple:
            raise StorageValidationError("public file adapter inputs are invalid")
        if any(type(binding) is not PublicFileBinding for binding in bindings):
            raise StorageValidationError("public file bindings must be exact")
        if len({binding.file_id for binding in bindings}) != len(bindings):
            raise StorageValidationError("public file bindings must be unique")
        self._root = root.resolve()
        self._bindings = {binding.file_id: binding for binding in bindings}

    def _binding(self, file_id: PublicFileId) -> PublicFileBinding:
        if type(file_id) is not PublicFileId:
            raise StorageValidationError("public file id must be exact")
        binding = self._bindings.get(file_id)
        if binding is None:
            raise StorageNotFound("artifact")
        return binding

    def _path(self, binding: PublicFileBinding) -> Path:
        path = (self._root / binding.relative_path).resolve()
        try:
            path.relative_to(self._root)
        except ValueError:
            raise StoragePermissionDenied() from None
        if not path.is_file():
            raise StorageNotFound("artifact")
        return path

    def record(self, *, owner_scope: OwnerScope, file_id: PublicFileId) -> PublicFileRecord:
        binding = self._binding(file_id)
        if binding.owner_scope != owner_scope:
            raise StoragePermissionDenied()
        content = self._path(binding).read_bytes()
        return PublicFileRecord(file_id, owner_scope, binding.media_type,
                                BlobFact.from_bytes(content), binding.version)

    def read(self, *, file_id: PublicFileId) -> bytes:
        return self._path(self._binding(file_id)).read_bytes()

