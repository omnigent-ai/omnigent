"""Observed material drift invalidates grants without making reads write state."""

from __future__ import annotations

from typing import Any

import pytest

from omnigent.errors import OmnigentError
from omnigent.factory import approval_actions, tickets
from omnigent.factory.approval_actions import material_approval_change, ticket_approval_action
from omnigent.factory.approval_state import load_approval_state
from omnigent.factory.ticket_store import TicketChange
from tests._helpers.statements import is_write_statement, recorded_statements
from tests.factory.test_signoffs import EDITOR, OWNER, _caller, _explicit_approval_policy
from tests.factory.test_signoffs import board as board


@pytest.mark.parametrize("scoped", [False, True])
def test_observed_drift_is_readonly_and_fresh_grant_persists_context(
    board: Any, scoped: bool
) -> None:
    _explicit_approval_policy(board, scoped=scoped)
    factory, project = board
    owner, editor = _caller(board, OWNER), _caller(board, EDITOR)
    ticket_id = tickets.create_ticket(factory, owner, title="Plan")["id"]
    if scoped:
        view = ticket_approval_action(factory, owner, ticket_id)
        ticket_approval_action(
            factory,
            owner,
            ticket_id,
            action="register_target",
            target_id="plan",
            target_name="Plan",
            revision="revision-a",
            snapshot=view["snapshot"],
        )
    target = "plan" if scoped else None
    view = ticket_approval_action(factory, editor, ticket_id)
    ticket_approval_action(
        factory,
        editor,
        ticket_id,
        action="approve",
        key="legal-review",
        target_id=target,
        snapshot=view["snapshot"],
    )
    before = factory.tickets.latest_event(project, ticket_id, "approval_state")
    state = load_approval_state(before, fingerprint="0" * 64)
    # A legacy writer changes material content without maintaining approval state.
    factory.tickets.update_ticket(project, ticket_id, actor=owner.actor, title="Changed plan")
    with recorded_statements(engines=(factory.tickets._engine,)) as statements:
        stale = ticket_approval_action(factory, editor, ticket_id)
        repeated = ticket_approval_action(factory, editor, ticket_id)
    assert not any(is_write_statement(statement) for statement in statements)
    assert stale == repeated
    assert not stale["satisfied"] and stale["requirements"][0]["status"] == "stale"
    assert factory.tickets.latest_event(project, ticket_id, "approval_state") == before
    fresh = ticket_approval_action(
        factory,
        editor,
        ticket_id,
        action="approve",
        key="legal-review",
        target_id=target,
        snapshot=stale["snapshot"],
    )
    assert fresh["satisfied"]
    persisted = load_approval_state(
        factory.tickets.latest_event(project, ticket_id, "approval_state"), fingerprint="0" * 64
    )
    assert persisted.lineage == state.lineage
    assert persisted.context_generation == state.context_generation + 1
    assert persisted.grants[0].context_generation == persisted.context_generation


def test_noop_target_action_persists_observed_drift_without_reviving_grant(board: Any) -> None:
    _explicit_approval_policy(board, scoped=True)
    factory, project = board
    owner, editor = _caller(board, OWNER), _caller(board, EDITOR)
    ticket_id = tickets.create_ticket(factory, owner, title="Plan")["id"]

    def register() -> dict[str, Any]:
        view = ticket_approval_action(factory, owner, ticket_id)
        return ticket_approval_action(
            factory,
            owner,
            ticket_id,
            action="register_target",
            target_id="plan",
            target_name="Plan",
            revision="revision-a",
            snapshot=view["snapshot"],
        )

    register()
    view = ticket_approval_action(factory, editor, ticket_id)
    ticket_approval_action(
        factory,
        editor,
        ticket_id,
        action="approve",
        key="legal-review",
        target_id="plan",
        snapshot=view["snapshot"],
    )
    original = load_approval_state(
        factory.tickets.latest_event(project, ticket_id, "approval_state"), fingerprint="0" * 64
    )
    factory.tickets.update_ticket(project, ticket_id, actor=owner.actor, title="Changed plan")
    repaired = register()
    persisted = load_approval_state(
        factory.tickets.latest_event(project, ticket_id, "approval_state"), fingerprint="0" * 64
    )
    assert repaired["requirements"][0]["status"] == "stale"
    assert persisted.context_generation == original.context_generation + 1
    assert persisted.targets == original.targets and persisted.grants == original.grants
    factory.tickets.update_ticket(project, ticket_id, actor=owner.actor, title="Plan")
    assert (
        ticket_approval_action(factory, editor, ticket_id)["requirements"][0]["status"] == "stale"
    )
    register()
    restored = load_approval_state(
        factory.tickets.latest_event(project, ticket_id, "approval_state"), fingerprint="0" * 64
    )
    assert restored.lineage == original.lineage
    assert restored.context_generation == original.context_generation + 2


