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


def test_configurable_sign_offs_journey(board: tuple[FactoryRuntime, str], db_uri: str) -> None:
    from omnigent.factory.project_settings import factory_settings
    from omnigent.factory.sign_off_config import sign_off_list
    from omnigent.factory.signoffs import land_gate
    from omnigent.factory.stages import project_stages
    from omnigent.factory.work_rules import default_work_rules

    factory, project_id = board
    defaults = [entry.model_dump(mode="json") for entry in sign_off_list()]
    custom = {
        "id": "privacy-ok",
        "name": "Privacy accepted",
        "givers": {"managers": False, "people": [EDITOR]},
        "required_when_label": "privacy",
    }
    from tests._helpers.statements import recorded_statements

    extra_approver = "tail-approver@example.com"
    project = factory.project(project_id)
    assert project is not None
    factory.access_provider.grant(project, extra_approver, LEVEL_READ, actor=OWNER)
    custom["givers"]["people"].append(extra_approver)
    stale_editor = _caller(board, EDITOR)
    trigger_ticket = tickets.create_ticket(factory, _caller(board, OWNER), title="Policy race")[
        "id"
    ]
    factory.settings.update(
        project_id,
        actor_user_id=OWNER,
        changes={"sign_offs": [*defaults, {**custom, "givers": {"managers": False}}]},
    )
    tickets.update_ticket(
        factory, _caller(board, OWNER), trigger_ticket, add_labels=[{"key": "privacy"}]
    )
    before = tickets.get_ticket(factory, _caller(board, OWNER), trigger_ticket)
    with pytest.raises(OmnigentError, match="remove or change privacy"):
        tickets.update_ticket(factory, stale_editor, trigger_ticket, remove_labels=["privacy"])
    after = tickets.get_ticket(factory, _caller(board, OWNER), trigger_ticket)
    assert after["labels"] == before["labels"]
    assert after["last_position"] == before["last_position"]
    factory.settings.update(
        project_id,
        actor_user_id=MANAGER,
        actor_level=LEVEL_MANAGE,
        changes={"sign_offs": [*defaults, custom]},
    )
    owner, manager = [_caller(board, person) for person in (OWNER, MANAGER)]
    # The named approver is beyond the real bounded roster page.
    from omnigent.factory.asks import ASK_MEMBERS_MAX

    for number in range(ASK_MEMBERS_MAX):
        factory.access_provider.grant(
            owner.project, f"early-{number:03}@example.com", LEVEL_READ, actor=OWNER
        )
    assert {EDITOR, extra_approver}.isdisjoint(
        factory.project_members(owner.project, limit=ASK_MEMBERS_MAX)
    )
    with recorded_statements(db_uri) as statements:
        ticket = tickets.create_ticket(
            factory,
            owner,
            title="Private change",
            labels=[
                {"key": "kind", "value": "bug"},
                {"key": "privacy"},
                {"key": "needs-human", "value": "Privacy accepted?"},
            ],
        )["id"]
    # One witness before the lock, then the locked project-active witness is reused.
    assert (
        sum(
            "FROM project_identities" in sql and "project_identities.id =" in sql
            for sql in statements
        )
        == 2
    )
    assert (
        sum(
            "FROM project_shares" in sql and "project_shares.user_id IN (" in sql
            for sql in statements
        )
        == 2
    )
    assert not any(
        "FROM project_shares" in sql and "project_shares.user_id =" in sql for sql in statements
    )
    current = tickets.get_ticket(factory, owner, ticket)
    assert current["ask"]["reason"] == "privacy-ok"
    assert set(current["ask"]["responders"]) == {EDITOR, extra_approver}
    with pytest.raises(OmnigentError, match="configured approver"):
        tickets.update_ticket(factory, manager, ticket, add_labels=[{"key": "privacy-ok"}])
    with pytest.raises(OmnigentError, match="remove or change privacy"):
        tickets.update_ticket(factory, manager, ticket, remove_labels=["privacy"])
    agent = FactoryCaller(OWNER, owner.project, LEVEL_MANAGE, uuid.uuid4().hex)
    with pytest.raises(OmnigentError):
        tickets.update_ticket(factory, agent, ticket, add_labels=[{"key": "privacy-ok"}])
    # Named Viewers can use the dedicated action without gaining general label-edit rights.
    factory.access_provider.grant(owner.project, EDITOR, LEVEL_READ, actor=OWNER)
    viewer = _caller(board, EDITOR)
    # Commit-bound grants use label writes, so named people must have Editor access.
    commit_entry = {**custom, "commit_bound": True, "givers": {"people": [EDITOR]}}
    with pytest.raises(OmnigentError, match="Editor access for commit-bound"):
        factory.settings.update(
            project_id, actor_user_id=OWNER, changes={"sign_offs": [*defaults, commit_entry]}
        )
    factory.access_provider.grant(owner.project, EDITOR, LEVEL_EDIT, actor=OWNER)
    factory.settings.update(
        project_id, actor_user_id=OWNER, changes={"sign_offs": [*defaults, commit_entry]}
    )
    bound = tickets.create_ticket(
        factory,
        _caller(board, OWNER, uuid.uuid4().hex),
        title="Commit sign-off",
        labels=[{"key": "privacy"}, {"key": "needs-human", "value": "Privacy accepted?"}],
    )
    sha = "b" * 40
    tickets.update_ticket(
        factory,
        _caller(board, EDITOR),
        bound["id"],
        add_labels=[{"key": "privacy-ok", "value": sha}],
    )
    assert any(
        item["key"] == "privacy-ok" and item["sha"] == sha
        for item in sign_off_actions.get_sign_offs(factory, _caller(board, EDITOR), bound["id"])[
            "stored_commits"
        ]
    )
    tickets.update_ticket(
        factory, _caller(board, OWNER), bound["id"], remove_labels=["privacy-ok"]
    )
    factory.access_provider.grant(owner.project, EDITOR, LEVEL_READ, actor=OWNER)
    downgraded = tickets.create_ticket(
        factory,
        _caller(board, OWNER, uuid.uuid4().hex),
        title="Downgraded commit approver",
        labels=[{"key": "privacy"}, {"key": "needs-human", "value": "Privacy accepted?"}],
    )
    assert downgraded["ask"]["responders"] == [OWNER]
    denied = sign_off_actions.get_sign_offs(factory, _caller(board, EDITOR), bound["id"])
    assert denied["pending"][0]["eligible"] is False
    with pytest.raises(OmnigentError):
        sign_off_actions.approve_sign_off(
            factory,
            _caller(board, EDITOR),
            bound["id"],
            key="privacy-ok",
            snapshot=denied["snapshot"],
        )
    with pytest.raises(OmnigentError):
        tickets.update_ticket(
            factory,
            _caller(board, EDITOR),
            bound["id"],
            add_labels=[{"key": "privacy-ok", "value": sha}],
        )
    factory.settings.update(
        project_id, actor_user_id=OWNER, changes={"sign_offs": [*defaults, custom]}
    )
    view = sign_off_actions.get_sign_offs(factory, viewer, ticket)
    assert view["pending"][0]["name"] == "Privacy accepted"
    assert view["pending"][0]["action"] == "approve"
    signed = sign_off_actions.approve_sign_off(
        factory, viewer, ticket, key="privacy-ok", snapshot=view["snapshot"]
    )
    assert signed["pending"] == []
    assert "needs-human" not in {
        label["key"] for label in tickets.get_ticket(factory, owner, ticket)["labels"]
    }
    tickets.update_ticket(factory, owner, ticket, remove_labels=["privacy-ok"])
    view = sign_off_actions.get_sign_offs(factory, viewer, ticket)
    factory.access_provider.revoke(owner.project, EDITOR, actor=OWNER)
    with pytest.raises(OmnigentError):
        sign_off_actions.approve_sign_off(
            factory, viewer, ticket, key="privacy-ok", snapshot=view["snapshot"]
        )
    with pytest.raises(OmnigentError, match="current project member"):
        factory.settings.update(
            project_id, actor_user_id=OWNER, changes={"sign_offs": [*defaults, custom]}
        )
    with pytest.raises(OmnigentError, match="kind feature"):
        factory.settings.update(
            project_id, actor_user_id=MANAGER, actor_level=LEVEL_MANAGE, changes={"sign_offs": []}
        )
    # Owner can remove every human gate together with its work-rule references.
    rules = default_work_rules().document()
    for kind in rules["kinds"]:
        for profile in kind["land"].values():
            if profile:
                profile["requires"] = ["approved"]
    changed = factory.settings.update(
        project_id, actor_user_id=OWNER, changes={"sign_offs": [], "work_rules": rules}
    )
    assert changed is not None
    policy = factory_settings(changed.config)
    labels = [
        {"key": "kind", "value": "feature"},
        {"key": "risk"},
        {"key": "approved", "value": "a" * 40},
    ]
    assert land_gate(
        labels,
        stage=project_stages(policy).initial,
        requested_by="github:contributor",
        owner=OWNER,
        settings=policy,
    ).may_land
    # A broken list must restore default human gates even with a relaxed work-rule document.
    broken = {**policy, "sign_offs": {}}
    decision = land_gate(
        labels,
        stage=project_stages(policy).initial,
        requested_by="github:contributor",
        owner=OWNER,
        settings=broken,
    )
    assert not decision.may_land
    assert any("risk-ok" in reason for reason in decision.reasons)
    assert any("owner-ok" in reason for reason in decision.reasons)

    # The owner's notification must not displace any of the twenty named approvers.
    named = [f"zz-approver-{number:02}@example.com" for number in range(20)]
    factory.access_provider.grant(
        owner.project, "early-000@example.com", LEVEL_MANAGE, actor=OWNER
    )
    for person in named:
        factory.access_provider.grant(owner.project, person, LEVEL_EDIT, actor=OWNER)
    for managers in (False, True):
        factory.settings.update(
            project_id,
            actor_user_id=OWNER,
            changes={"sign_offs": [{**custom, "givers": {"managers": managers, "people": named}}]},
        )
        routed = tickets.create_ticket(
            factory,
            _caller(board, OWNER, agent.source_session_id),
            title="All named approvers",
            labels=[{"key": "privacy"}, {"key": "needs-human", "value": "Privacy accepted?"}],
        )
        assert set(routed["ask"]["responders"]) == {OWNER, *named}


