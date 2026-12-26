"""Versioned Factory work rules, kept separate from ticket action enforcement.

The settings API and advisory policy readers share this document. Ticket filing,
classification authority and stage moves remain independent of it. Start rules
are guidance text. Approval conditions are configurable.
"""

from __future__ import annotations

import hashlib
import json
import logging
from collections.abc import Collection, Mapping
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
from omnigent.factory.stages import STAGES_MAX, StageId, project_stages, review_stage
from omnigent.factory.ticket_kinds import (
    is_kind_id,
    normalize_kind,
)

SOFTWARE_KINDS = ("feature", "bug", "chore", "design", "docs", "ops", "fix", "perf", "ux")
_logger = logging.getLogger(__name__)
WORK_RULES_SETTING = "work_rules"
# Storage only. A legacy settings writer replaces work_rules but preserves its siblings.
_APPROVALS_KEY = "work_rules_approvals"
RETIRED_KINDS_KEY = "work_rules_retired_kinds"
WORK_RULES_MAX_KINDS = 32
MAX_APPROVALS = 20
OWNER_CONFIRMATION_KEY = hashlib.sha256(b"factory-saved-requester-restrictions").hexdigest()[:32]
WORK_RULES_MAX_STORED = 12_000
START_INSTRUCTIONS_MAX_BYTES = 512


def approval_id_input(value: Any) -> Any:
    # Deprecated key request alias; remove in 0.30.0. Equal id and key pass for round-trips.
    if isinstance(value, dict) and "key" in value:
        if "id" in value and value["id"] != value["key"]:
            raise ValueError("id and key must match when both are sent")
        value = dict(value)
        value["id"] = value.pop("key")
    return value


def reject_legacy_work_rules_edit(document: object) -> None:
    # Deprecated format-2 editor reload response; remove in 0.30.0.
    if isinstance(document, dict) and document.get("format") == 2:
        raise OmnigentError(
            "Reload the approvals editor before saving work rules", code=ErrorCode.CONFLICT
        )


class _Rule(BaseModel):
    model_config = ConfigDict(extra="forbid", strict=True, frozen=True)


class LabelFilter(_Rule):
    key: str = Field(min_length=1, max_length=64)
    value: str | None = Field(default=None, max_length=256)
    exclude: bool = False

    def matches(self, values: Mapping[str, str]) -> bool:
        found = self.key in values and (self.value is None or values[self.key] == self.value)
        return found != self.exclude


class ApprovalCondition(_Rule):
    """All filters in one condition must match. An empty kind list means any kind."""

    kinds: list[str] = Field(default_factory=list, max_length=WORK_RULES_MAX_KINDS)
    stages: list[StageId] = Field(default_factory=list, max_length=STAGES_MAX)
    no_kind: bool = False
    requester: Literal["any", "owner", "non_owner", "external"] = "any"
    risk: bool | None = None
    labels: list[LabelFilter] | None = Field(
        default=None, max_length=20, exclude_if=lambda value: value is None
    )

    @model_validator(mode="after")
    def _label_keys(self) -> ApprovalCondition:
        from omnigent.factory.signoffs import SIGN_OFFS
        from omnigent.factory.stall import NEEDS_HUMAN_LABEL, WAITING_LABEL

        keys = [item.key for item in self.labels or ()]
        if any(key in SIGN_OFFS or key in (NEEDS_HUMAN_LABEL, WAITING_LABEL) for key in keys):
            raise ValueError("Sign-offs, needs-human and waiting cannot be approval filters")
        if self.risk is not None:
            keys.append("risk")
        if any(key.strip() != key for key in keys) or len(set(keys)) != len(keys):
            raise ValueError("Choose each label once and trim surrounding whitespace")
        return self


APPROVAL_NAMES = {
    "approved": "Technical review",
    "product-ok": "Product approval",
    "risk-ok": "Risk approval",
    "owner-ok": "Owner approval",
}


