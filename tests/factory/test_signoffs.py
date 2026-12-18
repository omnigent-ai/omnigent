"""Reviewer handovers and routed asks survive real identity, ticket and event-store writes."""

from __future__ import annotations

import uuid
from collections.abc import Iterator

import pytest

from omnigent.errors import OmnigentError
from omnigent.factory import identities, sign_off_actions, tickets
from omnigent.factory.access import FactoryCaller
from omnigent.factory.identity_store import SqlAlchemyProjectIdentityStore
from omnigent.factory.runtime import FactoryRuntime
from omnigent.factory.share_provider import SqlProjectShareProvider
from omnigent.server.auth import LEVEL_EDIT, LEVEL_MANAGE, LEVEL_READ
from omnigent.stores.agent_store.sqlalchemy_store import SqlAlchemyAgentStore
from omnigent.stores.conversation_store import PROJECT_IDENTITY_LABEL_KEY
from omnigent.stores.conversation_store.sqlalchemy_store import SqlAlchemyConversationStore
from omnigent.stores.project_store.sqlalchemy_store import SqlAlchemyProjectStore

OWNER, EDITOR, MANAGER = "owner@example.com", "editor@example.com", "manager@example.com"


@pytest.fixture
def board(db_uri: str) -> Iterator[tuple[FactoryRuntime, str]]:
    project = SqlAlchemyProjectStore(db_uri).create(uuid.uuid4().hex, "Review board", OWNER)
    factory = FactoryRuntime(
        db_uri,
        enabled_for=lambda _owner: True,
        approval_policies_enabled=lambda: True,
        access_provider=SqlProjectShareProvider(db_uri),
        project_store=SqlAlchemyProjectStore(db_uri),
        conversation_store=SqlAlchemyConversationStore(db_uri),
    )
    project = factory.settings.update(project.id, actor_user_id=OWNER, changes={"enabled": True})
    assert project is not None
    for person, level in ((EDITOR, LEVEL_EDIT), (MANAGER, LEVEL_MANAGE)):
        factory.access_provider.grant(project, person, level, actor=OWNER)
    yield factory, project.id
    factory.close()


def _caller(
    board: tuple[FactoryRuntime, str], person: str, session: str | None = None
) -> FactoryCaller:
    factory, project_id = board
    project = factory.project(project_id)
    assert project is not None
    level = factory.project_level(project, person)
    assert level is not None
    return FactoryCaller(person, project, level, session)


def _working_as(db_uri: str, project: str, identity: str, *, active: bool = True) -> str:
    agent = uuid.uuid4().hex
    SqlAlchemyAgentStore(db_uri).create(
        agent_id=agent, name=f"Checker {agent[:8]}", bundle_location=agent
    )
    session = SqlAlchemyConversationStore(db_uri).create_conversation(
        title="Review",
        agent_id=agent,
        project_id=project,
        labels={PROJECT_IDENTITY_LABEL_KEY: identity},
    )
    if active:
        assert SqlAlchemyProjectIdentityStore(db_uri).set_active_session(
            project, identity, session.id
        )
    return session.id


def _explicit_approval_policy(board: tuple[FactoryRuntime, str], *, scoped: bool = False) -> None:
    from omnigent.db.db_models import SqlUser
    from omnigent.factory.project_settings import factory_settings
    from omnigent.factory.work_rules import work_rules_fingerprint

    factory, project_id = board
    with factory.tickets._session_immediate("seed_approval_accounts") as session:
        for index, person in enumerate((OWNER, EDITOR, MANAGER)):
            session.add(
                SqlUser(id=person, created_at=100 + index, account_generation=uuid.uuid4().hex)
            )
    project = factory.project(project_id)
    document = {
        "format": 2,
        "kinds": [
            {
                "id": "docs",
                "name": "Docs",
                "land": {"owner": {"allowed": True}, "non_owner": {"allowed": True}},
            }
        ],
        "approvals": [
            {
                "id": "legal-review",
                "name": "Legal review",
                "scope": "deliverable_revision" if scoped else "ticket",
                "authority": {
                    "owner_included": False,
                    "member_ids": [EDITOR],
                    "project_roles": [],
                    "actor_kind": "human",
                },
            }
        ],
        "requirements": [{"id": "legal", "approval_id": "legal-review"}],
    }
    factory.settings.update(
        project_id,
        actor_user_id=OWNER,
        changes={"work_rules": document},
        expected_work_rules=work_rules_fingerprint(factory_settings(project.config)),
        confirm_approval_conversion=True,
    )


