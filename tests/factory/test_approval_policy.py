"""Explicit requirements, authority and stale grant decisions share one pure evaluator."""

from dataclasses import replace

import pytest

from omnigent.errors import OmnigentError
from omnigent.factory.approval_policy import (
    ApprovalAuthority,
    ApprovalDefinition,
    ApprovalGrant,
    ApprovalRequirement,
    DeliverableRevision,
    SignerFacts,
    TicketApprovalFacts,
    approval_authority,
    evaluate_approvals,
)
from omnigent.factory.work_rules import (
    default_work_rules,
    inspect_work_rules,
    prepare_approval_work_rules,
    validate_work_rules,
)
from omnigent.server.auth import LEVEL_EDIT, LEVEL_MANAGE, LEVEL_READ

OWNER = "owner@example.test"
EDITOR = "editor@example.test"


def _policy() -> dict:
    document = default_work_rules().document()
    document.update(format=2, approvals=[], requirements=[])
    for kind in document["kinds"]:
        for profile in kind["land"].values():
            if profile is not None:
                profile.pop("requires")
    return document


def test_explicit_empty_is_valid_without_relaxing_legacy_or_inventing_requirements():
    document = _policy()
    saved = prepare_approval_work_rules({}, document).document()
    state = inspect_work_rules({"work_rules": saved})
    assert state.status == "explicit_empty"
    assert state.rules.requirements == []
    assert default_work_rules().kind("feature").land.owner.requires == ["approved"]
    document["requirements"] = [{"id": "unknown", "approval_id": "missing"}]
    with pytest.raises(OmnigentError, match="reference configured"):
        validate_work_rules(document)


def test_revisions_names_and_retired_ids_do_not_resurrect_grants():
    document = _policy()
    definition = ApprovalDefinition(
        id="legal",
        name="Legal acceptance",
        scope="ticket",
        authority=ApprovalAuthority(owner_included=False, member_ids=[EDITOR], project_roles=[]),
    )
    document["approvals"] = [definition.model_dump()]
    document["requirements"] = [{"id": "all-work", "approval_id": "legal"}]
    initial = prepare_approval_work_rules({}, document)
    assert (initial.save_revision, initial.semantic_revision, initial.authority_generation) == (
        1,
        1,
        1,
    )
    renamed = initial.document()
    renamed["approvals"][0]["name"] = "Counsel acceptance"
    next_policy = prepare_approval_work_rules({"work_rules": initial.document()}, renamed)
    assert (next_policy.save_revision, next_policy.semantic_revision) == (2, 1)
    changed = next_policy.document()
    changed["requirements"] = []
    third = prepare_approval_work_rules({"work_rules": next_policy.document()}, changed)
    restored = prepare_approval_work_rules({"work_rules": third.document()}, initial.document())
    assert restored.semantic_revision == 3
    removed = restored.document()
    removed.update(approvals=[], requirements=[])
    retired = prepare_approval_work_rules({"work_rules": restored.document()}, removed)
    assert retired.retired_approval_ids == ["legal"]
    with pytest.raises(OmnigentError, match="Retired"):
        prepare_approval_work_rules({"work_rules": retired.document()}, initial.document())


@pytest.mark.parametrize(
    "principal,level,human,available,owner_selected,expected",
    [
        (OWNER, LEVEL_MANAGE, True, True, False, False),
        (OWNER, LEVEL_MANAGE, True, True, True, True),
        (EDITOR, LEVEL_EDIT, True, True, False, True),
        (EDITOR, LEVEL_READ, True, True, False, False),
        (EDITOR, LEVEL_EDIT, False, True, False, False),
        (EDITOR, LEVEL_EDIT, True, False, False, False),
        ("manager@example.test", LEVEL_MANAGE, True, True, False, False),
    ],
)
def test_authority_needs_explicit_selection_and_current_human_edit_access(
    principal, level, human, available, owner_selected, expected
):
    selector = ApprovalAuthority(
        owner_included=owner_selected, member_ids=[EDITOR], project_roles=["editor"]
    )
    signer = SignerFacts(principal, human, level, available, "registration")
    assert approval_authority(selector, signer, OWNER).eligible is expected


