"""Versioned application-facing speech module contract; no model dependencies."""
from typing import Protocol

CONTRACT_VERSION = 'speech-module/1'


class SpeechError(ValueError):
    pass


class SpeechModule(Protocol):
    contract_version: str
    provider_id: str
    capabilities: dict

    def readiness(self, configuration: dict) -> dict: ...
    def synthesize(self, payload: dict, configuration: dict) -> dict: ...
    def maintain(self, configuration: dict) -> None: ...
    def park(self) -> None: ...
    def status(self) -> dict: ...
    def close(self) -> None: ...