class Approvers(_Rule):
    """Any one selected person or exact project role may approve."""

    roles: list[Literal["owner", "manager", "editor"]] = Field(default_factory=list, max_length=3)
    members: list[Annotated[str, Field(min_length=1, max_length=128)]] = Field(
        default_factory=list, max_length=20
    )
    revision: str = Field(default="", pattern="^([a-f0-9]{32})?$")

    @model_validator(mode="after")
    def check_choices(self) -> Approvers:
        if not self.roles and not self.members:
            raise ValueError("select at least one approver")
        if len(set(self.roles)) != len(self.roles) or len(set(self.members)) != len(self.members):
            raise ValueError("choose each approver once")
        return self


class _ApprovalFields(_Rule):
    """Fields shared by current and stored legacy approvals."""

    name: str = Field(min_length=1, max_length=80)
    ask_at: Literal["start", "completion"] = "completion"
    approvers: Approvers | None = Field(default=None, exclude_if=lambda value: value is None)
    when: list[ApprovalCondition] = Field(min_length=1, max_length=8)


class ApprovalRule(_ApprovalFields):
    """Stable decision identity, independent of display name and applicability."""

    id: str = Field(default="", pattern=r"^(approved|product-ok|risk-ok|owner-ok|[0-9a-f]{32})?$")

    @model_validator(mode="before")
    @classmethod
    def _identity_alias(cls, value: Any) -> Any:
        # Deprecated enabled/required request aliases, true only; remove in 0.30.0.
        value = approval_id_input(value)
        if isinstance(value, dict) and ("enabled" in value or "required" in value):
            if value.get("enabled", True) is not True or value.get("required", True) is not True:
                raise ValueError("Optional approvals were removed; send only required approvals")
            value = {
                key: item for key, item in value.items() if key not in ("enabled", "required")
            }
        return value


class _LegacyApprovalRule(_ApprovalFields):
    key: str = Field(pattern=r"^(approved|product-ok|risk-ok|owner-ok|[0-9a-f]{32})$")
    enabled: bool = True
    required: bool = False

    @field_validator("when", mode="before")
    @classmethod
    def _legacy_conditions(cls, value: Any) -> Any:
        if isinstance(value, list) and any(
            isinstance(item, dict) and "stages" in item for item in value
        ):
            raise ValueError("Legacy approval conditions cannot contain stages")
        return value

    def current(self) -> ApprovalRule:
        return ApprovalRule.model_validate(
            {
                **self.model_dump(exclude={"key", "enabled", "required"}),
                "id": self.key,
            }
        )


def _distinct_approvals(rules: list[ApprovalRule]) -> list[ApprovalRule]:
    names: set[str] = set()
    keys: set[str] = set()
    for rule in rules:
        name = rule.name.strip().casefold()
        if not name or name in names or (rule.id and rule.id in keys):
            raise ValueError("give each approval a distinct name and id")
        names.add(name)
        keys.add(rule.id)
    if len(rules) > MAX_APPROVALS and OWNER_CONFIRMATION_KEY not in keys:
        raise ValueError("at most 20 approvals plus converted owner confirmation")
    return rules


ApprovalList = Annotated[
    list[ApprovalRule], Field(max_length=MAX_APPROVALS + 1), AfterValidator(_distinct_approvals)
]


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
    """A stable kind label, its display name and optional instructions."""

    id: str = Field(min_length=1, max_length=64)
    name: str = Field(min_length=1, max_length=80)
    start: StartRules = Field(default_factory=StartRules)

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


class RoleKind(_Rule):
    """A retained kind or a new kind awaiting its server-assigned identity."""

    id: str | None = None
    name: str = Field(min_length=1, max_length=80)
    start: StartRules = Field(default_factory=StartRules)


class RoleWorkRules(_Rule):
    """The complete registry submitted by the Lead."""

    format: Literal[3]
    kinds: list[RoleKind] = Field(max_length=WORK_RULES_MAX_KINDS)
    approvals: ApprovalList


@dataclass(frozen=True)
class RoleWorkRulesEdit:
    rules: RoleWorkRules
    allow_loosening: bool = False