def test_configured_grants_require_real_humans_and_survive_only_current_generations(
    board: tuple[FactoryRuntime, str],
    db_uri: str,
) -> None:
    from omnigent.db.db_models import SqlProject, SqlUser
    from omnigent.errors import ErrorCode
    from omnigent.factory.approval_actions import ticket_approval_action
    from omnigent.factory.project_settings import factory_settings
    from omnigent.factory.work_rules import (
        default_work_rules,
        landing_policy,
        work_rules_fingerprint,
    )
    from omnigent.stores.project_store import FACTORY_APPROVAL_HISTORY_KEY
    from omnigent.stores.project_store.sqlalchemy_store import decode_config, encode_config

    _explicit_approval_policy(board)
    factory, project = board
    owner, editor = _caller(board, OWNER), _caller(board, EDITOR)
    ticket = tickets.create_ticket(factory, owner, title="Document")["id"]
    # An ordinary matching label carries no grant provenance.
    factory.tickets.update_ticket(
        project, ticket, actor=owner.actor, labels=[{"key": "legal-review", "value": EDITOR}]
    )
    view = ticket_approval_action(factory, editor, ticket)
    assert view["requirements"][0]["status"] == "pending"
    assert not ticket_approval_action(factory, owner, ticket)["requirements"][0]["eligible"]
    agent = _caller(board, EDITOR, uuid.uuid4().hex)
    with pytest.raises(OmnigentError) as refused:
        ticket_approval_action(
            factory, agent, ticket, action="approve", key="legal-review", snapshot=view["snapshot"]
        )
    assert refused.value.code == ErrorCode.FORBIDDEN
    granted = ticket_approval_action(
        factory, editor, ticket, action="approve", key="legal-review", snapshot=view["snapshot"]
    )
    assert granted["satisfied"] and granted["requirements"][0]["giver"] == EDITOR
    with factory.tickets._session_immediate("rotate_approval_credential") as session:
        session.get(SqlUser, (0, EDITOR)).account_generation = uuid.uuid4().hex
    assert ticket_approval_action(factory, editor, ticket)["satisfied"]
    marker_store = SqlAlchemyProjectStore(db_uri)
    preserved = marker_store.update(
        project, user_id=OWNER, config={FACTORY_APPROVAL_HISTORY_KEY: False}
    )
    assert preserved.config[FACTORY_APPROVAL_HISTORY_KEY] is True
    before_rules = factory_settings(factory.project(project).config)["work_rules"]
    with factory.tickets._session_immediate("remove_approval_history_metadata") as session:
        row = session.get(SqlProject, (0, project))
        config = decode_config(row.config)
        config.pop(FACTORY_APPROVAL_HISTORY_KEY)
        row.config = encode_config(config)
    forged = marker_store.update(
        project, user_id=OWNER, config={FACTORY_APPROVAL_HISTORY_KEY: True}
    )
    assert FACTORY_APPROVAL_HISTORY_KEY not in forged.config
    with pytest.raises(OmnigentError, match="Approval history is unavailable"):
        ticket_approval_action(factory, editor, ticket)
    current_settings = factory_settings(factory.project(project).config)
    repaired = factory.settings.update(
        project,
        actor_user_id=OWNER,
        changes={"work_rules": current_settings["work_rules"]},
        expected_work_rules=work_rules_fingerprint(current_settings),
    )
    repaired_settings = factory_settings(repaired.config)
    assert repaired.config[FACTORY_APPROVAL_HISTORY_KEY] is True
    assert repaired_settings["work_rules"]["policy_lineage"] != before_rules["policy_lineage"]
    stale = ticket_approval_action(factory, editor, ticket)
    assert not stale["satisfied"]
    assert ticket_approval_action(
        factory, editor, ticket, action="approve", key="legal-review", snapshot=stale["snapshot"]
    )["satisfied"]
    with factory.tickets._session_immediate("overwrite_converted_policy_with_legacy") as session:
        row = session.get(SqlProject, (0, project))
        config = decode_config(row.config)
        config["factory"]["work_rules"] = default_work_rules().document()
        row.config = encode_config(config)
    with pytest.raises(OmnigentError):
        sign_off_actions.get_sign_offs(factory, editor, ticket)
    with pytest.raises(OmnigentError):
        sign_off_actions.approve_sign_off(factory, owner, ticket, key="risk-ok", snapshot="old")
    with pytest.raises(OmnigentError):
        tickets.update_ticket(factory, editor, ticket, title="No legacy fallback")
    unavailable = factory_settings(factory.project(project).config)
    landing, issue = landing_policy("feature", OWNER, OWNER, unavailable)
    assert not landing.allowed and issue
    restored = factory.settings.update(
        project,
        actor_user_id=OWNER,
        changes={"work_rules": repaired_settings["work_rules"]},
        expected_work_rules=work_rules_fingerprint(unavailable),
        confirm_approval_conversion=True,
    )
    assert (
        factory_settings(restored.config)["work_rules"]["policy_lineage"]
        != repaired_settings["work_rules"]["policy_lineage"]
    )
    assert not ticket_approval_action(factory, editor, ticket)["satisfied"]
    factory.access_provider.revoke(owner.project, EDITOR, actor=OWNER)
    factory.access_provider.grant(owner.project, EDITOR, LEVEL_EDIT, actor=OWNER)
    current = ticket_approval_action(factory, _caller(board, EDITOR), ticket)
    assert not current["satisfied"] and current["requirements"][0]["status"] == "stale"
    with pytest.raises(OmnigentError) as conflict:
        ticket_approval_action(
            factory,
            _caller(board, EDITOR),
            ticket,
            action="approve",
            key="legal-review",
            snapshot=view["snapshot"],
        )
    assert conflict.value.code == ErrorCode.CONFLICT
    fresh = ticket_approval_action(
        factory,
        _caller(board, EDITOR),
        ticket,
        action="approve",
        key="legal-review",
        snapshot=current["snapshot"],
    )
    withdrawn = ticket_approval_action(
        factory,
        _caller(board, OWNER),
        ticket,
        action="revoke",
        grant_id=fresh["grants"][0]["id"],
        snapshot=ticket_approval_action(factory, _caller(board, OWNER), ticket)["snapshot"],
    )
    assert withdrawn["requirements"][0]["status"] == "revoked"


