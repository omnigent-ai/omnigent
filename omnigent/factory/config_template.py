"""Portable Factory configuration. No project, user, session or identity references."""

from __future__ import annotations

import hashlib
import json
from typing import Any, Literal

from pydantic import BaseModel, ConfigDict, Field

from omnigent.errors import ErrorCode, OmnigentError
from omnigent.factory import identity_store
from omnigent.factory.identity_store import IDENTITY_MAX_COUNT
from omnigent.factory.redaction import scan_text
from omnigent.factory.stages import (
    REVIEW_STAGE_SETTING,
    STAGE_OUTCOMES_SETTING,
    STAGES_MAX,
    STAGES_SETTING,
    Stage,
    validate_stages,
)
from omnigent.factory.work_rules import (
    WORK_RULES_MAX_KINDS,
    WORK_RULES_SETTING,
    AddTicketKinds,
    NewTicketKind,
    WorkRules,
    store_work_rules,
)

MAX_TEMPLATE_BYTES = 512 * 1024


class TemplateRole(BaseModel):
    model_config = ConfigDict(extra="forbid", strict=True)
    name: str
    instructions: str


class ConfigTemplate(BaseModel):
    model_config = ConfigDict(extra="forbid", strict=True)
    version: Literal[1]
    mandate: str
    lead_charter: str
    roles: list[TemplateRole] = Field(max_length=IDENTITY_MAX_COUNT)
    kinds: list[NewTicketKind] = Field(max_length=WORK_RULES_MAX_KINDS)
    stages: list[Stage] = Field(min_length=1, max_length=STAGES_MAX)

    def check(self) -> None:
        from omnigent.factory.project_settings import validate_mandate

        validate_mandate(self.mandate)
        identity_store._instructions(self.lead_charter)
        for role in self.roles:
            if identity_store._name(role.name) != role.name:
                raise invalid("Use a normalized role name.")
            identity_store._instructions(role.instructions)
        for entries in (self.roles, self.kinds):
            names = [entry.name.strip().casefold() for entry in entries]
            if not all(names) or len(set(names)) != len(names):
                raise invalid("Role and kind names must be nonblank and unique within each list.")
        workflow = validate_stages(
            {"stages": [stage.model_dump() for stage in self.stages]},
            exact_ends=True,
            named_ends=True,
        )
        if any(kind.name != kind.name.strip() for kind in self.kinds):
            raise invalid("Remove surrounding whitespace from ticket kind names.")
        if workflow.stages != self.stages:
            raise invalid("Check stage completion flags and outcomes.")
        values = [self.mandate, self.lead_charter]
        for role in self.roles:
            values.extend((role.name, role.instructions))
        for kind in self.kinds:
            values.extend((kind.name, kind.start.instructions))
        for stage in self.stages:
            values.extend((stage.id, stage.name, stage.instructions))
        found: list[dict[str, Any]] = []
        for value in values:
            scan_text(value, "template", found)
            if found:
                raise invalid("Remove possible secrets from the setup before transferring it.")


def invalid(message: str) -> OmnigentError:
    return OmnigentError(message, code=ErrorCode.INVALID_INPUT)


def _unique_fields(pairs: list[tuple[str, Any]]) -> dict[str, Any]:
    fields = dict(pairs)
    if len(fields) != len(pairs):
        raise ValueError("duplicate field")
    return fields


def parse_template(data: bytes) -> ConfigTemplate:
    try:
        raw = json.loads(data.decode("utf-8"), object_pairs_hook=_unique_fields)
        if not isinstance(raw, dict) or type(raw.get("version")) is not int or raw["version"] != 1:
            raise invalid("Choose a version 1 Factory configuration template.")
        template = ConfigTemplate.model_validate(raw, strict=True)
        template.check()
        return template
    except (ValueError, RecursionError) as exc:
        raise invalid("Invalid Factory template. Check the JSON and required fields.") from exc


class ImportPlan(BaseModel):
    changes: list[str] = Field(default_factory=list)
    conflicts: list[str] = Field(default_factory=list)
    roles: list[TemplateRole] = Field(default_factory=list, exclude=True)

    def preview(
        self, project_id: str, current: ConfigTemplate, incoming: ConfigTemplate, rules: WorkRules
    ) -> dict[str, Any]:
        snapshot = [
            project_id,
            current.model_dump(),
            incoming.model_dump(),
            rules.document(),
            self.model_dump(),
        ]
        revision = hashlib.sha256(json.dumps(snapshot, sort_keys=True).encode()).hexdigest()
        return {**self.model_dump(), "revision": revision}


def plan_import(
    current: ConfigTemplate,
    incoming: ConfigTemplate,
    settings: dict[str, Any],
    rules: WorkRules,
    retired: set[str],
    *,
    has_tickets: bool,
) -> ImportPlan:
    """Prepare changes in a private settings copy. The caller commits only a conflict-free plan."""
    plan = ImportPlan()
    if incoming.mandate and incoming.mandate != current.mandate:
        if current.mandate:
            plan.conflicts.append("The destination has a different mandate.")
        else:
            settings["mandate"] = incoming.mandate
            plan.changes.append("Set the mandate")
    if incoming.lead_charter and incoming.lead_charter != current.lead_charter:
        if current.lead_charter:
            plan.conflicts.append("The Lead already has a different charter.")
        else:
            plan.changes.append("Set the Lead charter")
    roles = {role.name.casefold(): role for role in current.roles}
    for role in incoming.roles:
        key = role.name.casefold()
        if key in retired or (key in roles and roles[key] != role):
            plan.conflicts.append(f"Role already exists or is retired: {role.name}")
        elif key not in roles:
            plan.roles.append(role)
            plan.changes.append(f"Add role: {role.name}")
    if len(roles) + len(retired) + len(plan.roles) > IDENTITY_MAX_COUNT:
        plan.conflicts.append("Too many roles, including retired roles.")

    kinds = {kind.name.strip().casefold(): kind for kind in current.kinds}
    additions = []
    for kind in incoming.kinds:
        name = kind.name.strip().casefold()
        if name in kinds:
            if kinds[name] != kind:
                plan.conflicts.append(f"Ticket kind differs: {kind.name}")
        else:
            additions.append(kind)
            plan.changes.append(f"Add ticket kind: {kind.name}")
    if additions:
        stored = settings.get(WORK_RULES_SETTING)
        if stored is not None and stored != rules.document():
            plan.conflicts.append("Review legacy rules or unresolved stage references first.")
        elif any(group.no_kind for rule in rules.approvals for group in rule.when):
            plan.conflicts.append("Adding kinds could change a No kind approval.")
        elif len(kinds) + len(additions) > WORK_RULES_MAX_KINDS:
            plan.conflicts.append("Too many ticket kinds.")
        else:
            store_work_rules(settings, AddTicketKinds(action="add_kinds", kinds=additions))

    if current.stages != incoming.stages:
        if (
            has_tickets
            or STAGES_SETTING in settings
            or STAGE_OUTCOMES_SETTING in settings
            or REVIEW_STAGE_SETTING in settings
            or rules.approvals
        ):
            plan.conflicts.append(
                "Stage changes need an empty board with default stages and no approvals."
            )
        else:
            stages = validate_stages({"stages": [stage.model_dump() for stage in incoming.stages]})
            settings[STAGES_SETTING] = stages.document()
            if outcomes := stages.outcomes():
                settings[STAGE_OUTCOMES_SETTING] = outcomes
            plan.changes.append("Replace the default stages with the template workflow")
    return plan