class WorkRulesNeedOwner(OmnigentError):
    """A valid edit that needs the owner's acceptance before it can be saved."""

    def __init__(self, reasons: list[str], *, changes: list[str] | None = None) -> None:
        self.reasons = reasons
        self.changes = changes or []
        super().__init__(" ".join(reasons), code=ErrorCode.FORBIDDEN)


def _approver_choices(rule: ApprovalRule) -> tuple[set[str], set[str]] | None:
    if rule.approvers is None:
        return None
    return set(rule.approvers.roles), set(rule.approvers.members)


def _approval_change_parts(
    old: ApprovalRule, new: ApprovalRule, *, include_additions: bool = False
) -> list[str]:
    parts = []
    if old.name.strip() != new.name.strip():
        parts.append(f"renames it to “{new.name.strip()}”")
    previous = [condition.model_dump(mode="json") for condition in old.when]
    conditions = [condition.model_dump(mode="json") for condition in new.when]
    if any(condition not in conditions for condition in previous):
        parts.append("removes or edits a condition")
    elif include_additions and any(condition not in previous for condition in conditions):
        parts.append("adds a condition")
    if _approver_choices(old) != _approver_choices(new):
        parts.append(f"changes who approves to {_approver_names(new.approvers)}")
    if old.ask_at != new.ask_at:
        parts.append("changes when it's asked")
    return parts


def _approver_names(approvers: Approvers | None) -> str:
    choices = [*approvers.roles, *approvers.members] if approvers else []
    return ", ".join(choices) if choices else "the owner only"


def approval_loosenings(before: list[ApprovalRule], after: list[ApprovalRule]) -> list[str]:
    """Keep existing requirements and leave sign-off authority changes to the owner."""
    previous = {rule.id: rule for rule in before}
    submitted = {rule.id: rule for rule in after if rule.id}
    reasons = []
    for old in before:
        new = submitted.get(old.id)
        if new is None:
            reasons.append(f"Removes the approval “{old.name}”.")
            continue
        parts = _approval_change_parts(old, new)
        if parts:
            reasons.append(f"Changes the approval “{old.name}”: {'; '.join(parts)}.")
    for new in after:
        if new.id and new.id in previous:
            continue
        if new.id in APPROVAL_NAMES:
            reasons.append(f"Adds the built-in approval “{new.name.strip()}”.")
        if new.approvers is not None:
            reasons.append(
                f"Adds the approval “{new.name.strip()}” with chosen approvers: "
                f"{_approver_names(new.approvers)}."
            )
    return reasons


def _gated_kinds(rules: WorkRules) -> set[str]:
    """Kinds a condition singles out, by its kind list or a ``kind`` label filter's value."""
    from omnigent.factory.signoffs import KIND_LABEL

    registered = {kind.id for kind in rules.kinds}
    gated: set[str] = set()
    for rule in rules.approvals:
        for condition in rule.when:
            gated.update(condition.kinds)
            for item in condition.labels or ():
                if item.key == KIND_LABEL and item.value is not None:
                    gated.update(registered - {item.value} if item.exclude else {item.value})
    return gated


def kind_loosenings(before: WorkRules, kinds: Collection[KindRule | RoleKind]) -> list[str]:
    """Preserve names people use to file tickets subject to kind-specific approvals."""
    gated = _gated_kinds(before)
    submitted = {kind.id: kind for kind in kinds if kind.id is not None}
    names = {kind.name.strip().casefold(): kind.id for kind in kinds}
    reasons = []
    for old in before.kinds:
        if old.id not in gated:
            continue
        name = old.name.strip()
        new = submitted.get(old.id)
        if new is None:
            # A later edit could re-add the name under a new id the approval doesn't match.
            reasons.append(f"Removes the kind “{name}”, which an approval names.")
        elif new.name.strip() != name:
            reasons.append(
                f"Renames the kind “{name}”, which an approval names, to “{new.name.strip()}”."
            )
        if name.casefold() in names and names[name.casefold()] != old.id:
            reasons.append(
                f"Gives “{name}”, the name of a kind an approval names, to a different kind."
            )
    return reasons


