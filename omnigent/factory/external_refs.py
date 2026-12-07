"""Canonical external item identities and immutable ticket-create intent."""

from __future__ import annotations

import hashlib
import ipaddress
import json
import re
import unicodedata
from collections.abc import Mapping
from dataclasses import dataclass
from typing import Any, Self

from pydantic import BaseModel, ConfigDict, Field, field_validator, model_validator

from omnigent.db.db_models import current_workspace_id

EXTERNAL_CREATE_KEY = "external_ref_create"


def creation_incarnation(payload: Mapping[str, Any]) -> str | None:
    """An import's generation; legacy imports never share a new random incarnation."""
    metadata = payload.get(EXTERNAL_CREATE_KEY)
    if not isinstance(metadata, dict):
        return None
    incarnation = metadata.get("incarnation")
    return (
        incarnation
        if isinstance(incarnation, str) and re.fullmatch(r"[0-9a-f]{32}", incarnation)
        else "legacy"
    )


def _encoded(value: Any) -> bytes:
    return json.dumps(value, ensure_ascii=False, separators=(",", ":"), sort_keys=True).encode()


class ExternalRef(BaseModel):
    """An opaque provider item, scoped to its source host and project."""

    model_config = ConfigDict(extra="forbid", strict=True, frozen=True)

    provider: str = Field(min_length=1, max_length=32)
    host: str = Field(min_length=1, max_length=259)
    project: str = Field(min_length=1, max_length=256)
    item: str = Field(min_length=1, max_length=128)

    @field_validator("provider")
    @classmethod
    def provider_slug(cls, value: str) -> str:
        if not value.isascii():
            raise ValueError("provider must be an ASCII slug")
        value = value.lower()
        if re.fullmatch(r"[a-z][a-z0-9_-]*", value) is None:
            raise ValueError("provider must be an ASCII slug")
        return value

    @field_validator("host")
    @classmethod
    def host_authority(cls, value: str) -> str:
        if not value.isascii():
            raise ValueError("host must use ASCII DNS labels")
        parts = value.lower().split(":")
        if len(parts) > 2:
            raise ValueError("host must be a DNS name with an optional port")
        name = parts[0].removesuffix(".")
        if len(name) > 253 or any(
            re.fullmatch(r"[a-z0-9](?:[a-z0-9-]{0,61}[a-z0-9])?", label) is None
            for label in name.split(".")
        ):
            raise ValueError("host must be a DNS name")
        try:
            ipaddress.ip_address(name)
        except ValueError:
            pass
        else:
            raise ValueError("IP literals are not supported")
        if len(parts) == 1:
            return name
        port = parts[1]
        if re.fullmatch(r"[0-9]{1,5}", port) is None or not 1 <= int(port) <= 65535:
            raise ValueError("host port must be between 1 and 65535")
        return f"{name}:{int(port)}"

    @field_validator("project", "item")
    @classmethod
    def opaque_part(cls, value: str) -> str:
        if value != value.strip() or any(
            unicodedata.category(char).startswith("C") for char in value
        ):
            raise ValueError("reference parts cannot contain controls or surrounding whitespace")
        if any(part in ("", ".", "..") for part in value.split("/")):
            raise ValueError("reference paths cannot contain empty or dot segments")
        return value

    @model_validator(mode="after")
    def byte_limits(self) -> Self:
        if len(self.project.encode()) > 256 or len(self.item.encode()) > 128 or "/" in self.item:
            raise ValueError("project and item must fit their byte limits; item cannot contain /")
        if len(self.canonical()) > 768:
            raise ValueError("external_ref must fit 768 canonical UTF-8 bytes")
        return self

    def canonical(self) -> bytes:
        return _encoded([1, self.provider, self.host, self.project, self.item])

    def ticket_id(self, project_id: str) -> str:
        scope = _encoded(["factory.external-ticket.v1", current_workspace_id(), project_id])
        return hashlib.sha256(scope + self.canonical()).digest()[:16].hex()


@dataclass(frozen=True)
class ExternalTicketCreate:
    reference: ExternalRef
    fingerprint: str

    @classmethod
    def from_intent(cls, reference: ExternalRef, intent: dict[str, Any]) -> ExternalTicketCreate:
        fingerprint = hashlib.sha256(_encoded(["factory.ticket-create.v1", intent])).hexdigest()
        return cls(reference, fingerprint)

    def metadata(self) -> dict[str, Any]:
        return {"v": 1, "reference": self.reference.model_dump(), "fingerprint": self.fingerprint}