@pytest.mark.parametrize("restore", [False, True])
@pytest.mark.parametrize("overflow", [False, True])
def test_material_repair_is_atomic_for_noop_and_restored_content(
    board: Any, restore: bool, overflow: bool, monkeypatch: pytest.MonkeyPatch
) -> None:
    _explicit_approval_policy(board)
    factory, project = board
    owner, editor = _caller(board, OWNER), _caller(board, EDITOR)
    ticket_id = tickets.create_ticket(factory, owner, title="Plan")["id"]
    view = ticket_approval_action(factory, editor, ticket_id)
    ticket_approval_action(
        factory,
        editor,
        ticket_id,
        action="approve",
        key="legal-review",
        snapshot=view["snapshot"],
    )
    previous = factory.tickets.latest_event(project, ticket_id, "approval_state")
    original = load_approval_state(previous, fingerprint="0" * 64)
    factory.tickets.update_ticket(project, ticket_id, actor=owner.actor, title="Changed plan")
    before = factory.tickets.get_ticket(project, ticket_id)

    def edit(_session: Any, _project: Any, current: Any, event: Any, _ask: Any) -> Any:
        return material_approval_change(
            current,
            TicketChange(title="Plan" if restore else None, comment={"text": "Note"}),
            event,
        )

    if overflow:
        monkeypatch.setattr(approval_actions, "APPROVAL_STATE_MAX_BYTES", 1)
        with pytest.raises(OmnigentError, match="byte limit"):
            factory.tickets.edit_ticket(
                project, ticket_id, actor=owner.actor, lock_project=True, edit_approval=edit
            )
        assert factory.tickets.get_ticket(project, ticket_id) == before
        assert factory.tickets.latest_event(project, ticket_id, "approval_state") == previous
        return
    factory.tickets.edit_ticket(
        project, ticket_id, actor=owner.actor, lock_project=True, edit_approval=edit
    )
    repaired = load_approval_state(
        factory.tickets.latest_event(project, ticket_id, "approval_state"), fingerprint="0" * 64
    )
    assert repaired.lineage == original.lineage
    assert repaired.context_generation == original.context_generation + 1 + int(restore)
    assert repaired.grants == original.grants
    assert (
        ticket_approval_action(factory, editor, ticket_id)["requirements"][0]["status"] == "stale"
    )


@pytest.mark.parametrize("historic_targets", [False, True])
def test_capacity_is_admitted_before_grants_and_supported_state_reaches_satisfaction(
    board: Any,
    historic_targets: bool,
) -> None:
    from omnigent.factory.approval_actions import approval_state_change
    from omnigent.factory.approval_policy import material_ticket_fingerprint
    from omnigent.factory.project_settings import factory_settings
    from omnigent.factory.work_rules import work_rules_fingerprint

    _explicit_approval_policy(board, scoped=True)
    factory, project = board

    def policy(count: int) -> None:
        current = factory.project(project)
        settings = factory_settings(current.config)
        document = settings["work_rules"]
        source = document["approvals"][0]
        document = {
            **document,
            "approvals": [
                {**source, "id": f"review-{index}", "name": f"Review {index}"}
                for index in range(5)
            ],
            "requirements": [
                {"id": f"row-{index}", "approval_id": f"review-{index}"} for index in range(count)
            ],
        }
        factory.settings.update(
            project,
            actor_user_id=OWNER,
            changes={"work_rules": document},
            expected_work_rules=work_rules_fingerprint(settings),
        )

    policy(5)
    owner, editor = _caller(board, OWNER), _caller(board, EDITOR)
    ticket_id = tickets.create_ticket(factory, owner, title="Capacity admission")["id"]
    if historic_targets:
        # A formerly admitted snapshot has 40 requirements but no grants yet.
        ticket = factory.tickets.get_ticket(project, ticket_id)
        state = load_approval_state(None, fingerprint=material_ticket_fingerprint(ticket))
        for index in range(8):
            state = state.register_target(f"target-{index}", "Deliverable", "edition-a")
        kind, payload = approval_state_change(state, operation={"action": "register_target"})
        factory.tickets.append_event(
            project, ticket_id, actor=owner.actor, kind=kind, payload=payload
        )
        view = ticket_approval_action(factory, editor, ticket_id)
        assert len(view["requirements"]) == 40
        assert all(not row["eligible"] and row["action"] is None for row in view["requirements"])
        assert "40 approval slots" in view["requirements"][0]["unavailable_reason"]
        before = factory.tickets.get_ticket(project, ticket_id)
        with pytest.raises(OmnigentError, match="40 approval slots"):
            ticket_approval_action(
                factory,
                editor,
                ticket_id,
                action="approve",
                key="review-0",
                target_id="target-0",
                snapshot=view["snapshot"],
            )
        assert factory.tickets.get_ticket(project, ticket_id) == before
        policy(1)
    else:
        admitted = 0
        for index in range(8):
            view = ticket_approval_action(factory, owner, ticket_id)
            before = factory.tickets.get_ticket(project, ticket_id)
            try:
                ticket_approval_action(
                    factory,
                    owner,
                    ticket_id,
                    action="register_target",
                    target_id=f"target-{index}",
                    target_name="Deliverable",
                    revision="edition-a",
                    snapshot=view["snapshot"],
                )
            except OmnigentError as exc:
                assert "approval-state budget" in str(exc)
                assert factory.tickets.get_ticket(project, ticket_id) == before
                break
            admitted += 1
        assert 0 < admitted < 8
    view = ticket_approval_action(factory, editor, ticket_id)
    assert view["grants"] == []
    for requirement in list(view["requirements"]):
        view = ticket_approval_action(factory, editor, ticket_id)
        view = ticket_approval_action(
            factory,
            editor,
            ticket_id,
            action="approve",
            key=requirement["key"],
            target_id=requirement["target_id"],
            snapshot=view["snapshot"],
        )
    assert view["satisfied"]