def test_registered_non_git_revisions_cannot_revive_old_grants(
    board: tuple[FactoryRuntime, str],
) -> None:
    from omnigent.factory.approval_actions import ticket_approval_action

    _explicit_approval_policy(board, scoped=True)
    factory, _project = board
    owner, editor = _caller(board, OWNER), _caller(board, EDITOR)
    ticket = tickets.create_ticket(factory, owner, title="Plan")["id"]

    def register(revision: str) -> dict:
        view = ticket_approval_action(factory, owner, ticket)
        return ticket_approval_action(
            factory,
            owner,
            ticket,
            action="register_target",
            target_id="plan",
            target_name="Plan",
            revision=revision,
            snapshot=view["snapshot"],
        )

    assert not ticket_approval_action(factory, editor, ticket)["requirements"][0]["eligible"]
    register("version-a")
    view = ticket_approval_action(factory, editor, ticket)
    signed = ticket_approval_action(
        factory,
        editor,
        ticket,
        action="approve",
        key="legal-review",
        target_id="plan",
        snapshot=view["snapshot"],
    )
    assert signed["satisfied"]
    register("version-b")
    restored = register("version-a")
    assert restored["targets"][0]["generation"] == 3
    assert restored["requirements"][0]["status"] == "stale"
    for index in range(7):
        current = ticket_approval_action(factory, owner, ticket)
        ticket_approval_action(
            factory,
            owner,
            ticket,
            action="register_target",
            target_id=f"plan-{index}",
            target_name="Plan",
            revision="first",
            snapshot=current["snapshot"],
        )
    before = factory.tickets.get_ticket(owner.project.id, ticket)
    current = ticket_approval_action(factory, owner, ticket)
    with pytest.raises(OmnigentError):
        ticket_approval_action(
            factory,
            owner,
            ticket,
            action="register_target",
            target_id="overflow",
            target_name="Plan",
            revision="first",
            snapshot=current["snapshot"],
        )
    assert factory.tickets.get_ticket(owner.project.id, ticket) == before


@pytest.mark.parametrize("operation", ["revoke", "leave", "downgrade"])
def test_access_removal_survives_a_damaged_approval_policy(
    board: tuple[FactoryRuntime, str], operation: str
) -> None:
    from omnigent.db.db_models import SqlProject
    from omnigent.factory.project_settings import factory_settings
    from omnigent.stores.project_store.sqlalchemy_store import encode_config

    _explicit_approval_policy(board)
    factory, project_id = board
    owner = _caller(board, OWNER)
    settings = factory_settings(owner.project.config)
    original = settings["work_rules"]
    settings["work_rules"] = {**original, "approvals": None}
    with factory.tickets._session_immediate("damage_test_approval_policy") as session:
        row = session.get(SqlProject, (0, project_id))
        row.config = encode_config({**owner.project.config, "factory": settings})
    # Exact Editor selectors can gain a signer on Manager -> Editor, despite
    # the lower numeric access level. It must not use the removal fallback.
    with pytest.raises(OmnigentError):
        factory.access_provider.grant(owner.project, MANAGER, LEVEL_EDIT, actor=OWNER)
    if operation == "downgrade":
        factory.access_provider.grant(owner.project, EDITOR, LEVEL_READ, actor=OWNER)
    else:
        factory.access_provider.revoke(
            owner.project, EDITOR, actor=EDITOR if operation == "leave" else OWNER
        )
    current = factory.project(project_id)
    assert factory.project_level(current, EDITOR) == (
        LEVEL_READ if operation == "downgrade" else None
    )
    assert (
        factory_settings(current.config)["work_rules"]["policy_lineage"]
        != original["policy_lineage"]
    )


def test_converted_policy_preserves_legacy_label_authority_for_older_clients(
    board: tuple[FactoryRuntime, str],
    db_uri: str,
) -> None:
    from omnigent.errors import ErrorCode
    from omnigent.factory.approval_actions import ticket_approval_action
    from tests._helpers.statements import recorded_statements

    _explicit_approval_policy(board)
    factory, project = board
    owner, editor = _caller(board, OWNER), _caller(board, EDITOR)
    worker = identities.create_identity(factory, owner, name="Worker")["id"]
    agent = _caller(board, OWNER, _working_as(db_uri, project, worker))
    ticket = tickets.create_ticket(factory, editor, title="Non-Git review")["id"]
    before = factory.tickets.get_ticket(project, ticket)
    existing = factory.tickets.list_tickets(project).items
    labels = [{"key": "approved", "value": "a" * 40}]
    for caller in (editor, agent):
        with pytest.raises(OmnigentError) as refused:
            tickets.create_ticket(factory, caller, title="Forged approval", labels=labels)
        assert refused.value.code == ErrorCode.FORBIDDEN
        with recorded_statements(db_uri) as statements, pytest.raises(OmnigentError) as refused:
            tickets.update_ticket(factory, caller, ticket, add_labels=labels)
        assert refused.value.code == ErrorCode.FORBIDDEN
        if caller.source_session_id is not None:
            # Preflight reads plus one authority refresh in the write transaction.
            assert sum("FROM project_identities" in sql for sql in statements) == 3
        assert factory.tickets.get_ticket(project, ticket) == before
        assert factory.tickets.list_tickets(project).items == existing
    with pytest.raises(OmnigentError) as refused:
        tickets.update_ticket(
            factory, owner, ticket, add_labels=[{"key": "approved", "value": "not-a-sha"}]
        )
    assert refused.value.code == ErrorCode.INVALID_INPUT
    assert factory.tickets.get_ticket(project, ticket) == before
    tickets.update_ticket(factory, owner, ticket, add_labels=labels)
    assert factory.tickets.get_ticket(project, ticket).labels == labels
    view = ticket_approval_action(factory, editor, ticket)
    assert not view["satisfied"]
    granted = ticket_approval_action(
        factory, editor, ticket, action="approve", key="legal-review", snapshot=view["snapshot"]
    )
    assert granted["satisfied"]