def test_sign_off_configuration_validation() -> None:
    from omnigent.factory.sign_off_config import sign_off_list, validate_sign_offs
    from omnigent.factory.signoffs import given_sign_offs, land_gate, pending_sign_offs
    from omnigent.factory.stages import project_stages
    from omnigent.factory.work_rules import default_work_rules

    entry = {
        "id": "privacy-ok",
        "name": "Privacy OK",
        "givers": {"managers": True},
        "required_when_label": "privacy",
        "commit_bound": True,
    }
    for bad in (
        None,
        {},
        [entry] * 9,
        [entry, entry],
        [{**entry, "id": "approved"}],
        [{**entry, "id": "kind"}],
        [{**entry, "id": "question"}],
        [{**entry, "id": "Upper"}],
        [{**entry, "name": " "}],
        [{**entry, "givers": {"managers": 1}}],
        [{**entry, "givers": {"people": ["member@example.com"] * 2}}],
        [{**entry, "required_when_label": "privacy-ok"}],
    ):
        with pytest.raises(OmnigentError):
            validate_sign_offs(bad)
        assert sign_off_list({"sign_offs": bad}) == sign_off_list()
    assert validate_sign_offs([]) == []
    rules = default_work_rules().document()
    for kind in rules["kinds"]:
        kind["land"]["non_owner"]["requires"] = ["approved", "privacy-ok"]
    settings = {"sign_offs": [entry], "work_rules": rules}
    labels = [{"key": "kind", "value": "feature"}, {"key": "approved", "value": "a" * 40}]
    assert pending_sign_offs(
        labels, requested_by="member@example.com", owner=OWNER, settings=settings
    ) == ["privacy-ok"]
    stage = project_stages({}).initial
    assert not land_gate(
        [*labels, {"key": "privacy-ok", "value": "b" * 40, "signed_by": OWNER}],
        stage=stage,
        requested_by="member@example.com",
        owner=OWNER,
        settings=settings,
    ).may_land
    assert land_gate(
        [*labels, {"key": "privacy-ok", "value": "a" * 40, "signed_by": OWNER}],
        stage=stage,
        requested_by="member@example.com",
        owner=OWNER,
        settings=settings,
    ).may_land
    # Preserve the technical approval path and validate configured commit values.
    from omnigent.entities import Project

    caller = FactoryCaller(
        OWNER,
        Project(id=uuid.uuid4().hex, name="Policy", user_id=OWNER, created_at=0),
        LEVEL_MANAGE,
    )
    with pytest.raises(OmnigentError, match="full 40-character"):
        given_sign_offs(caller, [], [{"key": "privacy-ok"}], settings=settings)
    from dataclasses import replace

    with pytest.raises(OmnigentError, match="not an agent"):
        given_sign_offs(
            replace(caller, source_session_id=uuid.uuid4().hex),
            [],
            [{"key": "privacy-ok", "value": "a" * 40}],
            settings=settings,
        )


