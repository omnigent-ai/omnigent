"""Tests for project ownership offers in :class:`SqlAlchemyProjectStore`.

The owner offers a project to a member, who accepts or declines it. Accepting moves
ownership in one transaction and returns what still runs as the old owner.
"""

from __future__ import annotations

import uuid

import pytest
from sqlalchemy import update

from omnigent.db.db_models import SqlProjectOwnershipTransfer
from omnigent.errors import ErrorCode, OmnigentError
from omnigent.stores.project_store.sqlalchemy_store import SqlAlchemyProjectStore

OWNER = "owner@example.com"
MEMBER = "member@example.com"
OTHER = "other@example.com"
STRANGER = "stranger@example.com"


def _uid(seed: str) -> str:
    return uuid.uuid5(uuid.NAMESPACE_DNS, seed).hex


@pytest.fixture()
def store(db_uri: str) -> SqlAlchemyProjectStore:
    return SqlAlchemyProjectStore(db_uri)


@pytest.fixture()
def project_id(store: SqlAlchemyProjectStore) -> str:
    """A project owned by OWNER, shared with MEMBER and OTHER."""
    pid = _uid("handover")
    store.create(pid, "Factory", OWNER)
    store.add_share(pid, MEMBER, user_id=OWNER)
    store.add_share(pid, OTHER, user_id=OWNER)
    return pid


def _error(call: object) -> ErrorCode:
    assert callable(call)
    with pytest.raises(OmnigentError) as excinfo:
        call()
    return excinfo.value.code


def test_only_the_owner_can_offer_and_only_to_a_member(
    store: SqlAlchemyProjectStore, project_id: str
) -> None:
    def offer(to: str, by: str) -> object:
        return lambda: store.offer_transfer(
            project_id, to, user_id=by, old_owner_role="manager", keep_old_owner_approver=False
        )

    assert _error(offer(OTHER, MEMBER)) is ErrorCode.FORBIDDEN
    assert _error(offer(MEMBER, STRANGER)) is ErrorCode.NOT_FOUND
    assert _error(offer(STRANGER, OWNER)) is ErrorCode.INVALID_INPUT
    assert _error(offer(OWNER, OWNER)) is ErrorCode.INVALID_INPUT
    with pytest.raises(OmnigentError) as role_error:
        store.offer_transfer(
            project_id,
            MEMBER,
            user_id=OWNER,
            old_owner_role="admin",
            keep_old_owner_approver=False,
        )
    assert role_error.value.code is ErrorCode.INVALID_INPUT

    # The stored recipient is the share's own spelling, whatever case the owner typed.
    transfer = store.offer_transfer(
        project_id,
        MEMBER.upper(),
        user_id=OWNER,
        old_owner_role="manager",
        keep_old_owner_approver=False,
    )
    assert (transfer.to_user_id, transfer.from_user_id, transfer.status) == (
        MEMBER,
        OWNER,
        "offered",
    )
    assert transfer.expires_at - transfer.created_at == 7 * 24 * 60 * 60
    assert _error(offer(OTHER, OWNER)) is ErrorCode.CONFLICT


def test_only_its_two_parties_see_an_offer(store: SqlAlchemyProjectStore, project_id: str) -> None:
    transfer = store.offer_transfer(
        project_id, MEMBER, user_id=OWNER, old_owner_role="manager", keep_old_owner_approver=True
    )
    assert store.get_transfer(project_id, user_id=OWNER) == transfer
    assert store.get_transfer(project_id, user_id=MEMBER) == transfer
    assert store.get_transfer(project_id, user_id=OTHER) is None
    assert store.get_transfer(project_id, transfer.id, user_id=STRANGER) is None
    assert store.list_open_transfers_for(user_id=MEMBER.upper()) == [transfer]
    assert store.list_open_transfers_for(user_id=OTHER) == []