def work_rules_changes(before: WorkRules, after: RoleWorkRules) -> list[str]:
    """Describe an edit against its locked base, with at most forty display lines."""
    changes = []
    previous_kinds = {kind.id: kind for kind in before.kinds}
    submitted_kinds = {kind.id for kind in after.kinds if kind.id is not None}
    for kind in after.kinds:
        old = previous_kinds.get(kind.id) if kind.id is not None else None
        name = kind.name.strip()
        if old is None:
            changes.append(f"Adds the kind “{name}”.")
            continue
        if old.name.strip() != name:
            changes.append(f"Renames the kind “{old.name.strip()}” to “{name}”.")
        if old.start != kind.start:
            changes.append(f"Edits “{name}”'s start instructions.")
    for kind in before.kinds:
        if kind.id not in submitted_kinds:
            changes.append(f"Removes the kind “{kind.name.strip()}”.")
    previous_approvals = {rule.id: rule for rule in before.approvals}
    submitted_approvals = {rule.id for rule in after.approvals if rule.id}
    for rule in after.approvals:
        old = previous_approvals.get(rule.id) if rule.id else None
        if old is None:
            approved_by = (
                f", approved by {_approver_names(rule.approvers)}" if rule.approvers else ""
            )
            changes.append(f"Adds the approval “{rule.name.strip()}”{approved_by}.")
        elif parts := _approval_change_parts(old, rule, include_additions=True):
            changes.append(f"Changes the approval “{old.name}”: {'; '.join(parts)}.")
    for rule in before.approvals:
        if rule.id not in submitted_approvals:
            changes.append(f"Removes the approval “{rule.name}”.")
    if len(changes) > 40:
        return [*changes[:39], f"{len(changes) - 39} more changes."]
    return changes


class WorkRules(_Rule):
    """One complete registry; unknown versions and fields never fall back to defaults."""

    format: Literal[3]
    approvals: ApprovalList
    kinds: list[KindRule] = Field(max_length=WORK_RULES_MAX_KINDS)

    @model_validator(mode="after")
    def _registry(self) -> WorkRules:
        ids = [kind.id for kind in self.kinds]
        if len(set(ids)) != len(ids):
            raise ValueError("kind IDs must be unique")
        for rule in self.approvals or ():
            for condition in rule.when:
                if condition.no_kind and condition.kinds:
                    raise ValueError("choose no kind or specific kinds")
                if not set(condition.kinds) <= set(ids):
                    raise ValueError("choose registered ticket kinds")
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

    def api_document(self) -> dict[str, Any]:
        document = self.document()
        # Deprecated response aliases; remove in 0.30.0.
        for rule in document["approvals"]:
            rule.update(key=rule["id"], enabled=True, required=True)
        return document

    def approval_rules(self) -> list[ApprovalRule]:
        return self.approvals


class _LegacyWorkRules(_Rule):
    format: Literal[2]
    kinds: list[KindRule] = Field(max_length=WORK_RULES_MAX_KINDS)
    approvals: list[_LegacyApprovalRule] = Field(max_length=MAX_APPROVALS + 1)

    @model_validator(mode="after")
    def _registry(self) -> _LegacyWorkRules:
        # Validate every entry before optional approvals are removed.
        validate_work_rules(
            {
                "format": 3,
                "kinds": [kind.model_dump() for kind in self.kinds],
                "approvals": [rule.current().model_dump() for rule in self.approvals],
            }
        )
        if _approvals_too_large(self.approvals):
            raise ValueError("Legacy approval list exceeds its storage limit")
        return self


def _exceeds_storage_limit(part: object) -> bool:
    return len(json.dumps(part, separators=(",", ":"))) > WORK_RULES_MAX_STORED