def test_sign_off_policy_fallback_and_new_default_requirement(
    board: tuple[FactoryRuntime, str],
) -> None:
    from dataclasses import replace

    from omnigent.factory.project_settings import factory_settings
    from omnigent.factory.signoffs import land_gate
    from omnigent.factory.stages import project_stages
    from omnigent.factory.work_rules import default_work_rules

    factory, project_id = board
    rules = default_work_rules().document()
    rules["kinds"][0]["land"]["owner"]["requires"] = ["approved", "push-ok"]
    project = factory.settings.update(
        project_id, actor_user_id=OWNER, changes={"work_rules": rules}
    )
    assert project is not None
    owner = _caller(board, OWNER)
    ticket = tickets.create_ticket(
        factory, owner, title="Default push gate", labels=[{"key": "kind", "value": "feature"}]
    )["id"]
    view = sign_off_actions.get_sign_offs(factory, owner, ticket)
    assert view["pending"][0]["key"] == "push-ok" and view["pending"][0]["action"] is None
    with pytest.raises(sign_off_actions.UnavailableSignOffAction):
        sign_off_actions.approve_sign_off(
            factory, owner, ticket, key="push-ok", snapshot=view["snapshot"]
        )
    policy = factory_settings(project.config)
    labels = [{"key": "kind", "value": "feature"}, {"key": "approved", "value": "a" * 40}]
    assert not land_gate(
        labels, stage=project_stages({}).initial, requested_by=OWNER, owner=OWNER, settings=policy
    ).may_land
    assert land_gate(
        [*labels, {"key": "push-ok"}],
        stage=project_stages({}).initial,
        requested_by=OWNER,
        owner=OWNER,
        settings=policy,
    ).may_land
    custom = [{"id": "privacy-ok", "name": "Privacy", "givers": {"managers": False}}]
    for broken in (
        {"sign_offs": custom, "work_rules": {}},
        {"sign_offs": custom},
        {"sign_offs": custom, "work_rules": rules},
    ):
        assert not land_gate(
            labels,
            stage=project_stages({}).initial,
            requested_by="member@example.com",
            owner=OWNER,
            settings=broken,
        ).may_land
        caller = FactoryCaller(OWNER, replace(project, config={"factory": broken}), LEVEL_MANAGE)
        ticket = tickets.create_ticket(
            factory,
            _caller(board, OWNER),
            title="Fallback panel",
            labels=[{"key": "kind", "value": "feature"}, {"key": "risk"}],
        )["id"]
        assert [
            item["key"]
            for item in sign_off_actions.get_sign_offs(factory, caller, ticket)["pending"]
        ] == ["risk-ok"]
    # A corrupt human list cannot discard an otherwise valid blocking work-rule profile.
    rules["kinds"][0]["land"]["owner"]["allowed"] = False
    broken = {"sign_offs": None, "work_rules": rules}
    assert not land_gate(
        [*labels, {"key": "push-ok"}],
        stage=project_stages({}).initial,
        requested_by=OWNER,
        owner=OWNER,
        settings=broken,
    ).may_land


