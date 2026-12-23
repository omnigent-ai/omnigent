"""Approval conversion and stage filters preserve requirements without reviving retired rules."""

from copy import deepcopy

import pytest

from omnigent.errors import OmnigentError
from omnigent.factory.signoffs import applies
from omnigent.factory.work_rules import (
    InvalidWorkRules,
    WorkRules,
    check_work_rules_change,
    project_work_rules,
    software_template,
    validate_work_rules,
)


@pytest.mark.parametrize("version", [1, 2])
@pytest.mark.parametrize("review_stage_kind", ["active", "missing", "end"])
def test_saved_approval_conversion(review_stage_kind: str, version: int) -> None:
    has_review = review_stage_kind == "active"
    settings = (
        {}
        if has_review
        else {
            "stages": {"stages": [{"id": "open", "name": "Open"}, {"id": "done", "name": "Done"}]}
        }
    )
    if review_stage_kind == "end":
        settings["review_stage"] = "done"
    template_settings = deepcopy(settings)
    template = software_template(template_settings)
    assert template.approvals[0].when[0].stages == (["review"] if has_review else [])
    assert check_work_rules_change(template_settings, template.document())["format"] == 3
    revision = "a" * 32
    old = {
        "format": 2,
        "kinds": [],
        "approvals": [
            {"key": "risk-ok", "name": "Optional", "required": False, "when": [{}]},
            {
                "key": "product-ok",
                "name": "Paused",
                "enabled": False,
                "required": True,
                "when": [{}],
            },
            {
                "key": "approved",
                "name": "Review",
                "required": True,
                "ask_at": "start",
                "approvers": {"roles": ["editor"], "revision": revision},
                "when": [{}, {"requester": "owner"}],
            },
        ],
    }
    original = deepcopy(old)
    settings["work_rules"] = old
    if version == 1:
        settings["work_rules"] = {"format": 1, "kinds": [{"id": "retired", "name": "Retired"}]}
        settings["work_rules_retired_kinds"] = ["retired"]
        settings["work_rules_approvals"] = [
            *old["approvals"],
            {
                "key": "owner-ok",
                "name": "Retired approval",
                "enabled": False,
                "required": True,
                "when": [{"kinds": ["retired"]}],
            },
        ]
    for field, value in (
        ("required", None),
        ("enabled", None),
        ("required", "false"),
        ("enabled", 1),
    ):
        malformed = deepcopy(settings)
        approvals = (
            malformed["work_rules"]["approvals"]
            if version == 2
            else malformed["work_rules_approvals"]
        )
        approvals[0][field] = value
        assert isinstance(project_work_rules(malformed), InvalidWorkRules)
    rules = project_work_rules(settings)
    assert isinstance(rules, WorkRules)
    assert rules.format == 3
    assert not rules.kinds
    assert [rule.id for rule in rules.approvals] == ["product-ok", "approved"]
    paused, review = rules.approvals
    assert applies(rules, paused, {}, None, None, "open")
    assert all(condition.stages == (["review"] if has_review else []) for condition in review.when)
    assert review.ask_at == "start"
    assert review.approvers and review.approvers.revision == revision
    assert all(
        not {"key", "enabled", "required"}.intersection(rule)
        for rule in rules.document()["approvals"]
    )
    assert old == original
    assert check_work_rules_change(settings, rules.document())["format"] == 3
    view = rules.api_document()
    assert all(
        rule["key"] == rule["id"] and rule["enabled"] and rule["required"]
        for rule in view["approvals"]
    )
    assert all(
        not {"key", "enabled", "required"}.intersection(rule)
        for rule in rules.document()["approvals"]
    )


def test_approval_api_alias_validation() -> None:
    """Legacy aliases accept matching identities and active flags only."""
    from pydantic import ValidationError

    from omnigent.factory.ticket_routes import TicketSignOff
    from omnigent.factory.work_rules import ApprovalRule

    for field in ("id", "key"):
        action = TicketSignOff.model_validate({field: "product-ok", "snapshot": "a" * 64})
        assert action.id == "product-ok" and "key" not in action.model_dump()
        approval = ApprovalRule.model_validate(
            {field: "product-ok", "name": "Product", "when": [{}]}
        )
        assert approval.id == "product-ok"
    for identity in (
        {},
        {"id": "product-ok", "key": "risk-ok"},
        {"id": "product-ok", "enabled": False},
        {"id": "product-ok", "required": False},
    ):
        with pytest.raises(ValidationError):
            TicketSignOff.model_validate({**identity, "snapshot": "a" * 64})
    assert (
        TicketSignOff.model_validate(
            {"id": "product-ok", "key": "product-ok", "snapshot": "a" * 64}
        ).id
        == "product-ok"
    )
    with pytest.raises(ValidationError):
        ApprovalRule.model_validate(
            {"id": "product-ok", "key": "risk-ok", "name": "Product", "when": [{}]}
        )

    compatible = {
        "id": "product-ok",
        "key": "product-ok",
        "name": "Product",
        "when": [{}],
        "enabled": True,
        "required": True,
    }
    canonical = validate_work_rules({"format": 3, "kinds": [], "approvals": [compatible]})
    assert canonical.approvals[0].id == "product-ok"
    for invalid in ({"enabled": False}, {"required": False}, {"key": "risk-ok"}):
        with pytest.raises(OmnigentError):
            validate_work_rules(
                {"format": 3, "kinds": [], "approvals": [{**compatible, **invalid}]}
            )


@pytest.mark.parametrize("stage_id", ["removed", "done"])
def test_deleted_stage_read_and_stage_revision(stage_id: str) -> None:
    document = software_template().document()
    document["approvals"][0]["when"][0]["stages"] = [stage_id]
    rules = project_work_rules({"work_rules": document})
    assert isinstance(rules, WorkRules)
    review = rules.approvals[0]
    assert review.when[0].stages == []
    assert applies(rules, review, {}, None, None, "open")
    document["approvals"][0]["when"][0]["stages"] = ["review"]
    document["approvals"][0]["approvers"] = {"roles": ["editor"]}
    saved = check_work_rules_change({}, document)
    settings = {"work_rules": saved}
    revision = saved["approvals"][0]["approvers"]["revision"]
    renamed = deepcopy(saved)
    renamed["approvals"][0]["name"] = "Independent review"
    assert (
        check_work_rules_change(settings, renamed)["approvals"][0]["approvers"]["revision"]
        == revision
    )
    renamed["approvals"][0]["when"][0]["stages"] = ["in_progress"]
    changed = check_work_rules_change(settings, renamed)
    assert changed["approvals"][0]["approvers"]["revision"] != revision
    rules = project_work_rules({"work_rules": changed})
    assert isinstance(rules, WorkRules)
    assert not applies(rules, rules.approvals[0], {}, None, None, "review")
    assert applies(rules, rules.approvals[0], {}, None, None, "in_progress")
    assert not applies(rules, rules.approvals[0], {}, None, None, "open")