def _approvals_too_large(rules: list[ApprovalRule] | list[_LegacyApprovalRule]) -> bool:
    # Measure the original payload without the fixed timing and No-kind defaults.
    regular = []
    for rule in rules:
        identity = rule.id if isinstance(rule, ApprovalRule) else rule.key
        if identity == OWNER_CONFIRMATION_KEY:
            if _exceeds_storage_limit(rule.model_dump()):
                return True
            continue
        data = rule.model_dump()
        if rule.ask_at == "completion":
            del data["ask_at"]
        for condition in data["when"]:
            if not condition["stages"]:
                del condition["stages"]
            if not condition["no_kind"]:
                del condition["no_kind"]
        regular.append(data)
    return _exceeds_storage_limit(regular)


def _check_work_rules_size(rules: WorkRules | RoleWorkRules) -> None:
    registry = rules.model_dump(exclude={"approvals"})
    if _exceeds_storage_limit(registry) or _approvals_too_large(rules.approvals):
        raise OmnigentError(
            f"Invalid work_rules: shorten the registry or approval list to fit "
            f"{WORK_RULES_MAX_STORED} stored characters; non-ASCII text takes more room",
            code=ErrorCode.INVALID_INPUT,
        )


def validate_work_rules(document: object, *, draft: bool = False) -> WorkRules:
    """Validate a complete document, naming the field to repair on failure."""
    if draft:
        reject_legacy_work_rules_edit(document)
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
    if not draft and any(not rule.id for rule in rules.approvals or ()):
        raise OmnigentError("Missing stored approval id", code=ErrorCode.INVALID_INPUT)
    if not draft and any(
        rule.approvers and not rule.approvers.revision for rule in rules.approvals
    ):
        raise OmnigentError("Missing approver revision", code=ErrorCode.INVALID_INPUT)
    _check_work_rules_size(rules)
    return rules


def default_work_rules() -> WorkRules:
    return WorkRules(format=3, kinds=[], approvals=[])


def software_template(settings: Mapping[str, Any] | None = None) -> WorkRules:
    settings = settings or {}
    reviewed = review_stage(settings, project_stages(settings))
    conditions = {
        "approved": ApprovalCondition(
            stages=[reviewed.id] if reviewed and not reviewed.is_complete else []
        ),
        "product-ok": ApprovalCondition(kinds=["feature"], requester="non_owner"),
        "risk-ok": ApprovalCondition(risk=True),
        "owner-ok": ApprovalCondition(requester="external"),
    }
    return WorkRules(
        format=3,
        kinds=[
            KindRule(id=kind, name="UX" if kind == "ux" else kind.title())
            for kind in SOFTWARE_KINDS
        ],
        approvals=[
            ApprovalRule(id=key, name=APPROVAL_NAMES[key], when=[condition])
            for key, condition in conditions.items()
        ],
    )


@dataclass(frozen=True)
class InvalidWorkRules:
    """Invalid stored settings remain visible for owner repair."""

    error: str
    kinds: tuple[KindRule, ...] = ()

    def document(self) -> None:
        return None

    def api_document(self) -> None:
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


def _active_approvals(saved: object, retired: set[str]) -> list[ApprovalRule]:
    """A removed filter must never become an all-ticket requirement."""
    legacy = TypeAdapter(list[_LegacyApprovalRule]).validate_python(saved, strict=True)
    active = []
    for item in legacy:
        if not item.required:
            continue
        rule = item.current()
        conditions = []
        for condition in rule.when:
            ids = [key for key in condition.kinds if key not in retired]
            if ids or not condition.kinds:
                conditions.append(condition.model_copy(update={"kinds": ids}))
        if conditions:
            active.append(rule.model_copy(update={"when": conditions}))
    return active


