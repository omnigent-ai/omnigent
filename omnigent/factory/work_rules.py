"""Versioned Factory work rules, kept separate from ticket action enforcement.

The settings API exposes this document, but ticket filing, classification, stage
moves and the advisory landing helper retain their existing behavior. Start rules
are guidance text. Sign-off authority and risk/outside-requester gates are never
configurable here.
"""

from __future__ import annotations

import json
from collections.abc import Mapping
from typing import Annotated, Any, Literal

from pydantic import (
    BaseModel,
    ConfigDict,
    Field,
    ValidationError,
    field_validator,
    model_validator,
)

from omnigent.errors import ErrorCode, OmnigentError
from omnigent.factory.ticket_kinds import DEFAULT_KINDS, is_kind_id

WORK_RULES_SETTING = "work_rules"
WORK_RULES_MAX_KINDS = 32
WORK_RULES_MAX_STORED = 12_000
START_INSTRUCTIONS_MAX_BYTES = 512
Requirement = Literal["approved", "product-ok", "risk-ok", "owner-ok"]


class _Rule(BaseModel):
    model_config = ConfigDict(extra="forbid", strict=True, frozen=True)


class LandingProfile(_Rule):
    """An explicit landing decision and its cumulative sign-off requirements."""

    allowed: bool
    requires: list[Requirement] = Field(min_length=1, max_length=4)

    @model_validator(mode="after")
    def _requirements(self) -> LandingProfile:
        if len(set(self.requires)) != len(self.requires):
            raise ValueError("requires must not repeat a sign-off")
        if "approved" not in self.requires:
            raise ValueError("requires must include approved; review cannot be disabled")
        return self


class LandingRules(_Rule):
    """Null non_owner means unconfigured, which blocks non-owner landing."""

    owner: LandingProfile = Field(
        default_factory=lambda: LandingProfile(allowed=True, requires=["approved"])
    )
    non_owner: LandingProfile | None = None


def _builtin_landing(kind: str) -> LandingRules:
    # Sign-off authorization imports the runtime, which also owns settings storage.
    from omnigent.factory.signoffs import FEATURE_KIND, KINDS

    return LandingRules(
        non_owner=LandingProfile(
            allowed=kind in KINDS,
            requires=["approved", "product-ok"] if kind == FEATURE_KIND else ["approved"],
        )
    )


class StartRules(_Rule):
    """Guidance for starting work; this text grants no permission or sign-off."""

    instructions: str = Field(default="", max_length=START_INSTRUCTIONS_MAX_BYTES)

    @field_validator("instructions")
    @classmethod
    def _byte_limit(cls, value: str) -> str:
        if len(value.encode()) > START_INSTRUCTIONS_MAX_BYTES:
            raise ValueError(
                f"start instructions must fit in {START_INSTRUCTIONS_MAX_BYTES} bytes"
            )
        return value


class KindRule(_Rule):
    """A stable kind label, its display name and separate start/landing rules."""

    id: str = Field(min_length=1, max_length=64)
    name: str = Field(min_length=1, max_length=80)
    file_by: Literal["existing_editors", "owner"] = "existing_editors"
    start: StartRules = Field(default_factory=StartRules)
    land: LandingRules = Field(default_factory=LandingRules)

    @model_validator(mode="before")
    @classmethod
    def _builtin_defaults(cls, value: Any) -> Any:
        if isinstance(value, dict) and value.get("id") in DEFAULT_KINDS and "land" not in value:
            return {**value, "land": _builtin_landing(value["id"]).model_dump()}
        return value

    @field_validator("id")
    @classmethod
    def _identifier(cls, value: str) -> str:
        if not is_kind_id(value):
            raise ValueError("use a lowercase kind ID matching [a-z][a-z0-9_-]{0,63}")
        return value

    @field_validator("name")
    @classmethod
    def _name(cls, value: str) -> str:
        if not value.strip():
            raise ValueError("name must not be blank")
        return value