def test_ticket_and_non_git_revision_scope_share_the_trusted_grant_evaluator():
    authority = ApprovalAuthority(owner_included=False, member_ids=[EDITOR], project_roles=[])
    definitions = [
        ApprovalDefinition(
            id="approved", name="Planning approval", scope="ticket", authority=authority
        ),
        ApprovalDefinition(
            id="document",
            name="Document acceptance",
            scope="deliverable_revision",
            authority=authority,
        ),
    ]
    rows = [
        ApprovalRequirement(id="risk-review", approval_id="approved", when={"risk": "present"}),
        ApprovalRequirement(id="document-review", approval_id="document"),
    ]
    ticket = TicketApprovalFacts(OWNER, EDITOR, "docs", "Review the plan", 1, "lineage")
    signer = SignerFacts(EDITOR, True, LEVEL_EDIT, True, "registration")
    target = DeliverableRevision("plan", "Plan", "edition-3", 1)
    grants = (
        ApprovalGrant("g1", "approved", EDITOR, "registration", 1, 1, 1, 1, "lineage"),
        ApprovalGrant(
            "g2", "document", EDITOR, "registration", 2, 1, 1, 1, "lineage", "plan", "edition-3", 1
        ),
    )

    grants = tuple(replace(grant, policy_lineage="policy") for grant in grants)

    def evaluate(**overrides):
        values = {
            "policy_revision": 1,
            "policy_lineage": "policy",
            "configured_kinds": frozenset({"docs", "feature"}),
            "authority_generation": 1,
            "ticket": ticket,
            "targets": (target,),
            "grants": grants,
            "signers": {EDITOR: signer},
            "caller": signer,
        }
        values.update(overrides)
        return evaluate_approvals(definitions, rows, **values)

    accepted = evaluate()
    assert accepted["satisfied"]
    assert [item["giver"] for item in accepted["requirements"]] == [EDITOR, EDITOR]
    assert not evaluate(grants=())["satisfied"]
    for override in (
        {"policy_revision": 2},
        {"policy_lineage": "another-policy"},
        {"policy_lineage": ""},
        {"configured_kinds": frozenset()},
        {"grants": tuple(replace(grant, source_session_id="session") for grant in grants)},
        {"signers": {EDITOR: replace(signer, principal_id="other@example.test")}},
        {"authority_generation": 2},
        {"ticket": replace(ticket, context_generation=3)},
        {"signers": {}},
        {"signers": {EDITOR: replace(signer, level=LEVEL_READ)}},
        {"available": False},
    ):
        assert not evaluate(**override)["satisfied"]
    revised = evaluate(targets=(replace(target, revision="edition-4", generation=2),))
    assert [item["status"] for item in revised["requirements"]] == ["satisfied", "stale"]
    restored = evaluate(targets=(replace(target, generation=3),))
    assert restored["requirements"][1]["status"] == "stale"
    conditional = [
        ApprovalRequirement(
            id="owner-review", approval_id="approved", when={"requesters": ["project_owner"]}
        )
    ]
    unknown = evaluate_approvals(
        definitions,
        conditional,
        policy_revision=1,
        policy_lineage="policy",
        configured_kinds=frozenset({"docs", "feature"}),
        authority_generation=1,
        ticket=replace(ticket, requested_by=None),
        grants=grants,
        signers={EDITOR: signer},
        caller=signer,
    )
    assert not unknown["satisfied"]
    assert unknown["requirements"][0]["status"] == "unknown"


def test_noncanonical_and_unknown_kinds_cannot_skip_a_required_approval():
    authority = ApprovalAuthority(owner_included=True, member_ids=[], project_roles=[])
    definitions = [
        ApprovalDefinition(id="review", name="Review", scope="ticket", authority=authority)
    ]
    requirements = [
        ApprovalRequirement(id="feature-review", approval_id="review", when={"kinds": ["feature"]})
    ]
    for kind in ("Feature", " feature ", "unregistered", None):
        result = evaluate_approvals(
            definitions,
            requirements,
            policy_revision=1,
            policy_lineage="policy",
            authority_generation=1,
            ticket=TicketApprovalFacts(OWNER, EDITOR, kind, None, 1, "lineage"),
            signers={},
            caller=SignerFacts(OWNER, True, LEVEL_MANAGE, True, "registration"),
            configured_kinds=frozenset({"feature"}),
        )
        assert not result["satisfied"]
        assert result["requirements"][0]["key"] == "review"


def test_unsupported_approval_history_cannot_reset_to_revision_one():
    for stored in ({"format": 3}, {"format": 2, "unknown_new_field": True}):
        with pytest.raises(OmnigentError, match="history cannot be reset"):
            prepare_approval_work_rules({"work_rules": stored}, _policy())


@pytest.mark.parametrize("required", [True, False])
def test_legacy_landing_reader_blocks_configured_approvals_without_trusted_grants(required):
    from omnigent.factory.work_rules import landing_policy

    document = _policy()
    document["approvals"] = [
        {
            "id": "legal",
            "name": "Legal",
            "scope": "ticket",
            "authority": {"owner_included": True, "member_ids": [], "project_roles": []},
        }
    ]
    document["requirements"] = [{"id": "all-work", "approval_id": "legal"}] if required else []
    saved = prepare_approval_work_rules({}, document).document()
    profile, issue = landing_policy("feature", OWNER, OWNER, {"work_rules": saved})
    assert not profile.allowed
    assert "trusted ticket approval evaluation" in issue


def test_draft_or_damaged_history_never_reports_a_saved_empty_policy():
    document = _policy()
    assert inspect_work_rules({"work_rules": document}).status == "invalid"
    saved = prepare_approval_work_rules({}, document).document()
    saved["policy_lineage"] = "wrong"
    assert inspect_work_rules({"work_rules": saved}).status == "invalid"


def test_unknown_required_approval_is_named_and_never_satisfied():
    result = evaluate_approvals(
        [],
        [ApprovalRequirement(id="legal-row", approval_id="missing-legal")],
        policy_revision=1,
        policy_lineage="policy",
        authority_generation=1,
        ticket=TicketApprovalFacts(OWNER, EDITOR, "docs", None, 1, "lineage"),
        signers={},
        caller=SignerFacts(EDITOR, True, LEVEL_EDIT, True, "registration"),
        configured_kinds=frozenset({"docs"}),
    )
    assert not result["satisfied"]
    assert result["requirements"] == []
    assert result["invalid_references"] == ["missing-legal"]