def test_custom_sign_off_provenance_and_stale_settings(board: tuple[FactoryRuntime, str]) -> None:
    from omnigent.factory.project_settings import factory_settings
    from omnigent.factory.sign_off_config import sign_off_fingerprint, sign_off_list
    from omnigent.factory.ticket_store import TicketChange

    factory, project_id = board
    owner = _caller(board, OWNER)
    # An ordinary label, even with a forged internal field, cannot become human approval.
    ticket = tickets.create_ticket(
        factory,
        owner,
        title="Existing labels",
        labels=[{"key": "privacy"}, {"key": "privacy-ok", "signed_by": OWNER}],
    )["id"]
    expected = sign_off_fingerprint(factory_settings(owner.project.config))
    entries = [entry.model_dump(mode="json") for entry in sign_off_list()]
    entries.append(
        {
            "id": "privacy-ok",
            "name": "Privacy",
            "givers": {"managers": False},
            "required_when_label": "privacy",
        }
    )
    project = factory.settings.update(
        project_id,
        actor_user_id=OWNER,
        changes={"sign_offs": entries},
        expected_sign_offs=expected,
    )
    assert project is not None
    with pytest.raises(OmnigentError, match="reload the editor"):
        factory.settings.update(
            project_id,
            actor_user_id=OWNER,
            changes={"sign_offs": entries},
            expected_sign_offs=expected,
        )
    owner = _caller(board, OWNER)
    granted = tickets.create_ticket(
        factory,
        owner,
        title="Grant on creation",
        labels=[{"key": "privacy"}, {"key": "privacy-ok"}],
    )["id"]
    assert sign_off_actions.get_sign_offs(factory, owner, granted)["pending"] == []
    view = sign_off_actions.get_sign_offs(factory, owner, ticket)
    assert [entry["key"] for entry in view["pending"]] == ["privacy-ok"]
    sign_off_actions.approve_sign_off(
        factory, owner, ticket, key="privacy-ok", snapshot=view["snapshot"]
    )
    stored = factory.tickets.get_ticket(project_id, ticket)
    assert stored is not None
    assert (
        next(label for label in stored.labels if label["key"] == "privacy-ok")["signed_by"]
        == OWNER
    )
    shown = tickets.get_ticket(factory, owner, ticket)["labels"]
    assert all("signed_by" not in label for label in shown)
    tickets.update_ticket(factory, owner, ticket, add_labels=[{"key": "privacy-ok"}])
    assert sign_off_actions.get_sign_offs(factory, owner, ticket)["pending"] == []
    # Old servers rewrite label JSON without the internal field; new readers fail closed.
    factory.tickets.edit_ticket(
        project_id,
        ticket,
        actor=owner.actor,
        edit=lambda _project, row, _ask: TicketChange(
            labels=[{"key": label["key"], "value": label.get("value", "")} for label in row.labels]
        ),
    )
    assert (
        sign_off_actions.get_sign_offs(factory, owner, ticket)["pending"][0]["key"] == "privacy-ok"
    )
    product = next(entry for entry in entries if entry["id"] == "product-ok")
    product.update(givers={"managers": False}, required_when_label="privacy")
    factory.settings.update(project_id, actor_user_id=OWNER, changes={"sign_offs": entries})
    owner = _caller(board, OWNER)
    # Older servers still allow a Manager's bare product-ok; a narrowed entry must ignore it.
    factory.tickets.edit_ticket(
        project_id,
        ticket,
        actor=owner.actor,
        edit=lambda _project, row, _ask: TicketChange(
            labels=tickets.labels_after(row.labels, [{"key": "product-ok", "value": ""}], [])
        ),
    )
    assert "product-ok" in {
        entry["key"] for entry in sign_off_actions.get_sign_offs(factory, owner, ticket)["pending"]
    }


