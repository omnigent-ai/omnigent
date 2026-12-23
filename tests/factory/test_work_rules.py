"""Approval conversion and stage filters preserve requirements without reviving retired rules."""

from copy import deepcopy

import pytest

from omnigent.errors import OmnigentError
from omnigent.factory.signoffs import applies
from omnigent.factory.work_rules import (
    WorkRules,
    check_work_rules_change,
    project_work_rules,
    software_template,
    validate_work_rules,
)


@pytest.mark.parametrize("version", [1, 2])
@pytest.mark.parametrize("has_review", [False, True])
def test_saved_approval_conversion(has_review: bool, version: int) -> None:
    settings = (
        {}
        if has_review
        else {
            "stages": {"stages": [{"id": "open", "name": "Open"}, {"id": "done", "name": "Done"}]}
        }
    )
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
    view = rules.api_document()
    assert all(
        rule["key"] == rule["id"] and rule["enabled"] and rule["required"]
        for rule in view["approvals"]
    )
    assert all(
        not {"key", "enabled", "required"}.intersection(rule)
        for rule in rules.document()["approvals"]
    )


@pytest.mark.parametrize("stage_id", ["removed", "done"])
def test_deleted_stage_read_and_stage_revision(stage_id: str) -> None:
    from omnigent.errors import ErrorCode, OmnigentError
    from omnigent.factory.module import FactorySettingsChange

    with pytest.raises(OmnigentError, match="Reload the approvals editor") as refused:
        FactorySettingsChange.model_validate(
            {"work_rules": {"format": 2, "kinds": [], "approvals": []}}
        )
    assert refused.value.code == ErrorCode.CONFLICT
    with pytest.raises(OmnigentError, match="Reload the approvals editor"):
        check_work_rules_change({}, {"format": 2, "kinds": [], "approvals": []})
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
