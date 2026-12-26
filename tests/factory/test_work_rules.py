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
    kind = deepcopy(kind)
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
        ({"approvers": None}, "changes who approves to the owner only"),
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
        "removes or edits a condition; changes who approves to the owner only; "
        "changes when it's asked."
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


@pytest.mark.parametrize(
    ("approval_id", "chosen", "reasons"),
    [
        ("owner-ok", False, ["Adds the built-in approval “Owner approval”."]),
        (
            "owner-ok",
            True,
            [
                "Adds the built-in approval “Owner approval”.",
                "Adds the approval “Owner approval” with chosen approvers: editor.",
            ],
        ),
        ("", True, ["Adds the approval “Owner approval” with chosen approvers: editor."]),
        ("", False, []),
    ],
    ids=["built-in", "built-in-chosen", "custom-chosen", "custom-owner-only"],
)
def test_role_new_approvals_preserve_signoff_authority(
    approval_id: str, chosen: bool, reasons: list[str]
) -> None:
    from omnigent.factory.work_rules import (
        RoleWorkRules,
        RoleWorkRulesEdit,
        WorkRulesNeedOwner,
        approval_loosenings,
        store_work_rules,
    )

    approval = {"id": approval_id, "name": "Owner approval", "when": [{}]}
    if chosen:
        approval["approvers"] = {"roles": ["editor"]}
    edit = RoleWorkRules.model_validate({"format": 3, "kinds": [], "approvals": [approval]})
    settings = {"work_rules": {"format": 3, "kinds": [], "approvals": []}}
    before = deepcopy(settings)
    assert approval_loosenings([], edit.approvals) == reasons
    if reasons:
        with pytest.raises(WorkRulesNeedOwner) as caught:
            store_work_rules(settings, RoleWorkRulesEdit(edit))
        assert caught.value.reasons == reasons
        assert settings == before
    store_work_rules(settings, RoleWorkRulesEdit(edit, allow_loosening=bool(reasons)))
    saved = project_work_rules(settings)
    assert isinstance(saved, WorkRules)
    if approval_id:
        assert saved.approvals[0].id == approval_id
    else:
        assert len(saved.approvals[0].id) == 32
    assert (saved.approvals[0].approvers is not None) == chosen


_BY_KIND_LIST = {"kinds": ["critical"]}
_BY_KIND_LABEL = {"labels": [{"key": "kind", "value": "critical"}]}
_BY_OTHER_KIND = {"labels": [{"key": "kind", "value": "task", "exclude": True}]}


