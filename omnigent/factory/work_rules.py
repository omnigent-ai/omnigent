"""Versioned Factory work rules, kept separate from ticket action enforcement.

The settings API and policy readers share this document. Legacy format keeps its
cumulative protections. Explicit policies pair visible requirements with selected
human authority; ticket filing and stage moves remain independent of approvals.
"""

from __future__ import annotations

import hashlib
import json
import logging
import uuid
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
from omnigent.factory.approval_policy import (
    ApprovalDefinition,
    ApprovalRequirement,
)
from omnigent.factory.ticket_kinds import (
    DEFAULT_KINDS,
    DEFAULT_LANDING_KINDS,
    is_kind_id,
    normalize_kind,
)
from omnigent.stores.project_store import FACTORY_APPROVAL_HISTORY_KEY

# Version 1's required registry stays stable when later versions add built-ins.
V1_KINDS = ("feature", "bug", "chore", "design", "docs", "ops", "fix", "perf", "ux")
_logger = logging.getLogger(__name__)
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
            if _landing_weakened(_builtin_landing(kind_id), kind.land):
                raise ValueError(
                    f"kind {kind_id} lowers built-in requirements; use the later reset flow"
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


class ApprovalLandingProfile(_Rule):
    """Landing allowance, independent of owner-selected approval requirements."""

    allowed: bool

    @property
    def requires(self) -> tuple[()]:
        return ()


class ApprovalLandingRules(_Rule):
    owner: ApprovalLandingProfile
    non_owner: ApprovalLandingProfile | None


class ApprovalKind(_Rule):
    id: str = Field(min_length=1, max_length=64)
    name: str = Field(min_length=1, max_length=80)
    file_by: Literal["existing_editors", "owner"] = "existing_editors"
    start: StartRules = Field(default_factory=StartRules)
    land: ApprovalLandingRules

    _identifier = field_validator("id")(KindRule._identifier.__func__)
    _name = field_validator("name")(KindRule._name.__func__)


class ApprovalWorkRules(_Rule):
    """Explicit policy; historic names have no built-in meaning.

    Every format and grant consumer must preserve/check the server-owned 32-hex
    policy_lineage as well as monotonic revisions. Access removal at capacity may
    rotate lineage without increasing a counter. Unknown-format maintenance keeps
    this field and all unknown fields; supported repair must never revive history.
    """

    format: Literal[2]
    kinds: list[ApprovalKind] = Field(min_length=1, max_length=WORK_RULES_MAX_KINDS)
    approvals: list[ApprovalDefinition] = Field(max_length=16)
    requirements: list[ApprovalRequirement] = Field(max_length=32)
    retired_approval_ids: list[str] = Field(default_factory=list, max_length=32)
    save_revision: int = Field(default=0, ge=0)
    semantic_revision: int = Field(default=0, ge=0)
    authority_generation: int = Field(default=0, ge=0)
    policy_lineage: str = Field(default="", max_length=32)

    @model_validator(mode="after")
    def _references(self) -> ApprovalWorkRules:
        kinds = {kind.id for kind in self.kinds}
        approvals = {approval.id for approval in self.approvals}
        if len(kinds) != len(self.kinds) or len(approvals) != len(self.approvals):
            raise ValueError("kind and approval IDs must be unique")
        if len({row.id for row in self.requirements}) != len(self.requirements):
            raise ValueError("requirement IDs must be unique")
        retired = set(self.retired_approval_ids)
        if len(retired) != len(self.retired_approval_ids) or retired & approvals:
            raise ValueError("retired approval IDs must be distinct and cannot be reused")
        if any(not is_kind_id(identifier) for identifier in retired):
            raise ValueError("retired approval IDs must be stable lowercase IDs")
        for row in self.requirements:
            if row.approval_id not in approvals or not set(row.when.kinds) <= kinds:
                raise ValueError("every requirement must reference configured approvals and kinds")
        return self

    def kind(self, kind_id: str) -> ApprovalKind:
        for kind in self.kinds:
            if kind.id == normalize_kind(kind_id):
                return kind
        raise OmnigentError(f"Unknown work_rules kind {kind_id!r}", code=ErrorCode.INVALID_INPUT)

    @property
    def error(self) -> None:
        return None

    def document(self) -> dict[str, Any]:
        return self.model_dump(mode="json")


def work_rules_fingerprint(settings: Mapping[str, Any]) -> str:
    """Keep legacy validators stable and include explicit approval revisions."""
    if not claims_approval_policy(settings):
        return hashlib.sha256(
            json.dumps(settings.get(WORK_RULES_SETTING), sort_keys=True).encode()
        ).hexdigest()
    stored = (
        {WORK_RULES_SETTING: settings[WORK_RULES_SETTING]}
        if WORK_RULES_SETTING in settings
        else {}
    )
    return hashlib.sha256(
        json.dumps(stored, sort_keys=True, separators=(",", ":")).encode()
    ).hexdigest()


def approval_semantics(rules: ApprovalWorkRules) -> dict[str, Any]:
    document = rules.document()
    for key in ("save_revision", "semantic_revision", "authority_generation", "policy_lineage"):
        document.pop(key)
    for item in document["approvals"]:
        item.pop("name")
    for kind in document["kinds"]:
        kind.pop("name")
        kind.pop("start")
    return document


def has_approval_policy_format(document: object) -> bool:
    """Whether stored metadata claims approval-era history, even when invalid."""
    return (
        isinstance(document, Mapping)
        and type(document.get("format")) is int
        and document["format"] >= 2
    )


def claims_approval_policy(settings: Mapping[str, Any]) -> bool:
    """A historical conversion cannot fall back to legacy approval authority."""
    return FACTORY_APPROVAL_HISTORY_KEY in settings or has_approval_policy_format(
        settings.get(WORK_RULES_SETTING)
    )


def _approval_history_issue(settings: Mapping[str, Any]) -> str | None:
    if claims_approval_policy(settings) and not has_approval_policy_format(
        settings.get(WORK_RULES_SETTING)
    ):
        return "Converted approval history is unavailable; the owner must save an explicit policy"
    return None


def prepare_approval_work_rules(
    settings: Mapping[str, Any], document: object
) -> ApprovalWorkRules:
    """Assign server-controlled monotonic revisions and preserve retired approval IDs."""
    after = validate_work_rules(document)
    if not isinstance(after, ApprovalWorkRules):
        raise OmnigentError("Expected explicit approval work_rules", code=ErrorCode.INVALID_INPUT)
    before = project_work_rules(settings)
    stored = settings.get(WORK_RULES_SETTING)
    if has_approval_policy_format(stored) and not isinstance(before, ApprovalWorkRules):
        raise OmnigentError(
            "Unsupported or damaged approval history cannot be reset; upgrade or repair it",
            code=ErrorCode.CONFLICT,
        )
    if isinstance(before, ApprovalWorkRules):
        if (
            not before.policy_lineage
            or min(before.semantic_revision, before.save_revision, before.authority_generation) < 1
        ):
            raise OmnigentError(
                "Approval policy history is unavailable; it cannot be reset",
                code=ErrorCode.CONFLICT,
            )
        old_ids = {item.id for item in before.approvals}
        new_ids = {item.id for item in after.approvals}
        retired = set(before.retired_approval_ids) | (old_ids - new_ids)
        if new_ids & set(before.retired_approval_ids):
            raise OmnigentError("Retired approval IDs cannot be reused", code=ErrorCode.CONFLICT)
        values = after.document()
        values["retired_approval_ids"] = sorted(retired)
        normalized = ApprovalWorkRules.model_validate(values)
        values.update(
            retired_approval_ids=sorted(retired),
            save_revision=before.save_revision + 1,
            semantic_revision=before.semantic_revision
            + (approval_semantics(before) != approval_semantics(normalized)),
            authority_generation=before.authority_generation,
            policy_lineage=before.policy_lineage,
        )
    else:
        values = after.document()
        values.update(
            save_revision=1,
            semantic_revision=1,
            authority_generation=1,
            policy_lineage=uuid.uuid4().hex,
        )
    prepared = validate_work_rules(values)
    assert isinstance(prepared, ApprovalWorkRules)
    return prepared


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


def validate_work_rules(document: object) -> WorkRules | ApprovalWorkRules:
    """Validate a complete document, naming the field to repair on failure."""
    try:
        model = (
            ApprovalWorkRules
            if isinstance(document, Mapping)
            and type(document.get("format")) is int
            and document["format"] == 2
            else WorkRules
        )
        rules = model.model_validate(document)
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


def _stored_work_rules(document: object) -> WorkRules | ApprovalWorkRules:
    rules = validate_work_rules(document)
    if isinstance(rules, ApprovalWorkRules) and (
        min(rules.save_revision, rules.semantic_revision, rules.authority_generation) < 1
        or len(rules.policy_lineage) != 32
        or any(character not in "0123456789abcdef" for character in rules.policy_lineage)
    ):
        raise OmnigentError(
            "Stored approval policy history is unavailable", code=ErrorCode.INVALID_INPUT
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


@dataclass(frozen=True)
class WorkRulesState:
    """Stored policy state, without treating missing or unreadable policy as empty."""

    status: Literal[
        "unconfigured", "legacy", "configured", "explicit_empty", "unsupported", "invalid"
    ]
    rules: WorkRules | ApprovalWorkRules | None = None
    error: str | None = None


def inspect_work_rules(settings: Mapping[str, Any]) -> WorkRulesState:
    """Parse stored policy without selecting defaults or enabling a future format."""
    if issue := _approval_history_issue(settings):
        return WorkRulesState(status="invalid", error=issue)
    if WORK_RULES_SETTING not in settings:
        return WorkRulesState(status="unconfigured")
    document = settings[WORK_RULES_SETTING]
    version = document.get("format") if isinstance(document, Mapping) else None
    if type(version) is int and version > 2:
        return WorkRulesState(
            status="unsupported",
            error=f"Unsupported work_rules format {version}; policy evaluation is unavailable",
        )
    try:
        rules = _stored_work_rules(document)
    except OmnigentError as exc:
        return WorkRulesState(status="invalid", error=exc.message)
    return WorkRulesState(
        status=("configured" if rules.requirements else "explicit_empty")
        if isinstance(rules, ApprovalWorkRules)
        else "legacy",
        rules=rules,
    )


@lru_cache(maxsize=128)
def _log_invalid(fingerprint: str) -> None:
    _logger.warning(
        "Stored Factory work_rules is invalid; owner repair is required (%s)", fingerprint
    )


def project_work_rules(
    settings: Mapping[str, Any],
) -> WorkRules | ApprovalWorkRules | InvalidWorkRules:
    """Read versioned policy without breaking project reads or granting fallback authority."""
    if issue := _approval_history_issue(settings):
        return InvalidWorkRules(issue)
    if WORK_RULES_SETTING not in settings:
        return default_work_rules()
    document = settings[WORK_RULES_SETTING]
    try:
        return _stored_work_rules(document)
    except OmnigentError as exc:
        _log_invalid(work_rules_fingerprint(settings)[:16])
        if has_approval_policy_format(document):
            return InvalidWorkRules(
                f"{exc}; approval evaluation is unavailable. Preserve its history "
                "and use a supported policy; ordinary labels cannot substitute for grants."
            )
        return InvalidWorkRules(
            f"{exc}; the owner must repair work_rules with a complete valid document. "
            "Without a valid prior policy, every profile must be blocked, require all four "
            "sign-offs, and use file_by=owner; relaxing requirements needs the later reset flow"
        )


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
    stored = settings.get(WORK_RULES_SETTING)
    if has_approval_policy_format(stored) and not isinstance(before, ApprovalWorkRules):
        raise OmnigentError(
            "Unsupported approval history cannot be overwritten", code=ErrorCode.CONFLICT
        )
    after = validate_work_rules(document)
    if isinstance(after, ApprovalWorkRules):
        return
    if isinstance(before, ApprovalWorkRules):
        raise OmnigentError(
            "Explicit approval policy cannot be overwritten by legacy work_rules",
            code=ErrorCode.CONFLICT,
        )
    if isinstance(before, InvalidWorkRules):
        if any(
            kind.file_by != "owner"
            or any(
                profile is None
                or profile.allowed
                or set(profile.requires) != {"approved", "product-ok", "risk-ok", "owner-ok"}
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
            or _landing_weakened(old.land, new.land)
            or (old.file_by == "owner" and new.file_by != "owner")
        ):
            raise OmnigentError(
                f"Changing kind {old.id} lowers its requirements; a relaxing change "
                "needs the later reset flow",
                code=ErrorCode.CONFLICT,
            )


def landing_policy(
    kind_id: str, requested_by: str | None, owner: str | None, settings: Mapping[str, Any]
) -> tuple[LandingProfile | ApprovalLandingProfile, str | None]:
    """The exact requester-class profile, with a blocking diagnostic for unusable policy."""
    rules = project_work_rules(settings)
    blocked = LandingProfile(allowed=False, requires=["approved"])
    if isinstance(rules, InvalidWorkRules):
        return blocked, rules.error
    if isinstance(rules, ApprovalWorkRules):
        try:
            kind = rules.kind(kind_id)
        except OmnigentError:
            return blocked, "Choose a configured ticket kind"
        profile = kind.land.owner if requested_by == owner else kind.land.non_owner
        if profile is None or not profile.allowed:
            return blocked, "Work rules block landing for this kind and requester"
        return blocked, "Use the trusted ticket approval evaluation for configured requirements"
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
    if (
        isinstance(rules, ApprovalWorkRules)
        or rules.error
        or {kind.id for kind in rules.kinds} != set(V1_KINDS)
    ):
        return False
    for kind in rules.kinds:
        default = _builtin_landing(kind.id)
        if _landing_weakened(kind.land, default) or _landing_weakened(default, kind.land):
            return False
    return True