def test_withdraw_and_decline_belong_to_one_party_each(
    store: SqlAlchemyProjectStore, project_id: str
) -> None:
    first = store.offer_transfer(
        project_id, MEMBER, user_id=OWNER, old_owner_role="manager", keep_old_owner_approver=False
    )
    assert _error(lambda: store.withdraw_transfer(project_id, first.id, user_id=MEMBER)) is (
        ErrorCode.NOT_FOUND
    )
    assert _error(lambda: store.decline_transfer(project_id, first.id, user_id=OWNER)) is (
        ErrorCode.NOT_FOUND
    )
    assert _error(lambda: store.decline_transfer(project_id, first.id, user_id=OTHER)) is (
        ErrorCode.NOT_FOUND
    )
    withdrawn = store.withdraw_transfer(project_id, first.id, user_id=OWNER)
    assert (withdrawn.status, withdrawn.resolved_by) == ("withdrawn", OWNER)
    assert _error(lambda: store.decline_transfer(project_id, first.id, user_id=MEMBER)) is (
        ErrorCode.CONFLICT
    )
    assert store.get_transfer(project_id, user_id=OWNER) is None

    second = store.offer_transfer(
        project_id, MEMBER, user_id=OWNER, old_owner_role="manager", keep_old_owner_approver=False
    )
    declined = store.decline_transfer(project_id, second.id, user_id=MEMBER)
    assert (declined.status, declined.resolved_by) == ("declined", MEMBER)
    assert _error(lambda: store.accept_transfer(project_id, second.id, user_id=MEMBER)) is (
        ErrorCode.CONFLICT
    )
    assert store.get(project_id, user_id=OWNER).user_id == OWNER


def test_accepting_moves_ownership_and_returns_what_to_hand_over(
    store: SqlAlchemyProjectStore, project_id: str
) -> None:
    lead, role_session = uuid.uuid4().hex, uuid.uuid4().hex
    role_agent, private_agent = uuid.uuid4().hex, uuid.uuid4().hex
    store.update(
        project_id,
        user_id=OWNER,
        config={
            "host_id": "host-of-owner",
            "workspace": "/home/owner/repo",
            "agent_id": private_agent,
            "model": "example-model",
            "product_approvers": [OWNER.upper(), OTHER],
        },
    )
    store.set_main_session(project_id, lead, user_id=OWNER)
    role = store.create_identity(
        project_id, uuid.uuid4().hex, user_id=OWNER, name="Reviewer", agent_id=private_agent
    )
    store.set_identity_session(
        project_id, role.id, role_session, user_id=OWNER, expected_session_id=None
    )
    store.set_identity_project_agent(project_id, role.id, role_agent, user_id=OWNER, expected=None)
    transfer = store.offer_transfer(
        project_id, MEMBER, user_id=OWNER, old_owner_role="manager", keep_old_owner_approver=True
    )
    assert _error(lambda: store.accept_transfer(project_id, transfer.id, user_id=OTHER)) is (
        ErrorCode.NOT_FOUND
    )

    project, accepted, handover = store.accept_transfer(
        project_id,
        transfer.id,
        user_id=MEMBER,
        clear_config_keys=["host_id", "workspace"],
        private_agent_ids=frozenset({private_agent}),
    )

    assert project.user_id == MEMBER
    assert project.main_session_id is None
    assert lead in project.retired_main_session_ids
    assert project.config == {
        "agent_id": private_agent,
        "model": "example-model",
        "product_approvers": [OTHER, OWNER],
    }
    assert (accepted.status, accepted.resolved_by) == ("accepted", MEMBER)
    assert handover.old_owner == OWNER
    assert handover.retired_session_ids == (lead, role_session)
    assert handover.role_agent_ids == (role_agent,)
    identity = store.get_identity(project_id, role.id, user_id=MEMBER)
    assert identity is not None
    assert (identity.active_session_id, identity.project_agent_id, identity.agent_id) == (
        None,
        None,
        None,
    )
    shares = {share.user_id: share.role for share in store.list_shares(project_id, user_id=MEMBER)}
    assert shares == {OWNER: "manager", OTHER: "member"}
    # The old owner is a Manager now, so owner-only powers have moved.
    assert (
        _error(
            lambda: store.offer_transfer(
                project_id,
                OTHER,
                user_id=OWNER,
                old_owner_role="manager",
                keep_old_owner_approver=False,
            )
        )
        is ErrorCode.FORBIDDEN
    )
    assert store.delete(project_id, user_id=OWNER) is False
    assert _error(lambda: store.accept_transfer(project_id, transfer.id, user_id=MEMBER)) is (
        ErrorCode.CONFLICT
    )
    # Until the handover is recorded complete, the new owner can find it to finish it.
    unfinished = store.get_transfer(project_id, user_id=MEMBER)
    assert unfinished is not None and unfinished.status == "accepted"
    assert store.get_transfer(project_id, user_id=OWNER) is None
    store.record_transfer_handover(project_id, transfer.id, {"handover_complete": True})
    assert store.get_transfer(project_id, user_id=MEMBER) is None
    recorded = store.get_transfer(project_id, transfer.id, user_id=OWNER)
    assert recorded is not None
    assert recorded.summary["handover_complete"] is True
    assert recorded.summary["retired_session_ids"] == [lead, role_session]


