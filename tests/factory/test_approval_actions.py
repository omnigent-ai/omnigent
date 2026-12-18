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