class WorkRules(_Rule):
    """One complete registry; unknown versions and fields never fall back to defaults."""

    format: Annotated[int, Field(ge=1, le=1)]
    kinds: list[KindRule] = Field(min_length=1, max_length=WORK_RULES_MAX_KINDS)

    @model_validator(mode="after")
    def _registry(self) -> WorkRules:
        ids = [kind.id for kind in self.kinds]
        if len(set(ids)) != len(ids):
            raise ValueError("kind IDs must be unique")
        for kind_id in DEFAULT_KINDS:
            if kind_id not in ids:
                raise ValueError(
                    f"keep built-in kind {kind_id}; removal needs the later reset flow"
                )
            kind = self.kind(kind_id)
            if _landing_weakened(_builtin_landing(kind_id), kind.land):
                raise ValueError(
                    f"kind {kind_id} lowers built-in requirements; use the later reset flow"
                )
        return self

    def kind(self, kind_id: str) -> KindRule:
        """Find a policy kind, refusing an unknown ID without changing ticket labels."""
        for kind in self.kinds:
            if kind.id == kind_id:
                return kind
        raise OmnigentError(
            f"Unknown work_rules kind {kind_id!r}; choose a configured kind ID",
            code=ErrorCode.INVALID_INPUT,
        )

    def document(self) -> dict[str, Any]:
        """The canonical JSON document used by settings storage and API reads."""
        return self.model_dump(mode="json")


def _profile_weakened(before: LandingProfile | None, after: LandingProfile | None) -> bool:
    if before is None:
        # Only an unconfigured custom kind permits a first profile selection.
        return False
    return (
        after is None
        or (not before.allowed and after.allowed)
        or not set(before.requires) <= set(after.requires)
    )


def _landing_weakened(before: LandingRules, after: LandingRules) -> bool:
    return _profile_weakened(before.owner, after.owner) or _profile_weakened(
        before.non_owner, after.non_owner
    )


def validate_work_rules(document: object) -> WorkRules:
    """Validate a complete document, naming the field to repair on failure."""
    try:
        rules = WorkRules.model_validate(document)
    except ValidationError as exc:
        error = exc.errors()[0]
        where = ".".join(str(part) for part in error["loc"])
        message = error["msg"].removeprefix("Value error, ")
        raise OmnigentError(
            f"Invalid work_rules{f' at {where}' if where else ''}: {message}",
            code=ErrorCode.INVALID_INPUT,
        ) from exc
    if len(json.dumps(rules.document(), separators=(",", ":"))) > WORK_RULES_MAX_STORED:
        raise OmnigentError(
            f"Invalid work_rules: shorten names or start instructions to fit "
            f"{WORK_RULES_MAX_STORED} stored characters; non-ASCII text takes more room",
            code=ErrorCode.INVALID_INPUT,
        )
    return rules


def default_work_rules() -> WorkRules:
    """Describe today's nine kinds without changing filing or landing enforcement."""
    return WorkRules(
        format=1,
        kinds=[KindRule(id=kind, name=kind.title()) for kind in DEFAULT_KINDS],
    )


def project_work_rules(settings: Mapping[str, Any]) -> WorkRules:
    """Defaults only when absent; malformed stored policy is an actionable refusal."""
    if WORK_RULES_SETTING not in settings:
        return default_work_rules()
    return validate_work_rules(settings[WORK_RULES_SETTING])


def check_work_rules_change(settings: Mapping[str, Any], document: object) -> None:
    """Check a policy replacement under the project lock, preserving explicit gates."""
    if document is None:
        if WORK_RULES_SETTING not in settings:
            return
        raise OmnigentError(
            "Removing work_rules needs the later reset flow; keep the existing document",
            code=ErrorCode.CONFLICT,
        )
    before = project_work_rules(settings)
    after = validate_work_rules(document)
    for old in before.kinds:
        new = next((kind for kind in after.kinds if kind.id == old.id), None)
        if (
            new is None
            or _landing_weakened(old.land, new.land)
            or (old.file_by == "owner" and new.file_by != "owner")
        ):
            raise OmnigentError(
                f"Changing kind {old.id} lowers its requirements; a relaxing change "
                "needs the later reset flow",
                code=ErrorCode.CONFLICT,
            )