def _saved_profiles(stored: dict[str, Any], settings: Mapping[str, Any]) -> dict[str, Any]:
    """Translate saved requester restrictions once, without changing unsaved projects."""
    retired = set(settings.get(RETIRED_KINDS_KEY, ()))
    active = [kind for kind in stored["kinds"] if kind["id"] not in retired]
    kinds = [{k: v for k, v in kind.items() if k not in ("land", "file_by")} for kind in active]
    if _APPROVALS_KEY in settings:
        approvals = _active_approvals(settings[_APPROVALS_KEY], retired)
    else:
        approvals = software_template(settings).approvals
        for rule in approvals[1:]:
            if rule.id == "product-ok":
                rule.when.clear()
            for requester in ("owner", "non_owner"):
                ids = [
                    kind["id"]
                    for kind in active
                    if rule.id in (kind["land"][requester] or {}).get("requires", [])
                ]
                if ids:
                    rule.when.append(ApprovalCondition(requester=requester, kinds=ids))

    restrictions = []
    for requester in ("owner", "non_owner"):
        blocked = [
            kind["id"] for kind in active if not (kind["land"][requester] or {}).get("allowed")
        ]
        if blocked:
            restrictions.append(ApprovalCondition(requester=requester, kinds=blocked))
    if restrictions:
        owner_rule = next((rule for rule in approvals if rule.id == "owner-ok"), None)
        if owner_rule and len(owner_rule.when) + len(restrictions) <= 8:
            owner_rule.when.extend(restrictions)
            if _approvals_too_large(approvals):
                del owner_rule.when[-len(restrictions) :]
            else:
                restrictions = []
        if restrictions:
            # Keep any separately configured commit rule and its decisions intact.
            names = {rule.name.strip().casefold() for rule in approvals}
            name = "Project owner confirmation"
            suffix = 1
            while name.casefold() in names:
                suffix += 1
                name = f"Project owner confirmation ({suffix})"
            approvals.append(
                ApprovalRule(
                    id=OWNER_CONFIRMATION_KEY,
                    name=name,
                    when=restrictions,
                )
            )
    return {
        "format": 3,
        "kinds": kinds,
        "approvals": [rule.model_dump() for rule in approvals if rule.when],
    }


def project_work_rules(settings: Mapping[str, Any]) -> WorkRules | InvalidWorkRules:
    """Read versioned policy without breaking project reads or granting fallback authority."""
    if WORK_RULES_SETTING not in settings and _APPROVALS_KEY not in settings:
        return default_work_rules()
    try:
        stored = settings.get(WORK_RULES_SETTING)
        if isinstance(stored, dict) and stored.get("format") == 1:
            stored = _saved_profiles(stored, settings)
        elif isinstance(stored, dict) and stored.get("format") == 2:
            _LegacyWorkRules.model_validate(stored)
            stored = {
                **stored,
                "format": 3,
                "approvals": [
                    rule.model_dump() for rule in _active_approvals(stored["approvals"], set())
                ],
            }
        rules = validate_work_rules(stored)
        stages = project_stages(settings)
        reviewed = review_stage(settings, stages)
        active_stages = {stage.id for stage in stages.stages if not stage.is_complete}
        converting = settings.get(WORK_RULES_SETTING, {}).get("format") in (1, 2)
        approvals = []
        for rule in rules.approvals:
            conditions = []
            for condition in rule.when:
                stage_ids = (
                    [reviewed.id]
                    if converting
                    and rule.id == "approved"
                    and reviewed
                    and reviewed.id in active_stages
                    else [stage_id for stage_id in condition.stages if stage_id in active_stages]
                )
                conditions.append(condition.model_copy(update={"stages": stage_ids}))
            approvals.append(rule.model_copy(update={"when": conditions}))
        return rules.model_copy(update={"approvals": approvals})
    except (OmnigentError, ValidationError, KeyError, TypeError, AttributeError):
        _log_invalid(work_rules_fingerprint(settings)[:16])
        return InvalidWorkRules(
            "Invalid work_rules. Ask the project owner to repair the configuration."
        )