def test_explicit_sign_off_journey(board: tuple[FactoryRuntime, str]) -> None:
    """Snapshot signing preserves existing authority, ask semantics and human audit attribution."""
    from omnigent.errors import ErrorCode

    factory, project = board
    owner, manager, editor = [_caller(board, person) for person in (OWNER, MANAGER, EDITOR)]
    ticket = tickets.create_ticket(factory, editor, title="A feature")["id"]
    tickets.update_ticket(
        factory,
        owner,
        ticket,
        add_labels=[
            {"key": "kind", "value": "feature"},
            {"key": "risk", "value": "Review the rollout"},
            {"key": "needs-human"},
            {"key": "approved", "value": "a" * 40},
            {"key": "approved-pr1", "value": "b" * 40},
        ],
    )
    view = sign_off_actions.get_sign_offs(factory, manager, ticket)
    assert [(item["key"], item["action"]) for item in view["pending"]] == [
        ("risk-ok", "approve"),
        ("product-ok", "approve"),
    ]
    assert view["stored_commits"] == [
        {"key": "approved", "sha": "a" * 40, "freshness": "unverified"}
    ]
    for caller in (
        editor,
        FactoryCaller(OWNER, owner.project, LEVEL_READ),
        _caller(board, OWNER, uuid.uuid4().hex),
    ):
        refused = sign_off_actions.get_sign_offs(factory, caller, ticket)
        assert all(not item["eligible"] and item["action"] is None for item in refused["pending"])
        with pytest.raises(OmnigentError) as error:
            sign_off_actions.approve_sign_off(
                factory, caller, ticket, key="product-ok", snapshot=refused["snapshot"]
            )
        assert error.value.code == ErrorCode.FORBIDDEN
    for key in ("approved", "owner-ok", "gate-ok", "approved-pr1"):
        with pytest.raises(OmnigentError) as error:
            sign_off_actions.approve_sign_off(
                factory, manager, ticket, key=key, snapshot=view["snapshot"]
            )
        assert error.value.code == ErrorCode.INVALID_INPUT
    signed = sign_off_actions.approve_sign_off(
        factory, manager, ticket, key="product-ok", snapshot=view["snapshot"]
    )
    assert [item["key"] for item in signed["pending"]] == ["risk-ok"]
    assert tickets.get_ticket(factory, manager, ticket)["ask"] is not None
    with pytest.raises(OmnigentError) as error:
        sign_off_actions.approve_sign_off(
            factory, manager, ticket, key="risk-ok", snapshot=view["snapshot"]
        )
    assert error.value.code == ErrorCode.CONFLICT
    sign_off_actions.approve_sign_off(
        factory, manager, ticket, key="risk-ok", snapshot=signed["snapshot"]
    )
    assert tickets.get_ticket(factory, manager, ticket)["ask"] is None
    events = tickets.list_events(factory, owner, ticket)["data"]
    assert events[-1]["user_id"] == MANAGER and events[-1]["session_id"] is None
    assert events[-1]["payload"]["sign_off"] == {
        "key": "risk-ok",
        "scope": "ticket",
        "snapshot": signed["snapshot"],
    }
    assert events[-1]["payload"]["cleared_by"] == "risk-ok"
    assert factory.tickets.get_ticket(project, ticket).labels[-2:] == [
        {"key": "product-ok", "value": ""},
        {"key": "risk-ok", "value": ""},
    ]


def test_sign_off_snapshot_and_revocation(board: tuple[FactoryRuntime, str]) -> None:
    """Old views cannot be replayed after policy, content or access changes."""
    from omnigent.errors import ErrorCode
    from omnigent.factory.work_rules import default_work_rules

    factory, project = board
    owner, manager = _caller(board, OWNER), _caller(board, MANAGER)
    ticket = tickets.create_ticket(
        factory, owner, title="Review", labels=[{"key": "risk", "value": "Rollout"}]
    )["id"]
    for mutate in (
        lambda: tickets.update_ticket(factory, owner, ticket, description="New context"),
        lambda: factory.settings.update(
            project, actor_user_id=OWNER, changes={"work_rules": default_work_rules().document()}
        ),
    ):
        view = sign_off_actions.get_sign_offs(factory, _caller(board, MANAGER), ticket)
        mutate()
        with pytest.raises(OmnigentError) as error:
            sign_off_actions.approve_sign_off(
                factory, manager, ticket, key="risk-ok", snapshot=view["snapshot"]
            )
        assert error.value.code == ErrorCode.CONFLICT
    for level in (LEVEL_EDIT, None):
        view = sign_off_actions.get_sign_offs(factory, _caller(board, MANAGER), ticket)
        if level is None:
            factory.access_provider.revoke(owner.project, MANAGER, actor=OWNER)
        else:
            factory.access_provider.grant(owner.project, MANAGER, level, actor=OWNER)
        with pytest.raises(OmnigentError) as error:
            sign_off_actions.approve_sign_off(
                factory, manager, ticket, key="risk-ok", snapshot=view["snapshot"]
            )
        assert error.value.code == ErrorCode.FORBIDDEN
        assert "risk-ok" not in {
            label["key"] for label in factory.tickets.get_ticket(project, ticket).labels
        }
        if level is not None:
            factory.access_provider.grant(owner.project, MANAGER, LEVEL_MANAGE, actor=OWNER)
    # Imported requesters owe a commit-bound owner decision, never a ticket-wide action.
    outside = factory.tickets.create_ticket(
        project,
        title="Imported",
        description="",
        stage_id="open",
        actor=owner.actor,
        requested_by="github:contributor",
    ).id
    pending = sign_off_actions.get_sign_offs(factory, _caller(board, OWNER), outside)["pending"]
    assert next(item for item in pending if item["key"] == "owner-ok")["action"] is None


