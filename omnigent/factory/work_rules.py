"""Versioned Factory work rules, kept separate from ticket action enforcement.

The settings API and advisory policy readers share this document. Ticket filing,
classification authority and stage moves remain independent of it. Start rules
are guidance text. Approval conditions are configurable. Signer authority remains separate.
"""

from __future__ import annotations

import hashlib
import json
import logging
from collections.abc import Mapping
from dataclasses import dataclass
from functools import lru_cache
from typing import Annotated, Any, Literal
from uuid import uuid4

from pydantic import (
    AfterValidator,
    BaseModel,
    ConfigDict,
    Field,
    TypeAdapter,
    ValidationError,
    field_validator,
    model_validator,
)

from omnigent.errors import ErrorCode, OmnigentError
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
# Storage only. A legacy settings writer replaces work_rules but preserves its siblings.
_APPROVALS_KEY = "work_rules_approvals"
RETIRED_KINDS_KEY = "work_rules_retired_kinds"
WORK_RULES_MAX_KINDS = 32
WORK_RULES_MAX_STORED = 12_000
START_INSTRUCTIONS_MAX_BYTES = 512
Requirement = Literal["approved", "product-ok", "risk-ok", "owner-ok"]


class _Rule(BaseModel):
    model_config = ConfigDict(extra="forbid", strict=True, frozen=True)


class ApprovalCondition(_Rule):
    """All filters in one condition must match. An empty kind list means any kind."""

    kinds: list[str] = Field(default_factory=list, max_length=WORK_RULES_MAX_KINDS)
    requester: Literal["any", "owner", "non_owner", "external"] = "any"
    risk: bool | None = None


APPROVAL_NAMES = {
    "approved": "Technical review",
    "product-ok": "Product approval",
    "risk-ok": "Risk approval",
    "owner-ok": "Owner approval",
}


class ApprovalRule(_Rule):
    """Stable decision identity, independent of display name and applicability."""

    key: str = Field(default="", pattern=r"^(approved|product-ok|risk-ok|owner-ok|[0-9a-f]{32})?$")
    name: str = Field(min_length=1, max_length=80)
    enabled: bool = True
    required: bool = False
    when: list[ApprovalCondition] = Field(min_length=1, max_length=8)


def _distinct_approvals(rules: list[ApprovalRule]) -> list[ApprovalRule]:
    names: set[str] = set()
    keys: set[str] = set()
    for rule in rules:
        name = rule.name.strip().casefold()
        if not name or name in names or (rule.key and rule.key in keys):
            raise ValueError("give each approval a distinct name and key")
        names.add(name)
        keys.add(rule.key)
    return rules


ApprovalList = Annotated[
    list[ApprovalRule], Field(max_length=20), AfterValidator(_distinct_approvals)
]


class LandingProfile(_Rule):
    """An explicit landing decision and its cumulative sign-off requirements."""

    allowed: bool
    requires: list[Requirement] = Field(default_factory=list, max_length=4)

    @model_validator(mode="after")
    def _requirements(self) -> LandingProfile:
        if len(set(self.requires)) != len(self.requires):
            raise ValueError("requires must not repeat a sign-off")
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

    format: Annotated[int, Field(ge=1, le=2)]
    approvals: ApprovalList | None = None
    kinds: list[KindRule] = Field(min_length=1, max_length=WORK_RULES_MAX_KINDS)

    @model_validator(mode="after")
    def _registry(self) -> WorkRules:
        ids = [kind.id for kind in self.kinds]
        if len(set(ids)) != len(ids):
            raise ValueError("kind IDs must be unique")
        if (self.format == 2) != (self.approvals is not None):
            raise ValueError("format 2 requires an explicit approval list, which can be empty")
        for kind in self.kinds:
            for profile in (kind.land.owner, kind.land.non_owner):
                if profile is None:
                    continue
                if self.format == 1 and "approved" not in profile.requires:
                    raise ValueError("legacy profiles must include approved")
                if self.format == 2 and profile.requires:
                    raise ValueError("set requirements only in work_rules.approvals")
        for rule in self.approvals or ():
            for condition in rule.when:
                if not set(condition.kinds) <= set(ids):
                    raise ValueError("choose registered ticket kinds")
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
            if self.format == 1 and _landing_weakened(_builtin_landing(kind_id), kind.land):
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
        return self.model_dump(mode="json", exclude={"approvals"} if self.format == 1 else set())

    def approval_rules(self) -> list[ApprovalRule]:
        """Translate legacy per-requester requirements, including implicit defaults."""
        if self.approvals is not None:
            return self.approvals
        result = []
        for key, name in APPROVAL_NAMES.items():
            conditions = []
            if key == "approved":
                conditions.append(ApprovalCondition())
            elif key == "risk-ok":
                conditions.append(ApprovalCondition(risk=True))
            elif key == "owner-ok":
                conditions.append(ApprovalCondition(requester="external"))
            if key != "approved":
                for requester in ("owner", "non_owner"):
                    kinds = [
                        kind.id
                        for kind in self.kinds
                        if (profile := getattr(kind.land, requester)) and key in profile.requires
                    ]
                    if kinds:
                        conditions.append(ApprovalCondition(kinds=kinds, requester=requester))
            result.append(
                ApprovalRule(
                    key=key,
                    name=name,
                    required=True,
                    enabled=bool(conditions),
                    when=conditions or [ApprovalCondition()],
                )
            )
        return result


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