def check_work_rules_change(
    settings: Mapping[str, Any],
    document: object,
    *,
    owner: bool = True,
    added_kinds: Collection[str] = (),
) -> dict[str, Any]:
    before = project_work_rules(settings)
    after = validate_work_rules(document, draft=True)
    if not owner and (not isinstance(before, WorkRules) or before.approvals != after.approvals):
        raise OmnigentError("Only the project owner can edit approvals", code=ErrorCode.FORBIDDEN)
    known = {r.id for r in before.approvals} if isinstance(before, WorkRules) else set()
    if any(r.id and r.id not in APPROVAL_NAMES and r.id not in known for r in after.approvals):
        raise OmnigentError("Unknown approval id", code=ErrorCode.INVALID_INPUT)
    previous = {kind.id: kind.name.strip().casefold() for kind in before.kinds}
    names = [kind.name.strip().casefold() for kind in after.kinds]
    for kind, name in zip(after.kinds, names, strict=True):
        if previous.get(kind.id) != name and names.count(name) > 1:
            raise OmnigentError("Choose a distinct ticket kind name", code=ErrorCode.INVALID_INPUT)
    existing = set(previous)
    if isinstance(before, InvalidWorkRules) and owner:
        raw = settings.get(WORK_RULES_SETTING)
        if isinstance(raw, dict) and isinstance(raw.get("kinds"), list):
            existing.update(
                kind["id"]
                for kind in raw["kinds"]
                if isinstance(kind, dict) and isinstance(kind.get("id"), str)
            )
    if any(
        kind.id not in existing
        and kind.id not in added_kinds
        and (not owner or kind.id not in SOFTWARE_KINDS)
        for kind in after.kinds
    ):
        raise OmnigentError("Add a ticket kind by name", code=ErrorCode.INVALID_INPUT)
    active_stages = {
        stage.id for stage in project_stages(settings).stages if not stage.is_complete
    }
    for rule in after.approvals:
        for condition in rule.when:
            if not set(condition.stages) <= active_stages:
                raise OmnigentError(
                    "Choose current non-end stages for approvals", code=ErrorCode.INVALID_INPUT
                )
    saved = after.document()
    prior = {r.id: r for r in before.approvals} if isinstance(before, WorkRules) else {}
    for candidate, rule in zip(after.approvals, saved["approvals"], strict=True):
        old = prior.get(candidate.id)
        # Older editors rebuild a condition from known fields. Require an explicit
        # empty selection when clearing the last label filter on a retained rule.
        if (
            old
            and any(item.labels for item in old.when)
            and all(item.labels is None for item in candidate.when)
        ):
            raise OmnigentError(
                "Reload the approval editor to change label filters", code=ErrorCode.CONFLICT
            )
        # An explicit clear is a write instruction, never persist it on older readers.
        for condition in rule["when"]:
            if condition.get("labels") == []:
                del condition["labels"]
        choices = candidate.approvers
        if old and old.approvers and not choices:
            raise OmnigentError("Select approvers for this rule", code=ErrorCode.INVALID_INPUT)
        if choices:
            unchanged = (
                old
                and old.approvers
                and set(old.approvers.roles) == set(choices.roles)
                and set(old.approvers.members) == set(choices.members)
                and [item.model_dump(mode="json") for item in old.when] == rule["when"]
                and old.ask_at == candidate.ask_at
            )
            rule["approvers"]["revision"] = (
                old.approvers.revision if unchanged and old and old.approvers else uuid4().hex
            )
        rule["id"] = rule["id"] or uuid4().hex
        rule["name"] = rule["name"].strip()
    return validate_work_rules(saved).document()


class TicketKindChange(_Rule):
    """Add by display name or explicitly remove by stable ID under the work rules lock."""

    action: Literal["add", "remove"]
    value: str = Field(min_length=1, max_length=80)
    start: StartRules = Field(default_factory=StartRules)


class NewTicketKind(_Rule):
    """A ticket kind before the server assigns its stable ID."""

    name: str = Field(min_length=1, max_length=80)
    start: StartRules = Field(default_factory=StartRules)


class AddTicketKinds(_Rule):
    """Create selected kinds together under the work rules lock."""

    action: Literal["add_kinds"]
    kinds: list[NewTicketKind] = Field(min_length=1, max_length=WORK_RULES_MAX_KINDS)


