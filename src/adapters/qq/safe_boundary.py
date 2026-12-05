"""Pure QQ provider-command mapping; performs no send, login, process, or network action."""

from __future__ import annotations

from dataclasses import dataclass
from typing import Any, Mapping

from src.domain.endpoints.errors import PermissionDenied, ValidationError
from src.domain.endpoints.model import EndpointPrincipal, EndpointVersion, canonical_hash
from src.domain.endpoints.qq import (
    QQDeliveryPart, QQDeliveryRequest, QQPartKind, QQRecipientKind,
)


@dataclass(frozen=True, slots=True)
class QQProviderCommand:
    provider_action: str
    params: Mapping[str, Any]
    request_hash: str

    def __post_init__(self) -> None:
        if self.provider_action not in ("send_group_msg", "send_private_msg",
                                        "upload_group_file", "upload_private_file"):
            raise ValidationError("QQ provider action is not allowlisted")
        if type(self.params) is not dict or not self.request_hash:
            raise ValidationError("QQ provider command is not closed")


class QQCommandBoundary:
    """Maps already-authorized typed delivery parts; untrusted data grants no authority."""

    def map(self, principal: EndpointPrincipal, endpoint: EndpointVersion,
            request: QQDeliveryRequest,
            staged_artifacts: Mapping[str, str]) -> tuple[QQProviderCommand, ...]:
        principal.require("risk.external_write.qq", deployment_id=endpoint.deployment_id,
                          owner_scope=endpoint.owner_scope)
        if endpoint.endpoint_id != request.endpoint_id or endpoint.version != request.expected_endpoint_version:
            raise PermissionDenied("QQ command escaped exact endpoint version")
        commands: list[QQProviderCommand] = []
        segments: list[dict[str, Any]] = []
        if request.reply_to is not None:
            segments.append({"type": "reply", "data": {"id": request.reply_to}})
        for mention in request.mentions:
            segments.append({"type": "at", "data": {"qq": mention}})
        for part in request.parts:
            if part.kind is QQPartKind.FILE:
                if segments:
                    commands.append(self._message_command(request, tuple(segments)))
                    segments = []
                staged = staged_artifacts.get(part.artifact_id or "")
                if not staged or "://" in staged:
                    raise ValidationError("file part requires a provider-safe staged reference")
                action = ("upload_group_file" if request.recipient.kind is QQRecipientKind.GROUP
                          else "upload_private_file")
                recipient_key = "group_id" if request.recipient.kind is QQRecipientKind.GROUP else "user_id"
                params = {recipient_key: request.recipient.recipient_id,
                          "file": staged, "name": part.display_text or part.part_id}
                commands.append(QQProviderCommand(action, params,
                    canonical_hash([request.payload_hash, action, params])))
                continue
            segments.append(self._segment(part, staged_artifacts))
        if segments:
            commands.append(self._message_command(request, tuple(segments)))
        if not commands:
            raise ValidationError("QQ delivery produced no provider command")
        return tuple(commands)

    @staticmethod
    def _segment(part: QQDeliveryPart,
                 staged_artifacts: Mapping[str, str]) -> dict[str, Any]:
        if part.kind is QQPartKind.TEXT:
            return {"type": "text", "data": {"text": part.text}}
        staged = staged_artifacts.get(part.artifact_id or "")
        if not staged or "://" in staged:
            raise ValidationError("media part requires a provider-safe staged reference")
        if part.kind is QQPartKind.IMAGE:
            return {"type": "image", "data": {"file": staged}}
        if part.kind is QQPartKind.VOICE:
            return {"type": "record", "data": {"file": staged}}
        raise ValidationError("file parts use a dedicated upload command")

    @staticmethod
    def _message_command(request: QQDeliveryRequest,
                         segments: tuple[dict[str, Any], ...]) -> QQProviderCommand:
        if request.recipient.kind is QQRecipientKind.GROUP:
            action = "send_group_msg"
            params = {"group_id": request.recipient.recipient_id,
                      "message": list(segments)}
        else:
            action = "send_private_msg"
            params = {"user_id": request.recipient.recipient_id,
                      "message": list(segments)}
        return QQProviderCommand(action, params,
            canonical_hash([request.payload_hash, action, params]))