def _exceeds_storage_limit(part: object) -> bool:
    return len(json.dumps(part, separators=(",", ":"))) > WORK_RULES_MAX_STORED


def validate_work_rules(document: object, *, draft: bool = False) -> WorkRules:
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
    if not draft and any(not rule.key for rule in rules.approvals or ()):
        raise OmnigentError("Missing stored approval key", code=ErrorCode.INVALID_INPUT)
    # Legacy writers can grow the registry independently of the approval list.
    registry = rules.document()
    approvals = registry.pop("approvals", None)
    if _exceeds_storage_limit(registry) or _exceeds_storage_limit(approvals):
        raise OmnigentError(
            f"Invalid work_rules: shorten the registry or approval list to fit "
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


def work_rules_fingerprint(settings: Mapping[str, Any]) -> str:
    """Identify the saved registry independently of JSON key order and other settings."""
    document = settings.get(WORK_RULES_SETTING)
    if _APPROVALS_KEY in settings:
        document = [document, settings[_APPROVALS_KEY]]
    if RETIRED_KINDS_KEY in settings:
        document = [document, settings[RETIRED_KINDS_KEY]]
    return hashlib.sha256(json.dumps(document, sort_keys=True).encode()).hexdigest()


def project_work_rules(settings: Mapping[str, Any]) -> WorkRules | InvalidWorkRules:
    """Read versioned policy without breaking project reads or granting fallback authority."""
    if WORK_RULES_SETTING not in settings and _APPROVALS_KEY not in settings:
        return default_work_rules()
    try:
        stored = validate_work_rules(settings.get(WORK_RULES_SETTING))
        if _APPROVALS_KEY in settings:
            document = stored.document()
            # The v1 requirements are for legacy readers only. An empty list is authoritative.
            document.update(format=2, approvals=settings[_APPROVALS_KEY])
            for kind in document["kinds"]:
                for profile in kind["land"].values():
                    if profile:
                        profile["requires"] = []
            stored = validate_work_rules(document)
        if retired := settings.get(RETIRED_KINDS_KEY):
            return _active_rules(stored, set(retired))
        return stored
    except OmnigentError as exc:
        _log_invalid(work_rules_fingerprint(settings)[:16])
        return InvalidWorkRules(
            f"{exc}; the owner must repair work_rules with a complete valid document. "
            "Without a valid prior policy, every profile must be blocked, require all four "
            "sign-offs, and use file_by=owner; relaxing requirements needs the later reset flow"
        )


def _active_rules(stored: WorkRules, retired: set[str]) -> WorkRules:
    """Older editors can reference the blocked rows they see. Never widen a filter to all kinds."""
    document = stored.document()
    document["kinds"] = [kind for kind in document["kinds"] if kind["id"] not in retired]
    for rule in document.get("approvals", []):
        conditions = []
        for condition in rule["when"]:
            if condition["kinds"]:
                condition["kinds"] = [key for key in condition["kinds"] if key not in retired]
                if not condition["kinds"]:
                    continue
            conditions.append(condition)
        if not conditions:
            rule["enabled"] = False
        rule["when"] = conditions or [{}]
    return validate_work_rules(document)


def check_work_rules_change(
    settings: Mapping[str, Any], document: object
) -> dict[str, Any] | None:
    """Check a policy replacement under the project lock, preserving explicit gates."""
    if document is None:
        if WORK_RULES_SETTING not in settings:
            return None
        raise OmnigentError(
            "Removing work_rules needs the later reset flow; keep the existing document",
            code=ErrorCode.CONFLICT,
        )
    before = project_work_rules(settings)
    after = validate_work_rules(document, draft=True)
    retired = set(settings.get(RETIRED_KINDS_KEY, ()))
    if retired.intersection(kind.id for kind in after.kinds):
        raise OmnigentError("Removed ticket kind IDs cannot be reused", code=ErrorCode.CONFLICT)
    if len(after.kinds) + len(retired) > WORK_RULES_MAX_KINDS:
        raise OmnigentError(
            f"The {WORK_RULES_MAX_KINDS}-kind limit includes removed kinds.",
            code=ErrorCode.INVALID_INPUT,
        )
    if isinstance(before, WorkRules) and before.approvals is not None and after.approvals is None:
        raise OmnigentError("Keep the current approval rules", code=ErrorCode.CONFLICT)
    if after.approvals is not None:
        known = (
            {r.key for r in before.approval_rules()} if isinstance(before, WorkRules) else set()
        )
        # Built-ins retain their reserved label identity. Deleted custom IDs never return.
        if any(
            r.key and r.key not in APPROVAL_NAMES and r.key not in known for r in after.approvals
        ):
            raise OmnigentError("Unknown approval key", code=ErrorCode.INVALID_INPUT)
        saved = after.document()
        for rule in saved["approvals"]:
            rule["key"] = rule["key"] or uuid4().hex
            rule["name"] = rule["name"].strip()
        after = validate_work_rules(saved)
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
        return after.document()
    for old in before.kinds:
        new = next((kind for kind in after.kinds if kind.id == old.id), None)
        if (
            new is None
            or (after.format == 1 and _landing_weakened(old.land, new.land))
            or (
                after.format == 2
                and any(
                    previous and (current is None or (not previous.allowed and current.allowed))
                    for previous, current in (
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

    return after.document()


def landing_policy(
    kind_id: str, requested_by: str | None, owner: str | None, settings: Mapping[str, Any]
) -> tuple[LandingProfile, str | None]:
    """The exact requester-class profile, with a blocking diagnostic for unusable policy."""
    rules = project_work_rules(settings)
    blocked = LandingProfile(allowed=False, requires=["approved"])
    if isinstance(rules, InvalidWorkRules):
        return blocked, rules.error
    if normalize_kind(kind_id) in settings.get(RETIRED_KINDS_KEY, ()):
        return blocked, "This ticket kind was removed. Choose an active kind before landing."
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
        if isinstance(rules, WorkRules) and rules.format == 2:
            if (
                kind.land.owner.allowed != default.owner.allowed
                or not kind.land.non_owner
                or not default.non_owner
                or kind.land.non_owner.allowed != default.non_owner.allowed
            ):
                return False
            continue
        if _landing_weakened(kind.land, default) or _landing_weakened(default, kind.land):
            return False
    return True


def _repair_approvals(settings: dict[str, Any], kinds: set[str]) -> None:
    """Distinguish corrupt storage from an incomplete replacement registry."""
    try:
        rules = TypeAdapter(ApprovalList).validate_python(settings[_APPROVALS_KEY], strict=True)
    except ValidationError:
        rules = None
    referenced = {kind for rule in rules or () for cond in rule.when for kind in cond.kinds}
    if (
        rules is None
        or any(not rule.key for rule in rules)
        or any(not is_kind_id(kind) for kind in referenced)
        or len(referenced.union(V1_KINDS)) > WORK_RULES_MAX_KINDS
        or _exceeds_storage_limit([rule.model_dump(mode="json") for rule in rules])
    ):
        del settings[_APPROVALS_KEY]
        return
    conflicts = []
    for rule in rules:
        missing = {kind for condition in rule.when for kind in condition.kinds} - kinds
        if missing:
            conflicts.append(f"{rule.name}: {', '.join(sorted(missing))}")
    if conflicts:
        raise OmnigentError(
            "Restore the ticket kinds used by these approvals: " + "; ".join(conflicts),
            code=ErrorCode.CONFLICT,
        )


class TicketKindChange(_Rule):
    """Add by display name or explicitly remove by stable ID under the work rules lock."""

    action: Literal["add", "remove"]
    value: str = Field(min_length=1, max_length=80)


def _change_kind(settings: dict[str, Any], change: TicketKindChange) -> None:
    rules = project_work_rules(settings)
    if isinstance(rules, InvalidWorkRules):
        raise OmnigentError(rules.error, code=ErrorCode.CONFLICT)
    document = rules.document()
    kinds = document["kinds"]
    if change.action == "add":
        name = change.value.strip()
        if not name or any(
            kind.name.strip().casefold() == name.casefold() for kind in rules.kinds
        ):
            raise OmnigentError("Choose a distinct ticket kind name", code=ErrorCode.INVALID_INPUT)
        # Kind IDs can appear in the plain filter column. Keep user text out of them.
        kind = KindRule(id=f"kind-{uuid4().hex}", name=name).model_dump(mode="json")
        if rules.format == 2:
            kind["land"]["owner"]["requires"] = []
        kinds.append(kind)
        store_work_rules(settings, document)
        return

    target = change.value
    if target in V1_KINDS or not any(kind.id == target for kind in rules.kinds):
        raise OmnigentError("Only custom ticket kinds can be removed", code=ErrorCode.CONFLICT)
    affected = [
        rule.name
        for rule in rules.approvals or ()
        if any(target in condition.kinds for condition in rule.when)
    ]
    if affected:
        raise OmnigentError(
            "Remove this kind from these approvals first: " + ", ".join(affected),
            code=ErrorCode.CONFLICT,
        )
    # Old servers allow default owner landing on unknown kinds. Keep a blocked row
    # that their normal no-relaxation checks protect across full settings writes.
    registry = validate_work_rules(settings[WORK_RULES_SETTING]).document()
    registry["kinds"] = [
        _blocked_kind(target) if kind["id"] == target else kind for kind in registry["kinds"]
    ]
    settings[WORK_RULES_SETTING] = validate_work_rules(registry).document()
    settings[RETIRED_KINDS_KEY] = [*settings.get(RETIRED_KINDS_KEY, ()), target]


def _blocked_kind(kind_id: str) -> dict[str, Any]:
    blocked = LandingProfile(
        allowed=False, requires=["approved", "product-ok", "risk-ok", "owner-ok"]
    )
    return KindRule(
        id=kind_id,
        name="Removed kind",
        file_by="owner",
        land=LandingRules(owner=blocked, non_owner=blocked),
    ).model_dump(mode="json")


def store_work_rules(settings: dict[str, Any], document: object) -> None:
    """Persist one owner edit atomically while keeping a readable legacy registry."""
    if isinstance(document, TicketKindChange):
        _change_kind(settings, document)
        return
    saved = check_work_rules_change(settings, document)
    if saved is None:
        return
    if saved["format"] == 2:
        # Retain each prior profile's requirements on old servers. Newly configured
        # profiles start with their legacy defaults. Never infer them from custom rules.
        prior = (
            validate_work_rules(settings[WORK_RULES_SETTING])
            if WORK_RULES_SETTING in settings
            else default_work_rules()
        )
        profiles = {kind.id: kind.land for kind in prior.kinds}
        approvals = saved.pop("approvals")
        saved["format"] = 1
        for kind in saved["kinds"]:
            defaults = _builtin_landing(kind["id"])
            previous = profiles.get(kind["id"], defaults)
            for requester, profile in kind["land"].items():
                if profile is not None:
                    old = getattr(previous, requester)
                    profile["requires"] = (
                        old.requires
                        if old and old.requires
                        else getattr(defaults, requester).requires
                    )
        validate_work_rules(saved)
        settings[_APPROVALS_KEY] = approvals
    elif _APPROVALS_KEY in settings:
        _repair_approvals(settings, {kind["id"] for kind in saved["kinds"]})
    if retired := settings.get(RETIRED_KINDS_KEY):
        saved["kinds"].extend(_blocked_kind(kind_id) for kind_id in retired)
        validate_work_rules(saved)
    settings[WORK_RULES_SETTING] = saved