@pytest.mark.parametrize(
    ("condition", "names", "new_name", "reasons"),
    [
        (
            _BY_KIND_LIST,
            ["sev-old", "Task"],
            None,
            ["Renames the kind “sev”, which an approval names, to “sev-old”."],
        ),
        (
            _BY_KIND_LIST,
            ["Task", "sev"],
            None,
            [
                "Renames the kind “sev”, which an approval names, to “Task”.",
                "Gives “sev”, the name of a kind an approval names, to a different kind.",
            ],
        ),
        (
            _BY_KIND_LIST,
            ["sev-old", "Task"],
            " SEV ",
            [
                "Renames the kind “sev”, which an approval names, to “sev-old”.",
                "Gives “sev”, the name of a kind an approval names, to a different kind.",
            ],
        ),
        (_BY_KIND_LIST, [" sev ", "Routine"], None, []),
        (
            _BY_KIND_LABEL,
            ["sev-old", "Task"],
            "sev",
            [
                "Renames the kind “sev”, which an approval names, to “sev-old”.",
                "Gives “sev”, the name of a kind an approval names, to a different kind.",
            ],
        ),
        (
            _BY_OTHER_KIND,
            ["Task", "sev"],
            None,
            [
                "Renames the kind “sev”, which an approval names, to “Task”.",
                "Gives “sev”, the name of a kind an approval names, to a different kind.",
            ],
        ),
        (_BY_KIND_LABEL, ["sev", "Routine"], None, []),
    ],
    ids=[
        "gated-rename",
        "swap",
        "new-kind-reuses-name",
        "ungated-rename",
        "label-gated-rename-and-reuse",
        "excluded-label-swap",
        "label-ungated-rename",
    ],
)
def test_role_kind_edits_preserve_approval_names(
    condition: dict[str, object], names: list[str], new_name: str | None, reasons: list[str]
) -> None:
    from omnigent.factory.work_rules import (
        RoleWorkRules,
        RoleWorkRulesEdit,
        WorkRulesNeedOwner,
        kind_loosenings,
        store_work_rules,
    )

    before = WorkRules.model_validate(
        {
            "format": 3,
            "kinds": [{"id": "critical", "name": "sev"}, {"id": "task", "name": "Task"}],
            "approvals": [{"id": "risk-ok", "name": "Risk approval", "when": [condition]}],
        }
    )
    document = before.document()
    for kind, name in zip(document["kinds"], names, strict=True):
        kind["name"] = name
    if new_name is not None:
        document["kinds"].append({"name": new_name})
    edit = RoleWorkRules.model_validate(document)
    assert kind_loosenings(before, edit.kinds) == reasons
    settings = {"work_rules": before.document()}
    if reasons:
        with pytest.raises(WorkRulesNeedOwner) as caught:
            store_work_rules(settings, RoleWorkRulesEdit(edit))
        assert caught.value.reasons == reasons
        assert settings["work_rules"] == before.document()
    store_work_rules(settings, RoleWorkRulesEdit(edit, allow_loosening=bool(reasons)))
    assert [kind["name"] for kind in settings["work_rules"]["kinds"]] == [
        kind.name.strip() for kind in edit.kinds
    ]


@pytest.mark.parametrize(
    ("condition", "reasons"),
    [
        (_BY_KIND_LABEL, ["Removes the kind “sev”, which an approval names."]),
        (_BY_OTHER_KIND, ["Removes the kind “sev”, which an approval names."]),
        ({"labels": [{"key": "kind", "value": "task"}]}, []),
    ],
    ids=["label-gated", "excluded-label", "ungated"],
)
def test_removing_a_gated_kind_waits_for_the_owner(
    condition: dict[str, object], reasons: list[str]
) -> None:
    """Removing a kind a label filter names, then re-adding its name, would skip the approval."""
    from omnigent.factory.work_rules import (
        RoleWorkRules,
        RoleWorkRulesEdit,
        WorkRulesNeedOwner,
        store_work_rules,
    )

    before = WorkRules.model_validate(
        {
            "format": 3,
            "kinds": [{"id": "critical", "name": "sev"}, {"id": "task", "name": "Task"}],
            "approvals": [{"id": "risk-ok", "name": "Risk approval", "when": [condition]}],
        }
    )
    document = before.document()
    document["kinds"] = [kind for kind in document["kinds"] if kind["id"] != "critical"]
    edit = RoleWorkRules.model_validate(document)
    settings = {"work_rules": before.document()}
    if reasons:
        with pytest.raises(WorkRulesNeedOwner) as caught:
            store_work_rules(settings, RoleWorkRulesEdit(edit))
        assert caught.value.reasons == reasons
        assert settings["work_rules"] == before.document()
    store_work_rules(settings, RoleWorkRulesEdit(edit, allow_loosening=bool(reasons)))
    assert [kind["id"] for kind in settings["work_rules"]["kinds"]] == ["task"]