def test_concurrent_sign_offs(board: tuple[FactoryRuntime, str]) -> None:
    """Two simultaneous submissions of one requirement produce exactly one audited decision."""
    from concurrent.futures import ThreadPoolExecutor

    from omnigent.errors import ErrorCode

    factory, _project = board
    owner = _caller(board, OWNER)
    ticket = tickets.create_ticket(factory, owner, title="Rollout", labels=[{"key": "risk"}])["id"]
    snapshot = sign_off_actions.get_sign_offs(factory, owner, ticket)["snapshot"]

    def submit() -> str:
        try:
            sign_off_actions.approve_sign_off(
                factory, owner, ticket, key="risk-ok", snapshot=snapshot
            )
            return "accepted"
        except OmnigentError as exc:
            assert exc.code == ErrorCode.CONFLICT
            return "conflict"

    with ThreadPoolExecutor(max_workers=2) as pool:
        assert sorted(pool.map(lambda _: submit(), range(2))) == ["accepted", "conflict"]
    events = tickets.list_events(factory, owner, ticket)["data"]
    assert sum("sign_off" in event["payload"] for event in events) == 1


@pytest.mark.parametrize("reviewer_author", [OWNER, MANAGER, EDITOR])
def test_reviewer_handover_journey(
    board: tuple[FactoryRuntime, str], db_uri: str, reviewer_author: str
) -> None:
    """Persisted role selection, session rollover and deletion must agree across stores."""
    factory, project = board
    first, second = [
        identities.create_identity(factory, _caller(board, OWNER), name=name)["id"]
        for name in ("First", "Second")
    ]
    identities.set_reviewer(factory, _caller(board, OWNER), [first, second])
    ticket = tickets.create_ticket(factory, _caller(board, EDITOR), title="Ready for review")["id"]
    sessions = [_working_as(db_uri, project, identity) for identity in (first, second)]

    def approve(session: str, sha: str) -> None:
        tickets.update_ticket(
            factory,
            _caller(board, reviewer_author, session),
            ticket,
            add_labels=[{"key": "approved", "value": sha}],
        )
        assert {
            label["key"]: label["value"]
            for label in factory.tickets.get_ticket(project, ticket).labels
        }["approved"] == sha

    for session, sha in zip(sessions, ("a" * 40, "b" * 40), strict=True):
        approve(session, sha)
    replacement = _working_as(db_uri, project, first)
    with pytest.raises(OmnigentError):
        approve(sessions[0], "c" * 40)
    approve(replacement, "d" * 40)
    identities.delete_identity(factory, _caller(board, OWNER), first)
    listed = identities.list_identities(factory, _caller(board, OWNER), after=None, limit=50)
    assert listed["reviewer_identity_ids"] == [second]
    approve(sessions[1], "e" * 40)


@pytest.mark.parametrize("operation", ["create", "update"])
def test_reviewer_approval_locks_its_active_session_binding(
    board: tuple[FactoryRuntime, str],
    db_uri: str,
    monkeypatch: pytest.MonkeyPatch,
    operation: str,
) -> None:
    """A reviewer rollover serializes with approval instead of racing its binding check."""
    from concurrent.futures import ThreadPoolExecutor
    from threading import Event

    factory, project = board
    reviewer = identities.create_identity(factory, _caller(board, OWNER), name="Reviewer")["id"]
    identities.set_reviewer(factory, _caller(board, OWNER), reviewer)
    ticket = tickets.create_ticket(factory, _caller(board, EDITOR), title="Review")["id"]
    previous = _working_as(db_uri, project, reviewer)
    replacement = _working_as(db_uri, project, reviewer, active=False)
    locked, release, rollover_started, rollover_finished = (Event() for _ in range(4))
    get_identity = factory.identities.get_identity

    def hold_locked_binding(
        project_id: str,
        identity_id: str,
        *,
        session=None,
        lock: bool = False,
    ):
        current = get_identity(project_id, identity_id, session=session, lock=lock)
        if session is not None and lock:
            locked.set()
            assert release.wait(5)
        return current

    monkeypatch.setattr(factory.identities, "get_identity", hold_locked_binding)

    def approve(sha: str = "a" * 40) -> str:
        caller = _caller(board, MANAGER, previous)
        labels = [{"key": "approved", "value": sha}]
        if operation == "create":
            return tickets.create_ticket(factory, caller, title="Reviewed", labels=labels)["id"]
        return tickets.update_ticket(factory, caller, ticket, add_labels=labels)["id"]

    def rollover() -> bool:
        rollover_started.set()
        try:
            return factory.identities.set_active_session(
                project, reviewer, replacement, expected=previous
            )
        finally:
            rollover_finished.set()

    with ThreadPoolExecutor(max_workers=2) as pool:
        approved = pool.submit(approve)
        assert locked.wait(5)
        moved = pool.submit(rollover)
        assert rollover_started.wait(5)
        assert not rollover_finished.wait(0.1)
        release.set()
        approved_ticket = approved.result(timeout=5)
        assert moved.result(timeout=5)

    stored = factory.tickets.get_ticket(project, approved_ticket)
    assert stored is not None and {"key": "approved", "value": "a" * 40} in stored.labels
    with pytest.raises(OmnigentError, match="Only the project owner or its reviewer"):
        approve("b" * 40)