def test_an_old_owner_who_leaves_loses_access_and_their_approval(
    store: SqlAlchemyProjectStore, project_id: str
) -> None:
    store.update(project_id, user_id=OWNER, config={"product_approvers": [OWNER]})
    transfer = store.offer_transfer(
        project_id, MEMBER, user_id=OWNER, old_owner_role="leave", keep_old_owner_approver=False
    )
    project, _, _ = store.accept_transfer(project_id, transfer.id, user_id=MEMBER)
    assert "product_approvers" not in project.config
    assert store.get(project_id, user_id=OWNER) is None
    assert [share.user_id for share in store.list_shares(project_id, user_id=MEMBER)] == [OTHER]
    # The record stays readable by the person who made the offer.
    assert store.get_transfer(project_id, transfer.id, user_id=OWNER) is not None


def test_a_name_the_new_owner_already_uses_needs_a_new_one(
    store: SqlAlchemyProjectStore, project_id: str
) -> None:
    store.create(_uid("member-factory"), "Factory", MEMBER)
    transfer = store.offer_transfer(
        project_id, MEMBER, user_id=OWNER, old_owner_role="manager", keep_old_owner_approver=False
    )
    assert _error(lambda: store.accept_transfer(project_id, transfer.id, user_id=MEMBER)) is (
        ErrorCode.ALREADY_EXISTS
    )
    assert (
        _error(
            lambda: store.accept_transfer(project_id, transfer.id, user_id=MEMBER, new_name="  ")
        )
        is ErrorCode.INVALID_INPUT
    )
    project, accepted, _ = store.accept_transfer(
        project_id, transfer.id, user_id=MEMBER, new_name=" Factory 2 "
    )
    assert project.name == "Factory 2"
    assert accepted.summary["renamed_from"] == "Factory"


def test_an_offer_lapses_when_it_expires_or_its_parties_change(
    store: SqlAlchemyProjectStore, project_id: str, db_uri: str
) -> None:
    removed = store.offer_transfer(
        project_id, MEMBER, user_id=OWNER, old_owner_role="manager", keep_old_owner_approver=False
    )
    store.remove_share(project_id, MEMBER, user_id=OWNER)
    assert store.get_transfer(project_id, user_id=OWNER) is None
    lapsed = store.get_transfer(project_id, removed.id, user_id=OWNER)
    assert lapsed is not None and lapsed.status == "expired"
    assert _error(lambda: store.accept_transfer(project_id, removed.id, user_id=MEMBER)) is (
        ErrorCode.NOT_FOUND
    )

    # A new offer replaces the lapsed one, which is then recorded as expired.
    expiring = store.offer_transfer(
        project_id, OTHER, user_id=OWNER, old_owner_role="manager", keep_old_owner_approver=False
    )
    with store._session_immediate("expire_offer_for_test") as session:
        session.execute(
            update(SqlProjectOwnershipTransfer)
            .where(SqlProjectOwnershipTransfer.id == expiring.id)
            .values(expires_at=expiring.created_at - 1)
        )
    assert store.list_open_transfers_for(user_id=OTHER) == []
    assert _error(lambda: store.accept_transfer(project_id, expiring.id, user_id=OTHER)) is (
        ErrorCode.CONFLICT
    )
    assert store.get(project_id, user_id=OWNER).user_id == OWNER


def test_deleting_a_project_drops_its_transfers(
    store: SqlAlchemyProjectStore, project_id: str
) -> None:
    transfer = store.offer_transfer(
        project_id, MEMBER, user_id=OWNER, old_owner_role="manager", keep_old_owner_approver=False
    )
    assert store.delete(project_id, user_id=OWNER) is True
    store.create(project_id, "Factory", OWNER)
    assert store.get_transfer(project_id, transfer.id, user_id=OWNER) is None