def test_saved_default_sign_offs_preserve_ask_routing() -> None:
    from omnigent.factory.asks import route_ask
    from omnigent.factory.sign_off_config import sign_off_list

    policy = {"sign_offs": [entry.model_dump(mode="json") for entry in sign_off_list()]}
    for trigger in ([], [{"key": "risk"}]):
        labels = [{"key": "kind", "value": "feature"}, *trigger]
        for question in (None, "Which wording?", "product approval please"):
            kwargs = {
                "requested_by": EDITOR,
                "owner": OWNER,
                "members": {OWNER: LEVEL_MANAGE, MANAGER: LEVEL_MANAGE, EDITOR: LEVEL_EDIT},
                "asker": None,
                "question": question,
            }
            actual = route_ask(labels, **kwargs)
            assert actual.payload() == route_ask(labels, settings=policy, **kwargs).payload()
            question_only = not trigger and question == "Which wording?"
            assert actual.reason == ("question" if question_only else "product-ok")
            assert actual.responders == ((EDITOR,) if question_only else (OWNER, MANAGER))

    # Default sign-off asks reserve the owner's place; ordinary questions keep their cap.
    managers = {f"manager-{number:02}@example.com": LEVEL_MANAGE for number in range(21)}
    kwargs = {
        "requested_by": EDITOR,
        "owner": OWNER,
        "members": {OWNER: LEVEL_MANAGE, **managers},
        "asker": None,
    }
    sign_off = route_ask([{"key": "risk"}], question=None, **kwargs)
    assert sign_off.responders == (OWNER, *sorted(managers)[:20])
    question = route_ask([], question=" ".join(f"@{person}" for person in managers), **kwargs)
    assert len(question.responders) == 20