@pytest.mark.parametrize("operation", ["create", "update"])
@pytest.mark.parametrize("change", ["unconfigure", "revoke", "rollover"])
def test_reviewer_approval_rechecks_authority_before_write(
    board: tuple[FactoryRuntime, str],
    db_uri: str,
    monkeypatch: pytest.MonkeyPatch,
    change: str,
    operation: str,
) -> None:
    """A label checked before a write cannot retain a revoked Reviewer binding."""
    factory, project = board
    owner = _caller(board, OWNER)
    reviewer = identities.create_identity(factory, owner, name="Reviewer")["id"]
    identities.set_reviewer(factory, owner, reviewer)
    previous = _working_as(db_uri, project, reviewer)
    caller = _caller(board, MANAGER, previous)
    ticket = (
        tickets.create_ticket(factory, owner, title="Review")["id"]
        if operation == "update"
        else None
    )
    before = factory.tickets.list_tickets(project).items
    events = factory.tickets.list_events(project, ticket).items if ticket else []
    # The service creates through the store's recording entry point, which the patch must wrap.
    method = "create_ticket_recording" if operation == "create" else "edit_ticket"
    write = getattr(factory.tickets, method)

    def change_before_write(*args, **kwargs):
        if change == "unconfigure":
            identities.set_reviewer(factory, owner, [])
        elif change == "revoke":
            factory.identities.set_active_session(project, reviewer, None)
        else:
            _working_as(db_uri, project, reviewer)
        return write(*args, **kwargs)

    monkeypatch.setattr(factory.tickets, method, change_before_write)
    refusal = "Only the project owner or its reviewer"
    with pytest.raises(OmnigentError, match=refusal):
        labels = [{"key": "approved", "value": "a" * 40}]
        if ticket:
            tickets.update_ticket(factory, caller, ticket, add_labels=labels)
        else:
            tickets.create_ticket(factory, caller, title="Reviewed", labels=labels)
    assert factory.tickets.list_tickets(project).items == before
    if ticket:
        assert factory.tickets.list_events(project, ticket).items == events


def test_reviewer_approval_retains_the_manager_authors_level_cap(
    board: tuple[FactoryRuntime, str], db_uri: str, monkeypatch: pytest.MonkeyPatch
) -> None:
    """The locked access refresh never restores authority removed by the turn cap."""
    from dataclasses import replace

    factory, project = board
    reviewer = identities.create_identity(factory, _caller(board, OWNER), name="Reviewer")["id"]
    identities.set_reviewer(factory, _caller(board, OWNER), reviewer)
    session = _working_as(db_uri, project, reviewer)
    ticket = tickets.create_ticket(factory, _caller(board, EDITOR), title="Review")["id"]
    caller = replace(_caller(board, MANAGER, session), level=LEVEL_EDIT, level_cap=LEVEL_EDIT)
    observed: list[tuple[int, int | None]] = []
    given_sign_offs = tickets.given_sign_offs

    def capture_effective_level(current: FactoryCaller, *args, **kwargs):
        observed.append((current.level, current.level_cap))
        return given_sign_offs(current, *args, **kwargs)

    monkeypatch.setattr(tickets, "given_sign_offs", capture_effective_level)
    before = factory.tickets.get_ticket(project, ticket)
    events = factory.tickets.list_events(project, ticket).items
    with pytest.raises(OmnigentError, match="Only the project owner or its reviewer"):
        tickets.update_ticket(
            factory,
            caller,
            ticket,
            add_labels=[{"key": "approved", "value": "a" * 40}],
        )
    assert observed == [(LEVEL_EDIT, LEVEL_EDIT)]
    assert factory.tickets.get_ticket(project, ticket) == before
    assert factory.tickets.list_events(project, ticket).items == events