def test_target_admission_compacts_obsolete_policy_grants_only_when_needed(board: Any) -> None:
    from omnigent.factory.approval_actions import approval_state_change
    from omnigent.factory.approval_state import ApprovalState, encode_approval_state
    from omnigent.factory.project_settings import factory_settings
    from omnigent.factory.work_rules import work_rules_fingerprint

    _explicit_approval_policy(board)
    factory, project = board
    owner, editor = _caller(board, OWNER), _caller(board, EDITOR)
    ticket_id = tickets.create_ticket(factory, owner, title="Prior policy grants")["id"]
    view = ticket_approval_action(factory, editor, ticket_id)
    ticket_approval_action(
        factory, editor, ticket_id, action="approve", key="legal-review", snapshot=view["snapshot"]
    )
    event = factory.tickets.latest_event(project, ticket_id, "approval_state")
    state = load_approval_state(event, fingerprint="0" * 64)
    grant = state.grants[0]
    # A bounded snapshot from a prior writer may retain ten now-obsolete slots.
    grants = [
        {**grant.model_dump(), "id": f"{index + 1:032x}", "approval_id": f"old-{index}"}
        for index in range(10)
    ]
    for length in range(1, 257):
        for old_grant in grants:
            old_grant["signer_lineage"] = "界" * length
        candidate = ApprovalState.model_validate({**state.model_dump(), "grants": grants})
        payload = {"state": candidate.model_dump(mode="json"), "operation": {"action": "approve"}}
        if len(encode_approval_state(payload, max_bytes=8000)) >= 7300:
            break
    else:
        pytest.fail("Prior bounded snapshot did not reach the regression byte boundary")
    kind, payload = approval_state_change(candidate, operation={"action": "approve"})
    prior = factory.tickets.append_event(
        project, ticket_id, actor=owner.actor, kind=kind, payload=payload
    )
    settings = factory_settings(factory.project(project).config)
    document = settings["work_rules"]
    factory.settings.update(
        project,
        actor_user_id=OWNER,
        changes={
            "work_rules": {
                **document,
                "approvals": [{**document["approvals"][0], "scope": "deliverable_revision"}],
            }
        },
        expected_work_rules=work_rules_fingerprint(settings),
    )
    view = ticket_approval_action(factory, owner, ticket_id)
    registered = ticket_approval_action(
        factory,
        owner,
        ticket_id,
        action="register_target",
        target_id="plan",
        target_name="Plan",
        revision="界" * 256,
        snapshot=view["snapshot"],
    )
    assert registered["grants"] == []
    history = factory.tickets.list_events_of_kind(project, ticket_id, "approval_state").items
    assert next(item for item in history if item.id == prior.id).payload == payload
    view = ticket_approval_action(factory, editor, ticket_id)
    approved = ticket_approval_action(
        factory,
        editor,
        ticket_id,
        action="approve",
        key="legal-review",
        target_id="plan",
        snapshot=view["snapshot"],
    )
    assert approved["satisfied"]
