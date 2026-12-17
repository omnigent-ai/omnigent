"""Versioned Factory work rules, kept separate from ticket action enforcement.

The settings API and advisory policy readers share this document. Ticket filing,
classification authority and stage moves remain independent of it. Start rules
are guidance text. Sign-off authority and risk/outside-requester gates are never
configurable here.
"""

from __future__ import annotations

import hashlib
import json
import logging
from collections.abc import Mapping
from dataclasses import dataclass
from functools import lru_cache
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
from omnigent.factory.sign_off_config import configured_sign_offs, sign_off_list
from omnigent.factory.ticket_kinds import (
    DEFAULT_KINDS,
    DEFAULT_LANDING_KINDS,
    is_kind_id,
    normalize_kind,
)

# Version 1's required registry stays stable when later versions add built-ins.
V1_KINDS = ("feature", "bug", "chore", "design", "docs", "ops", "fix", "perf", "ux")
_logger = logging.getLogger(__name__)
WORK_RULES_SETTING = "work_rules"
WORK_RULES_MAX_KINDS = 32
WORK_RULES_MAX_STORED = 12_000
START_INSTRUCTIONS_MAX_BYTES = 512
Requirement = Annotated[str, Field(pattern=r"^[a-z][a-z0-9_-]{0,31}$")]


class _Rule(BaseModel):
    model_config = ConfigDict(extra="forbid", strict=True, frozen=True)