def test_routed_ask_journey(board: tuple[FactoryRuntime, str]) -> None:
    """A routed question persists its audience and clears only through its recipient's reply."""
    from omnigent.factory.work_rules import default_work_rules

    factory, _project = board
    factory.settings.update(
        _project, actor_user_id=OWNER, changes={"work_rules": default_work_rules().document()}
    )
    editor, owner = _caller(board, EDITOR), _caller(board, OWNER)
    ticket = tickets.create_ticket(factory, editor, title="Confirm the wording")["id"]
    raised = tickets.update_ticket(
        factory,
        owner,
        ticket,
        add_labels=[{"key": "needs-human"}],
        comment="@Editor which wording?",
    )
    ask = raised["ask"]
    assert ask["responders"] == [EDITOR]
    assert tickets.get_ticket(factory, editor, ticket)["ask"] == ask
    events = tickets.list_events(factory, editor, ticket)["data"]
    assert events[-2]["payload"]["audience"] == "human"
    assert (events[-1]["kind"], events[-1]["position"]) == ("ask", ask["position"])
    tickets.comment_on_ticket(factory, _caller(board, MANAGER), ticket, text="I can help")
    assert tickets.get_ticket(factory, editor, ticket)["ask"] == ask
    answered = tickets.comment_on_ticket(factory, editor, ticket, text="Use the first version")
    assert answered["ticket"]["ask"] is None
    assert "needs-human" not in {label["key"] for label in answered["ticket"]["labels"]}
    events = tickets.list_events(factory, editor, ticket)["data"]
    assert events[-2]["payload"]["cleared_by"] == "comment"
    # An unclassified ticket's landing advice must not hold an answered sign-off ask open.
    raised = tickets.update_ticket(
        factory,
        owner,
        ticket,
        add_labels=[{"key": "risk", "value": "Check rollout"}, {"key": "needs-human"}],
        comment="risk approval please",
    )
    assert raised["ask"]["reason"] == "risk-ok"
    signed = tickets.update_ticket(
        factory, _caller(board, MANAGER), ticket, add_labels=[{"key": "risk-ok"}]
    )
    assert signed["ask"] is None

    from omnigent.factory.work_rules import default_work_rules

    rules = default_work_rules().document()
    rules["kinds"].append(
        {
            "id": "incident",
            "name": "Incident",
            "land": {"non_owner": {"allowed": True, "requires": ["approved", "product-ok"]}},
        }
    )
    factory.settings.update(_project, actor_user_id=OWNER, changes={"work_rules": rules})
    owner, editor = _caller(board, OWNER), _caller(board, EDITOR)
    custom = tickets.create_ticket(factory, editor, title="Review incident policy")["id"]
    raised = tickets.update_ticket(
        factory,
        owner,
        custom,
        add_labels=[{"key": "kind", "value": "incident"}, {"key": "needs-human"}],
        comment="product approval please",
    )
    assert raised["ask"]["reason"] == "product-ok" and MANAGER in raised["ask"]["responders"]
    signed = tickets.update_ticket(
        factory, _caller(board, MANAGER), custom, add_labels=[{"key": "product-ok"}]
    )
    assert signed["ask"] is None
    # Advisory policy must not become a new completion-stage gate.
    assert (
        tickets.update_ticket(factory, owner, custom, stage_id="done")["completed_at"] is not None
    )


def test_configured_kind_policy_grid(board: tuple[FactoryRuntime, str]) -> None:
    # Real policy storage plus requester/overlay grids guard mismatched consumers and name aliases.
    import itertools

    from omnigent.factory.asks import route_ask
    from omnigent.factory.project_settings import factory_settings
    from omnigent.factory.signoffs import land_gate, pending_sign_offs
    from omnigent.factory.stages import default_stages
    from omnigent.factory.work_rules import default_work_rules

    factory, project_id = board
    document = default_work_rules().document()
    choices = [
        None,
        *(
            {"allowed": allowed, "requires": requirements}
            for allowed, requirements in itertools.product(
                (False, True),
                (
                    ["approved"],
                    ["approved", "product-ok"],
                    ["approved", "risk-ok"],
                    ["approved", "owner-ok"],
                    ["approved", "product-ok", "risk-ok", "owner-ok"],
                ),
            )
        ),
    ]
    for index, profile in enumerate(choices):
        land = {"non_owner": profile}
        if profile is not None:
            land["owner"] = profile
        document["kinds"].append({"id": f"custom-{index}", "name": "Feature", "land": land})
    factory.settings.update(project_id, actor_user_id=OWNER, changes={"work_rules": document})
    settings = factory_settings(_caller(board, OWNER).project.config)
    sha = "a" * 40
    for index, requester, risk, supplied in itertools.product(
        range(len(choices)),
        (OWNER, EDITOR, "github:outside", None),
        (False, True),
        (None, sha, "b" * 40),
    ):
        profile = choices[index]
        if profile is None and requester == OWNER:
            profile = {"allowed": True, "requires": ["approved"]}
        required = set(profile["requires"]) - {"approved"} if profile else set()
        if risk:
            required.add("risk-ok")
        if requester == "github:outside":
            required.add("owner-ok")
        labels = [{"key": "kind", "value": f" CUSTOM-{index} "}, {"key": "approved", "value": sha}]
        if risk:
            labels.append({"key": "risk", "value": "Check rollout"})
        if supplied:
            labels.extend(
                {"key": key, "value": supplied} for key in ("product-ok", "risk-ok", "owner-ok")
            )
        options = {"requested_by": requester, "owner": OWNER, "settings": settings}
        pending = pending_sign_offs(labels, **options)
        owed = set() if supplied else required
        blocked = profile is None or not profile["allowed"]
        assert set(pending) == owed
        decision = land_gate(labels, stage=default_stages().initial, sha=sha, **options)
        stale_owner = supplied is not None and supplied != sha and "owner-ok" in required
        assert decision.may_land == (not blocked and not owed and not stale_owner)
        ask = route_ask(
            labels,
            members={OWNER: LEVEL_MANAGE, MANAGER: LEVEL_MANAGE, EDITOR: LEVEL_EDIT},
            asker=None,
            question="product approval please",
            **options,
        )
        if "owner-ok" in owed:
            assert ask.reason == "owner-ok" and ask.responders == (OWNER,)
        elif owed & {"risk-ok", "product-ok"}:
            assert ask.reason in owed and MANAGER in ask.responders
    # Reclassifying and renaming retain their existing authorities; a name isn't a profile.
    document["kinds"][-1]["name"] = "Fix"
    factory.settings.update(project_id, actor_user_id=OWNER, changes={"work_rules": document})
    repaired_settings = factory_settings(_caller(board, OWNER).project.config)
    labels = [{"key": "kind", "value": "custom-10"}, {"key": "approved", "value": sha}]
    assert pending_sign_offs(
        labels, requested_by=EDITOR, owner=OWNER, settings=repaired_settings
    ) == ["risk-ok", "product-ok", "owner-ok"]

    # A valid strict policy still blocks an unclassified owner request, including local mode.
    strict = default_work_rules().document()
    for kind in strict["kinds"]:
        kind["file_by"] = "owner"
        for requester_class in ("owner", "non_owner"):
            kind["land"][requester_class] = {
                "allowed": False,
                "requires": ["approved", "product-ok", "risk-ok", "owner-ok"],
            }
    for owner in (OWNER, None):
        for kind_id in ("", "unknown"):
            labels = [{"key": "approved", "value": sha}, {"key": "kind", "value": kind_id}]
            decision = land_gate(
                labels,
                stage=default_stages().initial,
                requested_by=owner,
                owner=owner,
                settings={"work_rules": strict},
            )
            assert not decision.may_land