KindEdit = TicketKindChange | AddTicketKinds


def _change_kind(settings: dict[str, Any], change: KindEdit) -> dict[str, Any]:
    rules = project_work_rules(settings)
    if isinstance(rules, InvalidWorkRules):
        raise OmnigentError(rules.error, code=ErrorCode.CONFLICT)
    document = rules.document()
    kinds = document["kinds"]
    if change.action != "remove":
        additions = (
            change.kinds
            if isinstance(change, AddTicketKinds)
            else [NewTicketKind(name=change.value, start=change.start)]
        )
        names = {kind.name.strip().casefold() for kind in rules.kinds}
        for addition in additions:
            name = addition.name.strip()
            if not name or name.casefold() in names:
                raise OmnigentError(
                    "Choose a distinct ticket kind name", code=ErrorCode.INVALID_INPUT
                )
            names.add(name.casefold())
            # Kind IDs can appear in the plain filter column. Keep user text out of them.
            kind = KindRule(id=f"kind-{uuid4().hex}", name=name, start=addition.start)
            kinds.append(kind.model_dump(mode="json"))
        return validate_work_rules(document).document()

    target = change.value
    if not any(kind.id == target for kind in rules.kinds):
        raise OmnigentError("Ticket kind no longer exists", code=ErrorCode.CONFLICT)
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
    document["kinds"] = [kind for kind in kinds if kind["id"] != target]
    return document


def _role_change(settings: dict[str, Any], edit: RoleWorkRulesEdit) -> dict[str, Any]:
    before = project_work_rules(settings)
    if isinstance(before, InvalidWorkRules):
        raise OmnigentError(before.error, code=ErrorCode.CONFLICT)
    current = {kind.id for kind in before.kinds}
    added = []
    kinds = []
    names: set[str] = set()
    for kind in edit.rules.kinds:
        if kind.id is not None and kind.id not in current:
            raise OmnigentError(
                f"Kind id {kind.id} isn't a current kind; add a kind by name, without an id",
                code=ErrorCode.INVALID_INPUT,
            )
        name = kind.name.strip()
        if not name or name.casefold() in names:
            raise OmnigentError("Choose a distinct ticket kind name", code=ErrorCode.INVALID_INPUT)
        names.add(name.casefold())
        kind_id = kind.id
        if kind_id is None:
            kind_id = f"kind-{uuid4().hex}"
            added.append(kind_id)
        kinds.append(KindRule(id=kind_id, name=name, start=kind.start).model_dump(mode="json"))
    known_approvals = {rule.id for rule in before.approvals}
    if any(
        rule.id and rule.id not in known_approvals and rule.id not in APPROVAL_NAMES
        for rule in edit.rules.approvals
    ):
        raise OmnigentError("Leave id empty for a new approval", code=ErrorCode.INVALID_INPUT)
    _check_work_rules_size(edit.rules)
    document = {**edit.rules.model_dump(mode="json"), "kinds": kinds}
    saved = check_work_rules_change(settings, document, owner=True, added_kinds=added)
    reasons = [
        *approval_loosenings(before.approvals, edit.rules.approvals),
        *kind_loosenings(before, edit.rules.kinds),
    ]
    if reasons and not edit.allow_loosening:
        raise WorkRulesNeedOwner(reasons, changes=work_rules_changes(before, edit.rules))
    return saved


def store_work_rules(settings: dict[str, Any], document: object, *, owner: bool = True) -> None:
    """Persist a validated edit under the project lock."""
    saved = (
        _role_change(settings, document)
        if isinstance(document, RoleWorkRulesEdit)
        else _change_kind(settings, document)
        if isinstance(document, KindEdit)
        else check_work_rules_change(settings, document, owner=owner)
    )
    settings[WORK_RULES_SETTING] = saved
    settings.pop(_APPROVALS_KEY, None)
    settings.pop(RETIRED_KINDS_KEY, None)
