"""Project-selected human sign-offs, stored in existing Factory settings."""

from __future__ import annotations

import hashlib
import json
import re
from collections.abc import Mapping
from typing import Any

from pydantic import BaseModel, ConfigDict, Field, ValidationError, field_validator

from omnigent.errors import ErrorCode, OmnigentError
from omnigent.server.auth import LEVEL_EDIT, LEVEL_MANAGE, LEVEL_READ

SIGN_OFFS_SETTING = "sign_offs"
_RESERVED = frozenset(
    {
        "approved",
        "risk",
        "kind",
        "needs-human",
        "assignee",
        "waiting",
        "gate-ok",
        "priority",
        "question",
        "agent",
        "slack-thread",
    }
)
_ID = re.compile(r"[a-z][a-z0-9_-]{0,31}")


class Givers(BaseModel):
    model_config = ConfigDict(extra="forbid", strict=True, frozen=True)
    managers: bool = False
    people: list[str] = Field(default_factory=list, max_length=20)

    @field_validator("people")
    @classmethod
    def _people(cls, people: list[str]) -> list[str]:
        if len(set(people)) != len(people) or any(
            not person.strip() or len(person) > 128 for person in people
        ):
            raise ValueError("people must be distinct sign-in IDs of at most 128 characters")
        return people


class SignOff(BaseModel):
    model_config = ConfigDict(extra="forbid", strict=True, frozen=True)
    id: str
    name: str = Field(min_length=1, max_length=40)
    givers: Givers
    required_when_label: str | None = Field(default=None, min_length=1, max_length=64)
    required_for_outside_requesters: bool = False
    commit_bound: bool = False

    @field_validator("id")
    @classmethod
    def _id(cls, value: str) -> str:
        if not _ID.fullmatch(value) or value in _RESERVED or value.startswith("approved-"):
            raise ValueError("use a non-reserved lowercase sign-off ID of at most 32 characters")
        return value

    @field_validator("name", "required_when_label")
    @classmethod
    def _text(cls, value: str | None) -> str | None:
        if value is not None and (not value.strip() or value != value.strip()):
            raise ValueError("text must be nonblank without surrounding whitespace")
        return value


_DEFAULTS: list[dict[str, Any]] = [
    {
        "id": "risk-ok",
        "name": "Risk OK",
        "givers": {"managers": True},
        "required_when_label": "risk",
    },
    {"id": "product-ok", "name": "Product OK", "givers": {"managers": True}},
    {
        "id": "owner-ok",
        "name": "Owner OK",
        "givers": {"managers": False},
        "commit_bound": True,
        "required_for_outside_requesters": True,
    },
    {"id": "push-ok", "name": "Push OK", "givers": {"managers": True}},
]


def validate_sign_offs(value: object) -> list[SignOff]:
    """Validate the entire list; an explicit empty list selects no human gates."""
    try:
        if not isinstance(value, list) or len(value) > 8:
            raise ValueError("use a list of at most 8 sign-offs")
        entries = [SignOff.model_validate(item) for item in value]
        ids = [entry.id for entry in entries]
        if len(set(ids)) != len(ids):
            raise ValueError("sign-off IDs must be unique")
        if any(
            entry.required_when_label in ids or entry.required_when_label in (_RESERVED - {"risk"})
            for entry in entries
        ):
            raise ValueError("a sign-off cannot use another sign-off as its trigger label")
        return entries
    except (ValidationError, ValueError) as exc:
        raise OmnigentError(f"Invalid sign_offs: {exc}", code=ErrorCode.INVALID_INPUT) from exc


def sign_off_list(settings: Mapping[str, Any] | None = None) -> list[SignOff]:
    """Read all entries, falling back to today's defaults on any unreadable list."""
    try:
        return validate_sign_offs((settings or {}).get(SIGN_OFFS_SETTING, _DEFAULTS))
    except OmnigentError:
        return validate_sign_offs(_DEFAULTS)


def configured_sign_offs(settings: Mapping[str, Any]) -> bool:
    """Whether a valid explicit list selects the project's human gates."""
    if SIGN_OFFS_SETTING not in settings:
        return False
    try:
        validate_sign_offs(settings[SIGN_OFFS_SETTING])
        return True
    except OmnigentError:
        return False


def may_give(entry: SignOff, *, owner: bool, user_id: str | None, level: int) -> bool:
    """Authority for a person whose current project membership has been resolved."""
    return owner or (
        level >= (LEVEL_EDIT if entry.commit_bound else LEVEL_READ)
        and (user_id in entry.givers.people or (entry.givers.managers and level >= LEVEL_MANAGE))
    )


def needs_provenance(entry: SignOff) -> bool:
    """Legacy grants count only when the configured entry accepts their historical authority."""
    legacy = next((item for item in _DEFAULTS if item["id"] == entry.id), None)
    return (
        legacy is None
        or (legacy["givers"]["managers"] and not entry.givers.managers)
        or (entry.commit_bound and not legacy.get("commit_bound", False))
    )


def default_sign_offs(settings: Mapping[str, Any] | None) -> bool:
    """Whether the effective list has exactly the historical entries and authority."""
    return sign_off_list(settings) == sign_off_list()


def sign_off_fingerprint(settings: Mapping[str, Any]) -> str:
    """Optimistic precondition for the two settings edited together by the sign-off editor."""
    policy = {key: settings.get(key) for key in (SIGN_OFFS_SETTING, "work_rules")}
    return hashlib.sha256(json.dumps(policy, sort_keys=True).encode()).hexdigest()
