"""Closed public-file identities; no caller-provided path is accepted."""

from __future__ import annotations

from dataclasses import dataclass
from enum import Enum

from .errors import StorageValidationError
from .model import BlobFact, OwnerScope, exact_string


class PublicFileId(str, Enum):
    APP_ENTRY = "app.entry"
    LOCAL_AGENT_VIEW = "view.local-agent"
    DIALOGUE_VIEW = "view.dialogue"
    WORKSPACE_VIEW = "view.workspace"
    SETTINGS_VIEW = "view.settings"
    MONITOR_VIEW = "view.monitor"
    QQ_CONTROL_VIEW = "view.qq-control"
    QQ_LOGIN_VIEW = "view.qq-login"
    LOCAL_AGENT_SCRIPT = "script.local-agent"
    LOCALIZATION_SCRIPT = "script.localization"
    QQ_CONTROL_SCRIPT = "script.qq-control"
    QQ_LOGIN_SCRIPT = "script.qq-login"
    APP_SCRIPT = "script.app"
    APP_STYLESHEET = "style.app"


@dataclass(frozen=True, slots=True)
class PublicFileRecord:
    file_id: PublicFileId
    owner_scope: OwnerScope
    media_type: str
    blob: BlobFact
    version: int

    def __post_init__(self) -> None:
        if type(self.file_id) is not PublicFileId or type(self.owner_scope) is not OwnerScope:
            raise StorageValidationError("public file identity must be exact")
        exact_string(self.media_type, "media_type", maximum=120, identifier=False)
        if type(self.blob) is not BlobFact or type(self.version) is not int or self.version < 1:
            raise StorageValidationError("public file facts are invalid")
