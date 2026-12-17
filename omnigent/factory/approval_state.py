"""Pure serialization for bounded approval-state snapshots; no permission decisions."""

from __future__ import annotations

import json
import uuid
from typing import Any

from pydantic import BaseModel, ConfigDict, Field, model_validator

from omnigent.factory.ticket_store import TicketEvent


class _StateValue(BaseModel):
    model_config = ConfigDict(extra="forbid", strict=True, frozen=True)


class StoredApprovalTarget(_StateValue):
    id: str = Field(min_length=1, max_length=64)
    name: str = Field(min_length=1, max_length=80)
    revision: str = Field(min_length=1, max_length=256)
    generation: int = Field(ge=1)
    available: bool = True


class StoredApprovalGrant(_StateValue):
    id: str = Field(pattern=r"^[0-9a-f]{32}$")
    approval_id: str = Field(min_length=1, max_length=64)
    signer_id: str = Field(min_length=1, max_length=128)
    signer_lineage: str = Field(min_length=1, max_length=256)
    policy_lineage: str = Field(pattern=r"^[0-9a-f]{32}$")
    source_session_id: None
    origin_position: int = Field(ge=0)
    given_at: int = Field(ge=0)
    policy_revision: int = Field(ge=1)
    authority_generation: int = Field(ge=1)
    context_generation: int = Field(ge=1)
    lineage: str = Field(pattern=r"^[0-9a-f]{32}$")
    target_id: str | None = Field(default=None, min_length=1, max_length=64)
    target_revision: str | None = Field(default=None, min_length=1, max_length=256)
    target_generation: int | None = Field(default=None, ge=1)
    revoked: bool = False

    @model_validator(mode="after")
    def _scope(self) -> StoredApprovalGrant:
        if (
            len(
                {
                    self.target_id is None,
                    self.target_revision is None,
                    self.target_generation is None,
                }
            )
            != 1
        ):
            raise ValueError("A scoped grant needs its target, revision and generation")
        return self


class ApprovalState(_StateValue):
    format: int = Field(default=1, ge=1, le=1)
    lineage: str = Field(pattern=r"^[0-9a-f]{32}$")
    version: int = Field(ge=0)
    context_generation: int = Field(ge=1)
    material_fingerprint: str = Field(pattern=r"^[0-9a-f]{64}$")
    targets: list[StoredApprovalTarget] = Field(default_factory=list, max_length=8)
    grants: list[StoredApprovalGrant] = Field(default_factory=list, max_length=32)

    @model_validator(mode="after")
    def _unique(self) -> ApprovalState:
        if len({target.id for target in self.targets}) != len(self.targets):
            raise ValueError("Approval targets must be unique")
        if len({grant.id for grant in self.grants}) != len(self.grants):
            raise ValueError("Approval grant IDs must be unique")
        slots = {(grant.approval_id, grant.target_id) for grant in self.grants}
        if len(slots) != len(self.grants):
            raise ValueError("Approval grant slots must be unique")
        return self

    def material_changed(self, fingerprint: str) -> ApprovalState:
        """Advance lifetime context even when earlier content is restored."""
        if fingerprint == self.material_fingerprint:
            return self
        return ApprovalState.model_validate(
            {
                **self.model_dump(),
                "version": self.version + 1,
                "context_generation": self.context_generation + 1,
                "material_fingerprint": fingerprint,
            }
        )

    def register_target(self, target_id: str, name: str, revision: str) -> ApprovalState:
        previous = next((target for target in self.targets if target.id == target_id), None)
        target = StoredApprovalTarget(
            id=target_id,
            name=name,
            revision=revision,
            generation=(previous.generation + (previous.revision != revision)) if previous else 1,
        )
        if previous == target:
            return self
        return ApprovalState.model_validate(
            {
                **self.model_dump(),
                "version": self.version + 1,
                "targets": [item.model_dump() for item in self.targets if item.id != target_id]
                + [target.model_dump()],
            }
        )


def load_approval_state(event: TicketEvent | None, *, fingerprint: str) -> ApprovalState:
    """Only an absent event creates state; unreadable existing state raises."""
    if event is None:
        return ApprovalState(
            lineage=uuid.uuid4().hex,
            version=0,
            context_generation=1,
            material_fingerprint=fingerprint,
        )
    if event.kind != "approval_state":
        raise ValueError("Expected an approval-state event")
    return ApprovalState.model_validate(event.payload["state"])


def _check_json_values(value: object) -> None:
    if isinstance(value, dict):
        for key, child in value.items():
            if not isinstance(key, str):
                raise ValueError("Approval state keys must be text")
            _check_json_values(child)
    elif isinstance(value, list):
        for child in value:
            _check_json_values(child)
    elif value is not None and type(value) not in (str, bool, int, float):
        raise ValueError("Approval state must contain only JSON values")


def encode_approval_state(payload: dict[str, Any], *, max_bytes: int) -> bytes:
    """Encode a complete JSON snapshot within the caller's UTF-8 byte budget.

    The caller validates its schema and the final encrypted storage envelope.
    Encoding alone establishes neither actor provenance nor approval authority.
    """
    if type(max_bytes) is not int or max_bytes <= 0:
        raise ValueError("Approval state byte budget must be a positive integer")
    if not isinstance(payload, dict):
        raise ValueError("Approval state must be a JSON object")
    try:
        _check_json_values(payload)
        encoded = json.dumps(
            payload, sort_keys=True, separators=(",", ":"), ensure_ascii=False, allow_nan=False
        ).encode("utf-8")
    except (ValueError, TypeError, RecursionError, UnicodeError) as exc:
        raise ValueError("Approval state must contain valid UTF-8 JSON with text keys") from exc
    if len(encoded) > max_bytes:
        raise ValueError(f"Approval state exceeds its {max_bytes}-byte budget")
    return encoded