def test_work_rules_changes_describes_each_kind_of_change_once() -> None:
    from omnigent.factory.work_rules import RoleWorkRules, work_rules_changes

    before = WorkRules.model_validate(
        {
            "format": 3,
            "kinds": [{"id": "task", "name": "Task"}, {"id": "old", "name": "Old"}],
            "approvals": [
                {"id": "risk-ok", "name": "Risk approval", "when": [{}]},
                {"id": "product-ok", "name": "Product approval", "when": [{}]},
            ],
        }
    )
    after = RoleWorkRules.model_validate(
        {
            "format": 3,
            "kinds": [
                {"id": "task", "name": "Chore", "start": {"instructions": "Read the plan."}},
                {"name": "Idea"},
            ],
            "approvals": [
                {
                    "id": "risk-ok",
                    "name": "Risk check",
                    "ask_at": "start",
                    "when": [{"requester": "external"}],
                    "approvers": {"roles": ["editor"]},
                },
                {"name": "Extra approval", "when": [{}]},
                {
                    "name": "Release approval",
                    "when": [{}],
                    "approvers": {"roles": ["manager"], "members": ["reviewer@example.com"]},
                },
            ],
        }
    )
    assert work_rules_changes(before, after) == [
        "Renames the kind “Task” to “Chore”.",
        "Edits “Chore”'s start instructions.",
        "Adds the kind “Idea”.",
        "Removes the kind “Old”.",
        "Changes the approval “Risk approval”: renames it to “Risk check”; "
        "removes or edits a condition; changes who approves to editor; changes when it's asked.",
        "Adds the approval “Extra approval”.",
        "Adds the approval “Release approval”, approved by manager, reviewer@example.com.",
        "Removes the approval “Product approval”.",
    ]
    addition = RoleWorkRules.model_validate(before.document())
    addition.approvals[0].when.append(
        addition.approvals[0].when[0].model_copy(update={"requester": "external"})
    )
    assert work_rules_changes(before, addition) == [
        "Changes the approval “Risk approval”: adds a condition."
    ]


def test_work_rules_changes_bounds_long_summaries() -> None:
    from omnigent.factory.work_rules import RoleWorkRules, work_rules_changes

    before = WorkRules.model_validate(
        {
            "format": 3,
            "kinds": [{"id": f"kind-{index}", "name": f"Old {index}"} for index in range(32)],
            "approvals": [],
        }
    )
    after = RoleWorkRules.model_validate(
        {"format": 3, "kinds": [{"name": f"New {index}"} for index in range(32)], "approvals": []}
    )
    changes = work_rules_changes(before, after)
    assert len(changes) == 40
    assert changes[-1] == "25 more changes."


@pytest.mark.parametrize(("count", "length", "padding"), [(32, 512, False), (28, 300, True)])
def test_oversized_role_loosening_is_invalid_before_owner_proposal(
    count: int, length: int, padding: bool
) -> None:
    from omnigent.errors import ErrorCode
    from omnigent.factory.work_rules import RoleWorkRules, RoleWorkRulesEdit, store_work_rules

    rules = RoleWorkRules.model_validate(
        {
            "format": 3,
            "kinds": [
                {
                    "name": f"Kind {index}".ljust(80) if padding else f"Kind {index}",
                    "start": {"instructions": "x" * length},
                }
                for index in range(count)
            ],
            "approvals": [{"id": "owner-ok", "name": "Owner approval", "when": [{}]}],
        }
    )
    if padding:
        canonical = rules.model_dump(mode="json")
        canonical["kinds"] = [
            {**kind, "id": f"kind-{index:032x}", "name": kind["name"].strip()}
            for index, kind in enumerate(canonical["kinds"])
        ]
        validate_work_rules(canonical, draft=True)
    settings = {}
    with pytest.raises(OmnigentError, match="shorten the registry or approval list") as caught:
        store_work_rules(settings, RoleWorkRulesEdit(rules))
    assert caught.value.code == ErrorCode.INVALID_INPUT
    assert settings == {}


def test_approver_change_summary_names_roles_then_members_in_order() -> None:
    from omnigent.factory.work_rules import RoleWorkRules, work_rules_changes

    before = WorkRules.model_validate(
        {
            "format": 3,
            "kinds": [],
            "approvals": [{"id": "risk-ok", "name": "Risk approval", "when": [{}]}],
        }
    )
    after = RoleWorkRules.model_validate(before.document())
    rule = after.approvals[0].model_dump()
    rule["approvers"] = {
        "roles": ["owner", "editor"],
        "members": ["reviewer@example.com", "manager@example.com"],
    }
    after = RoleWorkRules.model_validate({**after.model_dump(), "approvals": [rule]})
    assert work_rules_changes(before, after) == [
        "Changes the approval “Risk approval”: changes who approves to owner, editor, "
        "reviewer@example.com, manager@example.com."
    ]