def test_explicit_approval_gate_pauses_actions_without_state_reads_or_resurrection(
    board: tuple[FactoryRuntime, str],
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    from omnigent.factory.approval_actions import ticket_approval_action

    _explicit_approval_policy(board)
    factory, _project = board
    owner, editor = _caller(board, OWNER), _caller(board, EDITOR)
    ticket = tickets.create_ticket(factory, owner, title="Approval availability")["id"]
    view = sign_off_actions.get_sign_offs(factory, editor, ticket)
    granted = sign_off_actions.approve_sign_off(
        factory, editor, ticket, key="legal-review", snapshot=view["snapshot"]
    )
    assert granted["satisfied"]
    live = {"enabled": True}
    monkeypatch.setattr(factory, "_approval_policies_enabled", lambda: live["enabled"])
    live["enabled"] = False
    with monkeypatch.context() as blocked:

        def unexpected_read(*args, **kwargs):
            pytest.fail("Paused approval dispatch must not access approval state")

        blocked.setattr(factory.tickets, "read_approval_context", unexpected_read)
        blocked.setattr(factory.tickets, "list_events_of_kind", unexpected_read)
        blocked.setattr(factory.tickets, "edit_ticket", unexpected_read)
        with pytest.raises(OmnigentError, match="unavailable"):
            sign_off_actions.get_sign_offs(factory, editor, ticket)
        for action in ("approve", "revoke", "register_target"):
            with pytest.raises(OmnigentError, match="unavailable"):
                sign_off_actions.approve_sign_off(
                    factory,
                    editor,
                    ticket,
                    key="legal-review",
                    action=action,
                    snapshot=granted["snapshot"],
                )
    with pytest.raises(OmnigentError, match="unavailable"):
        tickets.update_ticket(factory, owner, ticket, title="Changed while paused")
    live["enabled"] = True
    resumed = ticket_approval_action(factory, editor, ticket)
    assert resumed["satisfied"]
    assert resumed["grants"] == granted["grants"]


@pytest.mark.parametrize("stored", [[], {}, {"format": "1"}, {"format": 0}, {"format": True}])
@pytest.mark.parametrize("enabled", [False, True])
def test_damaged_legacy_rules_preserve_sharing_and_strict_signoffs(
    board: tuple[FactoryRuntime, str],
    stored: object,
    enabled: bool,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    from omnigent.db.db_models import SqlProject
    from omnigent.factory.project_settings import factory_settings
    from omnigent.stores.project_store.sqlalchemy_store import encode_config

    factory, project = board
    owner = _caller(board, OWNER)
    ticket = tickets.create_ticket(
        factory,
        _caller(board, MANAGER),
        title="Legacy repair",
        labels=[{"key": "kind", "value": "feature"}, {"key": "risk", "value": "Check rollout"}],
    )["id"]
    settings = factory_settings(owner.project.config)
    settings["work_rules"] = stored
    with factory.tickets._session_immediate("seed_damaged_legacy_rules") as session:
        session.get(SqlProject, (0, project)).config = encode_config(
            {**owner.project.config, "factory": settings}
        )
    monkeypatch.setattr(factory, "_approval_policies_enabled", lambda: enabled)
    factory.access_provider.grant(
        owner.project, "new-member@example.test", LEVEL_EDIT, actor=OWNER
    )
    factory.access_provider.grant(owner.project, EDITOR, LEVEL_MANAGE, actor=OWNER)
    manager = _caller(board, MANAGER)
    view = sign_off_actions.get_sign_offs(factory, manager, ticket)
    assert {item["key"] for item in view["pending"]} == {"risk-ok", "product-ok"}
    signed = sign_off_actions.approve_sign_off(
        factory, manager, ticket, key="risk-ok", snapshot=view["snapshot"]
    )
    assert [item["key"] for item in signed["pending"]] == ["product-ok"]
    current = factory.project(project)
    assert factory_settings(current.config)["work_rules"] == stored