class LandingProfile(_Rule):
    """An explicit landing decision and its cumulative sign-off requirements."""

    allowed: bool
    requires: list[Requirement] = Field(min_length=1, max_length=9)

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
    return LandingRules(
        non_owner=LandingProfile(
            allowed=kind in DEFAULT_LANDING_KINDS,
            requires=["approved", "product-ok"] if kind == "feature" else ["approved"],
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
        if isinstance(value, dict) and value.get("id") in V1_KINDS and "land" not in value:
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
        for kind_id in V1_KINDS:
            if kind_id not in ids:
                raise ValueError(
                    f"keep built-in kind {kind_id}; removal needs the later reset flow"
                )
            kind = self.kind(kind_id)
            if kind.land.non_owner is None:
                raise ValueError(
                    f"kind {kind_id} is missing land.non_owner; keep an explicit profile"
                )
        return self

    def kind(self, kind_id: str) -> KindRule:
        """Find a policy kind, refusing an unknown ID without changing ticket labels."""
        for kind in self.kinds:
            if kind.id == normalize_kind(kind_id):
                return kind
        raise OmnigentError(
            f"Unknown work_rules kind {kind_id!r}; choose a configured kind ID",
            code=ErrorCode.INVALID_INPUT,
        )

    @property
    def error(self) -> None:
        return None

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


class WorkRulesValidationError(OmnigentError):
    """A semantic work-rule failure reported as request validation by HTTP routes."""


class BuiltinLandingFloorError(WorkRulesValidationError):
    """A legacy work-rule document removes a built-in landing requirement."""


def validate_work_rules(document: object, *, configurable: bool = False) -> WorkRules:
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
    if not configurable:
        for kind in rules.kinds:
            if kind.id in V1_KINDS and _landing_weakened(_builtin_landing(kind.id), kind.land):
                raise BuiltinLandingFloorError(
                    f"Invalid work_rules: kind {kind.id} lowers built-in requirements; "
                    "use the later reset flow",
                    code=ErrorCode.INVALID_INPUT,
                )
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
        kinds=[
            KindRule(id=kind, name="UX" if kind == "ux" else kind.title())
            for kind in DEFAULT_KINDS
        ],
    )


@dataclass(frozen=True)
class InvalidWorkRules:
    """Readable invalid settings, with no usable landing policy."""

    error: str
    kinds: tuple[KindRule, ...] = ()

    def document(self) -> None:
        return None


@lru_cache(maxsize=128)
def _log_invalid(fingerprint: str) -> None:
    _logger.warning(
        "Stored Factory work_rules is invalid; owner repair is required (%s)", fingerprint
    )


def project_work_rules(settings: Mapping[str, Any]) -> WorkRules | InvalidWorkRules:
    """Read versioned policy without breaking project reads or granting fallback authority."""
    if WORK_RULES_SETTING not in settings and not configured_sign_offs(settings):
        return default_work_rules()
    document = settings.get(WORK_RULES_SETTING, default_work_rules().document())
    try:
        rules = validate_work_rules(document, configurable=configured_sign_offs(settings))
        allowed = {"approved", *(entry.id for entry in sign_off_list(settings))}
        for kind in rules.kinds:
            if any(
                profile is not None and set(profile.requires) - allowed
                for profile in (kind.land.owner, kind.land.non_owner)
            ):
                raise OmnigentError(
                    f"Invalid work_rules: kind {kind.id} requires a sign-off outside sign_offs; "
                    "update work_rules first",
                    code=ErrorCode.INVALID_INPUT,
                )
        return rules
    except OmnigentError as exc:
        fingerprint = hashlib.sha256(json.dumps(document, sort_keys=True).encode()).hexdigest()[
            :16
        ]
        _log_invalid(fingerprint)
        return InvalidWorkRules(
            f"{exc}; the owner must repair work_rules with a complete valid document. "
            "Without a valid prior policy, every profile must be blocked, require all four "
            "sign-offs, and use file_by=owner; relaxing requirements needs the later reset flow"
        )


def check_work_rules_change(
    settings: Mapping[str, Any],
    document: object,
    *,
    sign_off_settings: Mapping[str, Any] | None = None,
) -> None:
    """Check a policy replacement under the project lock, preserving explicit gates."""
    if document is None:
        if WORK_RULES_SETTING not in settings:
            return
        raise OmnigentError(
            "Removing work_rules needs the later reset flow; keep the existing document",
            code=ErrorCode.CONFLICT,
        )
    before = project_work_rules(settings)
    configurable = configured_sign_offs(
        sign_off_settings if sign_off_settings is not None else settings
    )
    after = validate_work_rules(document, configurable=configurable)
    if isinstance(before, InvalidWorkRules):
        required = (
            {"approved", *(entry.id for entry in sign_off_list(sign_off_settings or settings))}
            if configurable
            else {"approved", "product-ok", "risk-ok", "owner-ok"}
        )
        if any(
            kind.file_by != "owner"
            or any(
                profile is None or profile.allowed or set(profile.requires) != required
                for profile in (kind.land.owner, kind.land.non_owner)
            )
            for kind in after.kinds
        ):
            raise OmnigentError(before.error, code=ErrorCode.CONFLICT)
        return
    for old in before.kinds:
        new = next((kind for kind in after.kinds if kind.id == old.id), None)
        if (
            new is None
            or (
                _landing_weakened(old.land, new.land)
                if not configurable
                else any(
                    previous is not None
                    and (replacement is None or (not previous.allowed and replacement.allowed))
                    for previous, replacement in (
                        (old.land.owner, new.land.owner),
                        (old.land.non_owner, new.land.non_owner),
                    )
                )
            )
            or (old.file_by == "owner" and new.file_by != "owner")
        ):
            raise OmnigentError(
                f"Changing kind {old.id} lowers its requirements; a relaxing change "
                "needs the later reset flow",
                code=ErrorCode.CONFLICT,
            )


def landing_policy(
    kind_id: str, requested_by: str | None, owner: str | None, settings: Mapping[str, Any]
) -> tuple[LandingProfile, str | None]:
    """The exact requester-class profile, with a blocking diagnostic for unusable policy."""
    rules = project_work_rules(settings)
    blocked = LandingProfile(allowed=False, requires=["approved"])
    if isinstance(rules, InvalidWorkRules):
        return blocked, rules.error
    explicit = WORK_RULES_SETTING in settings and not has_default_landing(settings)
    try:
        kind = rules.kind(kind_id)
    except OmnigentError:
        if not explicit:
            return LandingProfile(allowed=requested_by == owner, requires=["approved"]), None
        return (
            blocked,
            f"Unknown work_rules kind {normalize_kind(kind_id)!r}; ask the owner to configure it",
        )
    profile = kind.land.owner if requested_by == owner else kind.land.non_owner
    if profile is None:
        return blocked, f"Kind {kind.id!r} has no owner-chosen non-owner landing profile"
    issue = (
        f"Work rules block landing kind {kind.id!r} for this requester"
        if explicit and not profile.allowed
        else None
    )
    return profile, issue


def has_default_landing(settings: Mapping[str, Any]) -> bool:
    """Whether the registry has the original profiles, independent of names and start text."""
    rules = project_work_rules(settings)
    if rules.error or {kind.id for kind in rules.kinds} != set(V1_KINDS):
        return False
    for kind in rules.kinds:
        default = _builtin_landing(kind.id)
        if _landing_weakened(kind.land, default) or _landing_weakened(default, kind.land):
            return False
    return True