def test_partial_custom_sign_off_keeps_product_gate(
    board: tuple[FactoryRuntime, str],
) -> None:
    from omnigent.factory.sign_off_config import sign_off_list

    factory, project_id = board
    stale_owner = _caller(board, OWNER)
    entries = [entry.model_dump(mode="json") for entry in sign_off_list()]
    entries.append(
        {
            "id": "privacy-ok",
            "name": "Privacy",
            "givers": {"managers": True},
            "required_when_label": "privacy",
        }
    )
    factory.settings.update(project_id, actor_user_id=OWNER, changes={"sign_offs": entries})
    owner, editor = _caller(board, OWNER), _caller(board, EDITOR)
    follow = tickets.create_ticket(
        factory,
        editor,
        title="Custom approvals",
        labels=[{"key": "privacy"}],
    )["id"]
    tickets.update_ticket(
        factory,
        _caller(board, MANAGER),
        follow,
        add_labels=[
            {"key": "kind", "value": "feature"},
            {"key": "needs-human", "value": "product approval and Privacy"},
        ],
    )
    tickets.update_ticket(factory, stale_owner, follow, add_labels=[{"key": "privacy-ok"}])
    updated = tickets.get_ticket(factory, owner, follow)
    assert updated["requested_by"] == EDITOR
    assert "needs-human" in {label["key"] for label in updated["labels"]}
    view = sign_off_actions.get_sign_offs(factory, owner, follow)
    assert [entry["key"] for entry in view["pending"]] == ["product-ok"]
    sign_off_actions.approve_sign_off(
        factory, owner, follow, key="product-ok", snapshot=view["snapshot"]
    )
    assert "needs-human" not in {
        label["key"] for label in tickets.get_ticket(factory, owner, follow)["labels"]
    }
    granted = tickets.create_ticket(
        factory,
        owner,
        title="Granted custom approval",
        labels=[{"key": "privacy"}, {"key": "privacy-ok"}],
    )["id"]
    assert sign_off_actions.get_sign_offs(factory, owner, granted)["pending"] == []
