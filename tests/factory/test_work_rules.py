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


def test_role_edit_kind_lifecycle_and_start_instructions() -> None:
    from omnigent.factory.work_rules import RoleWorkRules, RoleWorkRulesEdit, store_work_rules

    settings = {}
    document = {
        "format": 3,
        "kinds": [{"name": "Task", "start": {"instructions": "Read the plan."}}],
        "approvals": [],
    }
    store_work_rules(settings, RoleWorkRulesEdit(RoleWorkRules.model_validate(document)))
    kind = settings["work_rules"]["kinds"][0]
    assert kind["id"].startswith("kind-")
    assert kind["start"]["instructions"] == "Read the plan."
    original_id = kind["id"]
    kind.update(name="Chore", start={"instructions": "Check the result."})
    document["kinds"] = [kind]
    store_work_rules(settings, RoleWorkRulesEdit(RoleWorkRules.model_validate(document)))
    assert settings["work_rules"]["kinds"] == [kind]
    document["kinds"] = []
    store_work_rules(settings, RoleWorkRulesEdit(RoleWorkRules.model_validate(document)))
    assert settings["work_rules"]["kinds"] == []
    document["kinds"] = [{"id": original_id, "name": "Task"}]
    with pytest.raises(OmnigentError, match="isn't a current kind"):
        store_work_rules(settings, RoleWorkRulesEdit(RoleWorkRules.model_validate(document)))


def test_role_edit_validates_names_instructions_and_kind_conditions() -> None:
    from pydantic import ValidationError

    from omnigent.factory.work_rules import RoleWorkRules, RoleWorkRulesEdit, store_work_rules

    with pytest.raises(ValidationError, match="instructions"):
        RoleWorkRules.model_validate(
            {
                "format": 3,
                "kinds": [{"name": "Task", "start": {"instructions": "é" * 257}}],
                "approvals": [],
            }
        )
    with pytest.raises(OmnigentError, match="distinct"):
        store_work_rules(
            {},
            RoleWorkRulesEdit(
                RoleWorkRules.model_validate(
                    {"format": 3, "kinds": [{"name": "Task"}, {"name": " task "}], "approvals": []}
                )
            ),
        )
    before = software_template().document()
    settings = {"work_rules": before}
    document = deepcopy(before)
    document["kinds"] = [kind for kind in document["kinds"] if kind["id"] != "feature"]
    with pytest.raises(OmnigentError, match="registered ticket kinds"):
        store_work_rules(settings, RoleWorkRulesEdit(RoleWorkRules.model_validate(document)))
    assert settings["work_rules"] == before


def test_approval_loosenings_preserve_conditions_and_approvers() -> None:
    from omnigent.factory.work_rules import ApprovalRule, approval_loosenings

    old = ApprovalRule.model_validate(
        {
            "id": "risk-ok",
            "name": "Risk approval",
            "approvers": {
                "roles": ["manager", "owner"],
                "members": ["one@example.com", "two@example.com"],
                "revision": "a" * 32,
            },
            "when": [{"risk": True}],
        }
    )
    same = old.model_copy(
        update={
            "name": " Risk approval ",
            "approvers": old.approvers.model_copy(
                update={
                    "roles": ["owner", "manager"],
                    "members": ["two@example.com", "one@example.com"],
                    "revision": "b" * 32,
                }
            ),
        }
    )
    added_condition = ApprovalRule.model_validate(
        {**same.model_dump(), "when": [{"risk": True}, {"requester": "external"}]}
    )
    addition = ApprovalRule(name="Extra approval", when=[{}])
    assert approval_loosenings([old], [same]) == []
    assert approval_loosenings([old], [added_condition, addition]) == []
    assert approval_loosenings([old], []) == ["Removes the approval “Risk approval”."]
    for update, reason in (
        ({"name": "Renamed"}, "renames it to “Renamed”"),
        ({"ask_at": "start"}, "changes when it's asked"),
        (
            {"when": [old.when[0].model_copy(update={"requester": "owner"})]},
            "removes or edits a condition",
        ),
        ({"approvers": None}, "changes who approves"),
    ):
        assert approval_loosenings([old], [old.model_copy(update=update)]) == [
            f"Changes the approval “Risk approval”: {reason}."
        ]
    assert approval_loosenings([added_condition], [same]) == [
        "Changes the approval “ Risk approval ”: removes or edits a condition."
    ]
    changed = old.model_copy(
        update={
            "name": "Risk check",
            "ask_at": "start",
            "when": [old.when[0].model_copy(update={"requester": "owner"})],
            "approvers": None,
        }
    )
    assert approval_loosenings([old], [changed]) == [
        "Changes the approval “Risk approval”: renames it to “Risk check”; "
        "removes or edits a condition; changes who approves; changes when it's asked."
    ]


def test_role_approval_edit_requires_owner_for_loosening() -> None:
    from omnigent.factory.work_rules import (
        RoleWorkRules,
        RoleWorkRulesEdit,
        WorkRulesNeedOwner,
        store_work_rules,
    )

    before = software_template().document()
    settings = {"work_rules": deepcopy(before)}
    document = deepcopy(before)
    document["approvals"] = document["approvals"][1:]
    edit = RoleWorkRules.model_validate(document)
    with pytest.raises(WorkRulesNeedOwner) as caught:
        store_work_rules(settings, RoleWorkRulesEdit(edit))
    assert caught.value.reasons == ["Removes the approval “Technical review”."]
    assert settings["work_rules"] == before
    store_work_rules(settings, RoleWorkRulesEdit(edit, allow_loosening=True))
    assert len(settings["work_rules"]["approvals"]) == 3


def test_role_edit_refuses_unknown_approval_id() -> None:
    from omnigent.factory.work_rules import RoleWorkRules, RoleWorkRulesEdit, store_work_rules

    edit = RoleWorkRules.model_validate(
        {
            "format": 3,
            "kinds": [],
            "approvals": [{"id": "a" * 32, "name": "Approval", "when": [{}]}],
        }
    )
    with pytest.raises(OmnigentError, match="Leave id empty for a new approval"):
        store_work_rules({}, RoleWorkRulesEdit(edit))
