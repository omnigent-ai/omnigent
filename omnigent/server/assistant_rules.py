"""The person's rules for Otto's suggestions, and the suggestions they snoozed or dismissed.

Both live in Otto's settings document on ``assistant_profiles``, next to flags and snoozes.
A rule is the person's own words, optionally tied to a trigger kind and a project. The nudge
sweep skips a trigger a rule matches, and any trigger whose suggestion was dismissed, or is
snoozed. The brief lists the rules' words so Otto honours the free-text ones too.
"""

from __future__ import annotations

import secrets
from collections.abc import Mapping
from typing import Any

from omnigent.errors import ErrorCode, OmnigentError
from omnigent.server.assistant_settings import (
    MAX_RULES,
    MAX_SUGGESTION_STATES,
    RULES_KEY,
    SUGGESTION_STATES_KEY,
    rules_of,
    suggestion_states_of,
)
from omnigent.stores.assistant_profile_store import AssistantProfileStore


def _rule_view(rule: Mapping[str, Any]) -> dict[str, Any]:
    return {
        "id": rule["id"],
        "text": rule["text"],
        "trigger_kind": rule.get("trigger_kind"),
        "project_id": rule.get("project_id"),
        "from_suggestion": rule.get("from_suggestion"),
        "created_at": rule.get("created_at"),
        "updated_at": rule.get("updated_at"),
    }


def rules_view(settings: Mapping[str, Any], now: int) -> dict[str, Any]:
    """What ``GET /v1/assistant/rules`` returns: the rules, and current suggestion states."""
    return {
        "rules": [_rule_view(rule) for rule in rules_of(settings)],
        "suggestions": {
            key: {"state": entry["state"], "until": entry["until"]}
            for key, entry in suggestion_states_of(settings, now).items()
        },
    }


def add_rule(
    profiles: AssistantProfileStore, owner: str, fields: Mapping[str, str | None], *, now: int
) -> dict[str, Any]:
    """Save a rule; the same words for the same trigger and project update the existing one."""
    created: dict[str, Any] = {}

    def change(settings: dict[str, Any]) -> dict[str, Any]:
        rules = rules_of(settings)
        same = next(
            (
                rule
                for rule in rules
                if rule["text"] == fields["text"]
                and rule.get("trigger_kind") == fields["trigger_kind"]
                and rule.get("project_id") == fields["project_id"]
            ),
            None,
        )
        if same is not None:
            created.update(same)
            return settings
        if len(rules) >= MAX_RULES:
            raise OmnigentError(
                f"Otto already keeps {MAX_RULES} rules; delete one first",
                code=ErrorCode.CONFLICT,
            )
        rule = {
            "id": f"r_{secrets.token_hex(6)}",
            **fields,
            "created_at": now,
            "updated_at": now,
        }
        created.update(rule)
        return {**settings, RULES_KEY: [*rules, rule]}

    profiles.update_settings(owner, change)
    return _rule_view(created)


def edit_rule(
    profiles: AssistantProfileStore, owner: str, rule_id: str, text: str, *, now: int
) -> dict[str, Any]:
    """Replace a rule's words. What it applies to stays."""
    edited: dict[str, Any] = {}

    def change(settings: dict[str, Any]) -> dict[str, Any]:
        rules = rules_of(settings)
        for index, rule in enumerate(rules):
            if rule.get("id") == rule_id:
                rules[index] = {**rule, "text": text, "updated_at": now}
                edited.update(rules[index])
                return {**settings, RULES_KEY: rules}
        raise OmnigentError("Rule not found", code=ErrorCode.NOT_FOUND)

    profiles.update_settings(owner, change)
    return _rule_view(edited)


def delete_rule(profiles: AssistantProfileStore, owner: str, rule_id: str) -> None:
    """Forget a rule. Deleting one that's already gone is fine."""

    def change(settings: dict[str, Any]) -> dict[str, Any]:
        rules = [rule for rule in rules_of(settings) if rule.get("id") != rule_id]
        return {**settings, RULES_KEY: rules}

    profiles.update_settings(owner, change)


def set_suggestion_state(
    profiles: AssistantProfileStore,
    owner: str,
    suggestion: str,
    *,
    state: str,
    until: int | None,
    now: int,
) -> dict[str, Any]:
    """Record that the person snoozed or dismissed *suggestion*; ended snoozes are dropped."""

    def change(settings: dict[str, Any]) -> dict[str, Any]:
        states = suggestion_states_of(settings, now)
        states.pop(suggestion, None)
        states[suggestion] = {"state": state, "until": until, "at": now}
        while len(states) > MAX_SUGGESTION_STATES:
            oldest = min(states, key=lambda key: states[key].get("at") or 0)
            del states[oldest]
        return {**settings, SUGGESTION_STATES_KEY: states}

    profiles.update_settings(owner, change)
    return {"id": suggestion, "state": state, "until": until}


def suppressed(
    settings: Mapping[str, Any],
    *,
    kind: str,
    subject: str | None,
    project_id: str | None,
    now: int,
) -> bool:
    """Whether the person asked not to hear about this trigger: by a rule, a dismissal or a snooze.

    A rule matches when it names this trigger kind, or this project, and every field it
    names matches. A rule naming neither is free text, for Otto to read.
    """
    for rule in rules_of(settings):
        rule_kind, rule_project = rule.get("trigger_kind"), rule.get("project_id")
        if rule_kind is None and rule_project is None:
            continue
        if rule_kind not in (None, kind):
            continue
        if rule_project is not None and rule_project != project_id:
            continue
        return True
    if subject is None:
        return False
    return f"{kind}:{subject}" in suggestion_states_of(settings, now)
