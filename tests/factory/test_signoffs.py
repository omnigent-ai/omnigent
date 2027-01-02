"""Reviewer handovers and routed asks survive real identity, ticket and event-store writes."""

from __future__ import annotations

import uuid
from collections.abc import Iterator
from dataclasses import replace
from typing import Any

import pytest

from omnigent.errors import OmnigentError
from omnigent.factory import identities, sign_off_actions, tickets
from omnigent.factory.access import FactoryCaller, creator_controls
from omnigent.factory.asks import (
    ASK_QUESTION_MAX_CHARS,
    QUESTION,
    Ask,
    answers,
    is_merge_ask_for,
    normalize_question,
)
from omnigent.factory.identity_store import SqlAlchemyProjectIdentityStore
from omnigent.factory.project_settings import factory_settings
from omnigent.factory.runtime import FactoryRuntime
from omnigent.factory.share_provider import SqlProjectShareProvider
from omnigent.factory.signoffs import given_sign_offs
from omnigent.factory.team import FactoryTeam
from omnigent.factory.ticket_store import EventActor
from omnigent.factory.work_rules import software_template, work_rules_fingerprint
from omnigent.server.auth import LEVEL_EDIT, LEVEL_MANAGE, LEVEL_READ
from omnigent.stores.agent_store.sqlalchemy_store import SqlAlchemyAgentStore
from omnigent.stores.conversation_store import PROJECT_IDENTITY_LABEL_KEY
from omnigent.stores.conversation_store.sqlalchemy_store import SqlAlchemyConversationStore
from omnigent.stores.project_store.sqlalchemy_store import SqlAlchemyProjectStore
from tests._helpers.factory_team import team_hook
from tests.factory._beta_helpers import record_project_team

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
    factory.settings.update(
        project.id,
        actor_user_id=OWNER,
        changes={"work_rules": software_template().document()},
        expected_config='"' + work_rules_fingerprint({}) + '"',
    )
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


@pytest.mark.parametrize("team", [True, False], ids=["team", "personal"])
def test_managers_give_approved_and_a_teams_managers_owner_ok(
    db_uri: str, board: tuple[FactoryRuntime, str], team: bool
) -> None:
    """Any Manager in person gives approved; owner-ok is the owner's, or on a team project a
    Manager's, in person. Agents and sessions, even a Manager's, are never in person. The
    project's row says whether it is a team's, whatever the hook would answer."""
    factory, project_id = board
    factory.factory_team = lambda _project: FactoryTeam("team-a", "principal", "host")
    if team:
        record_project_team(db_uri, project_id, "team-a")
    project, session = factory.project(project_id), uuid.uuid4().hex
    assert project is not None
    callers = {
        "owner": FactoryCaller(OWNER, project, LEVEL_MANAGE),
        "manager": FactoryCaller(MANAGER, project, LEVEL_MANAGE),
        "editor": FactoryCaller(EDITOR, project, LEVEL_EDIT),
        "viewer": FactoryCaller("viewer@example.com", project, LEVEL_READ),
        "owner_agent": FactoryCaller(OWNER, project, LEVEL_MANAGE, session),
        "manager_session": FactoryCaller(
            MANAGER, project, LEVEL_MANAGE, session, level_cap=LEVEL_MANAGE
        ),
    }
    givers = {"owner-ok": {"owner", "manager"} if team else {"owner"}}
    givers["approved"] = {"owner", "manager"}
    for key, allowed in givers.items():
        for name, caller in callers.items():
            creator = creator_controls(factory, caller, needed=True)
            label = [{"key": key, "value": "a" * 40}]
            if name in allowed:
                assert given_sign_offs(caller, (), label, creator=creator) == [key], (key, name)
            else:
                with pytest.raises(OmnigentError):
                    given_sign_offs(caller, (), label, creator=creator)
            # Whoever may give the sign-off answers its ask too.
            ask = Ask(key, (OWNER,), None)
            assert answers(caller, ask, creator=creator) is (name in allowed), (key, name)


def test_the_team_is_read_before_the_write_and_only_for_a_managers_sign_off(
    db_uri: str, board: tuple[FactoryRuntime, str]
) -> None:
    """The owner's and an Editor's comments never read the team; a team Manager's owner-ok
    reads it once, before the ticket's locked write, and an unreadable team refuses it first.
    A Manager's approved reads none."""
    import inspect

    from omnigent.errors import ErrorCode

    factory, project_id = board
    reads: list[bool] = []

    def team(_found: Any) -> FactoryTeam:
        # Whether the ticket store's locked write is running.
        reads.append(
            any(
                f.function == "write" and f.filename.endswith("ticket_store.py")
                for f in inspect.stack()
            )
        )
        return FactoryTeam("team-a", "principal", "host")

    factory.factory_team = team
    record_project_team(db_uri, project_id, "team-a")
    ticket = tickets.create_ticket(factory, _caller(board, EDITOR), title="Release")["id"]
    for person in (OWNER, EDITOR):
        tickets.update_ticket(factory, _caller(board, person), ticket, comment="Looks good")
    assert reads == []
    manager = _caller(board, MANAGER)
    tickets.update_ticket(
        factory, manager, ticket, add_labels=[{"key": "owner-ok", "value": "a" * 40}]
    )
    assert reads == [False]
    # A team Manager's comment answers an owner-ok ask routed to the owner, as the owner's would.
    asked = [{"key": "needs-human", "value": "Please accept"}]
    tickets.update_ticket(factory, _caller(board, EDITOR), ticket, add_labels=asked)
    factory.tickets.append_event(
        project_id,
        ticket,
        kind="ask",
        actor=EventActor(user_id=EDITOR, session_id=None),
        payload={"reason": "owner-ok", "responders": [OWNER], "question": "Please accept"},
    )
    answered = tickets.comment_on_ticket(factory, manager, ticket, text="Accepted")
    assert (answered["ticket"]["ask"], reads) == (None, [False, False])
    calls = team_hook(factory, None, error=RuntimeError("teams unavailable"))
    before = factory.tickets.get_ticket(project_id, ticket)
    with pytest.raises(OmnigentError) as refused:
        tickets.update_ticket(
            factory, manager, ticket, add_labels=[{"key": "owner-ok", "value": "b" * 40}]
        )
    assert refused.value.code == ErrorCode.STORAGE_UNAVAILABLE
    assert factory.tickets.get_ticket(project_id, ticket) == before
    # A Manager's `approved` needs no team, so an unreadable one never refuses it.
    calls.clear()
    approved = {"key": "approved", "value": "c" * 40}
    tickets.update_ticket(factory, manager, ticket, add_labels=[approved])
    stored = factory.tickets.get_ticket(project_id, ticket)
    assert (stored is not None and approved in stored.labels, calls) == (True, [])


@pytest.mark.parametrize("team", [True, False], ids=["team", "personal"])
def test_a_teams_managers_get_the_owners_approval_actions(
    db_uri: str, board: tuple[FactoryRuntime, str], team: bool
) -> None:
    factory, project = board
    owner = _caller(board, OWNER)
    ticket = tickets.create_ticket(factory, owner, title="Release", labels=[{"key": "risk"}])["id"]
    work = software_template().document()
    risk = next(rule for rule in work["approvals"] if rule["id"] == "risk-ok")
    risk["approvers"] = {"roles": ["owner"]}
    factory.settings.update(
        project,
        actor_user_id=OWNER,
        changes={"work_rules": work},
        expected_config=f'"{work_rules_fingerprint(factory_settings(owner.project.config))}"',
    )
    factory.factory_team = lambda _project: FactoryTeam("team-a", "principal", "host")
    if team:
        record_project_team(db_uri, project, "team-a")

    def action(person: str) -> str | None:
        view = sign_off_actions.get_sign_offs(factory, _caller(board, person), ticket)
        return next(row["action"] for row in view["approvals"] if row["id"] == "risk-ok")

    assert [action(OWNER), action(MANAGER), action(EDITOR)] == [
        "approve",
        "approve" if team else None,
        None,
    ]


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
    assert [(item["id"], item["action"]) for item in view["pending"]] == [
        ("risk-ok", "approve"),
        ("product-ok", "approve"),
    ]
    assert view["stored_commits"] == [
        {"id": "approved", "key": "approved", "sha": "a" * 40, "freshness": "unverified"}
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
                factory, caller, ticket, id="product-ok", snapshot=refused["snapshot"]
            )
        assert error.value.code == ErrorCode.FORBIDDEN
    for key in ("approved", "owner-ok", "gate-ok", "approved-pr1"):
        with pytest.raises(OmnigentError) as error:
            sign_off_actions.approve_sign_off(
                factory, manager, ticket, id=key, snapshot=view["snapshot"]
            )
        assert error.value.code == ErrorCode.INVALID_INPUT
    signed = sign_off_actions.approve_sign_off(
        factory, manager, ticket, id="product-ok", snapshot=view["snapshot"]
    )
    assert [item["id"] for item in signed["pending"]] == ["risk-ok"]
    assert tickets.get_ticket(factory, manager, ticket)["ask"] is not None
    with pytest.raises(OmnigentError) as error:
        sign_off_actions.approve_sign_off(
            factory, manager, ticket, id="risk-ok", snapshot=view["snapshot"]
        )
    assert error.value.code == ErrorCode.CONFLICT
    sign_off_actions.approve_sign_off(
        factory, manager, ticket, id="risk-ok", snapshot=signed["snapshot"]
    )
    assert tickets.get_ticket(factory, manager, ticket)["ask"] is None
    events = tickets.list_events(factory, owner, ticket)["data"]
    assert events[-1]["user_id"] == MANAGER and events[-1]["session_id"] is None
    assert events[-1]["payload"]["sign_off"] == {
        "id": "risk-ok",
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

    factory, project = board
    changed = software_template().document()
    changed["kinds"][0]["name"] = "Enhancement"
    owner, manager = _caller(board, OWNER), _caller(board, MANAGER)
    ticket = tickets.create_ticket(
        factory, owner, title="Review", labels=[{"key": "risk", "value": "Rollout"}]
    )["id"]
    for mutate in (
        lambda: tickets.update_ticket(factory, owner, ticket, description="New context"),
        lambda: factory.settings.update(
            project,
            actor_user_id=OWNER,
            changes={"work_rules": changed},
            expected_config='"'
            + work_rules_fingerprint(factory_settings(owner.project.config))
            + '"',
        ),
    ):
        view = sign_off_actions.get_sign_offs(factory, _caller(board, MANAGER), ticket)
        mutate()
        with pytest.raises(OmnigentError) as error:
            sign_off_actions.approve_sign_off(
                factory, manager, ticket, id="risk-ok", snapshot=view["snapshot"]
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
                factory, manager, ticket, id="risk-ok", snapshot=view["snapshot"]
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
    assert next(item for item in pending if item["id"] == "owner-ok")["action"] is None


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
                factory, owner, ticket, id="risk-ok", snapshot=snapshot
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
    with pytest.raises(OmnigentError, match="Only a Manager in person or the project's reviewer"):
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
    refusal = "Only a Manager in person or the project's reviewer"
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
    with pytest.raises(OmnigentError, match="Only a Manager in person or the project's reviewer"):
        tickets.update_ticket(
            factory,
            caller,
            ticket,
            add_labels=[{"key": "approved", "value": "a" * 40}],
        )
    assert observed == [(LEVEL_EDIT, LEVEL_EDIT)]
    assert factory.tickets.get_ticket(project, ticket) == before
    assert factory.tickets.list_events(project, ticket).items == events


@pytest.mark.parametrize(
    ("question", "cross_host", "matches"),
    [
        (None, False, False),
        ("Please merge {url}", False, True),
        ("Please merge https://g\u0131thub.com/{repository}/pull/{number}", False, False),
        ("Please merge {url} and {other_url}?", False, False),
        ("Please merge {url} after #{other_number}", False, False),
        ("Please merge {url} and {other_url}:", False, False),
        ("Please merge {url} before **{other_url}**", False, False),
        ("Please merge {url} and close T-{number}?", False, False),
        ("merge {url}. Then close the ticket and merge the other one too.", False, False),
        ("merge {url}.\nAlso please approve the migration.", False, False),
        ("merge {url}. Which option, A or B", False, False),
        ("Can you merge PR #{number}?", False, True),
        ("@owner@example.com Can you merge #{number} at {sha}?", False, True),
        ("Please merge {repository}#{number}", False, True),
        ("Please merge #{number} in {repository}", False, False),
        ("Which release should include {url}?", False, False),
        ("Please merge #{number} in another-owner/another-repo", False, False),
        ("Please merge {url}0", False, False),
        ("Please do not merge {url}", False, False),
        ("@bob\u00a0do\u00a0not merge {url}", False, False),
        ("{padded_merge_request} and approve the migration.", False, False),
        ("merge {repository}#{number}", True, False),
        ("merge #{number}", True, False),
        ("merge {url}", True, True),
    ],
    ids=[
        "no-question",
        "merge-url",
        "confusable-host",
        "multiple-pull-requests",
        "dependent-pull-request",
        "multiple-pull-requests-colon",
        "dependent-pull-request-markdown",
        "pending-ticket-request",
        "pending-actions-after-merge",
        "pending-approval-after-merge",
        "pending-question-after-merge",
        "merge-number",
        "merge-number-at-commit",
        "merge-qualified-number",
        "merge-number-in-repository",
        "unrelated-question",
        "different-repository",
        "different-number",
        "negated-merge",
        "negated-merge-nbsp",
        "truncated-question",
        "cross-host-qualified-number",
        "cross-host-bare-number",
        "cross-host-full-url",
    ],
)
def test_merge_ask_requires_a_complete_unambiguous_request(
    question: str | None, cross_host: bool, matches: bool
) -> None:
    """Stored truncation and cross-host shorthand must not hide another pending request."""
    number = 1
    repository = "example/project"
    url = f"https://github.com/{repository}/pull/{number}"
    linked_urls = [url]
    if cross_host:
        linked_urls.append(f"https://gitlab.com/{repository}/-/merge_requests/{number}")
    formatted = (
        question.format(
            url=url,
            number=number,
            repository=repository,
            other_url=f"https://github.com/{repository}/pull/{number + 1}",
            other_number=number + 1,
            sha="a" * 40,
            padded_merge_request=f"Please merge {url}".ljust(ASK_QUESTION_MAX_CHARS),
        )
        if question is not None
        else None
    )
    ask = Ask(QUESTION, (), normalize_question(formatted))
    assert is_merge_ask_for(ask, url, linked_urls=linked_urls) is matches


@pytest.mark.parametrize("value", ["", " \t "])
@pytest.mark.parametrize("write", ["create", "update"])
def test_agent_ask_needs_a_question(
    board: tuple[FactoryRuntime, str], db_uri: str, value: str, write: str
) -> None:
    # Empty explicit agent asks fail before changing labels or recording activity.
    from omnigent.errors import ErrorCode

    factory, project = board
    ticket = tickets.create_ticket(factory, _caller(board, EDITOR), title="Confirm wording")["id"]
    role = identities.create_identity(factory, _caller(board, OWNER), name="Writer")["id"]
    agent = _caller(board, OWNER, _working_as(db_uri, project, role))
    before = tickets.get_ticket(factory, agent, ticket)
    events = tickets.list_events(factory, agent, ticket)
    listing = factory.tickets.list_tickets(project).items
    with pytest.raises(OmnigentError) as error:
        if write == "create":
            tickets.create_ticket(
                factory,
                agent,
                title="Confirm wording",
                labels=[{"key": "needs-human", "value": value}],
            )
        else:
            tickets.update_ticket(
                factory, agent, ticket, add_labels=[{"key": "needs-human", "value": value}]
            )
    assert error.value.code == ErrorCode.INVALID_INPUT
    assert str(error.value) == (
        "A needs-human ask needs the exact question: put it in the `needs-human` label value, "
        "or create the ticket first and ask with ticket_update and `comment`."
        if write == "create"
        else "A needs-human ask needs the exact question: put it in `comment`, "
        "with an @mention of the person who decides."
    )
    assert tickets.get_ticket(factory, agent, ticket) == before
    assert tickets.list_events(factory, agent, ticket) == events
    assert factory.tickets.list_tickets(project).items == listing


def test_person_can_add_a_bare_ask(board: tuple[FactoryRuntime, str]) -> None:
    # The web label editor's human-authored bare ask remains compatible.
    factory, _project = board
    owner = _caller(board, OWNER)
    ticket = tickets.create_ticket(factory, owner, title="Confirm wording")["id"]
    raised = tickets.update_ticket(factory, owner, ticket, add_labels=[{"key": "needs-human"}])
    assert raised["ask"]["question"] is None
    assert raised["ask"]["responders"] == []


@pytest.mark.parametrize("write", ["create", "update"])
def test_agent_can_raise_a_bare_sign_off_ask(
    board: tuple[FactoryRuntime, str], db_uri: str, write: str
) -> None:
    # Policy-routed sign-off asks need no question on either write path.
    factory, project = board
    owner = _caller(board, OWNER)
    role = identities.create_identity(factory, owner, name="Writer")["id"]
    agent = _caller(board, OWNER, _working_as(db_uri, project, role))
    labels = [{"key": "risk", "value": "Review the rollout"}]
    if write == "create":
        raised = tickets.create_ticket(
            factory, agent, title="Review rollout", labels=[*labels, {"key": "needs-human"}]
        )
    else:
        ticket = tickets.create_ticket(factory, owner, title="Review rollout", labels=labels)["id"]
        raised = tickets.update_ticket(factory, agent, ticket, add_labels=[{"key": "needs-human"}])
    assert raised["ask"]["question"] is None
    assert raised["ask"]["reason"] == "risk-ok"
    assert raised["ask"]["responders"] == [OWNER, MANAGER]


def test_routed_ask_journey(board: tuple[FactoryRuntime, str], db_uri: str) -> None:
    """A routed question persists its audience and clears only through its recipient's reply,
    and answering it leaves unrelated approvals in place."""
    factory, _project = board
    editor, owner = _caller(board, EDITOR), _caller(board, OWNER)
    ticket = tickets.create_ticket(factory, editor, title="Confirm the wording")["id"]
    approvals = [{"key": "approved", "value": "a" * 40}, {"key": "risk-ok", "value": ""}]
    tickets.update_ticket(factory, owner, ticket, add_labels=approvals)
    role = identities.create_identity(factory, owner, name="Writer")["id"]
    agent = _caller(board, OWNER, _working_as(db_uri, _project, role))
    raised = tickets.update_ticket(
        factory,
        agent,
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
    assert answered["ticket"]["labels"] == approvals
    events = tickets.list_events(factory, editor, ticket)["data"]
    assert events[-2]["payload"]["cleared_by"] == "comment"
    # An unclassified ticket's landing advice must not hold an answered sign-off ask open.
    raised = tickets.update_ticket(
        factory,
        owner,
        ticket,
        add_labels=[{"key": "risk", "value": "Check rollout"}, {"key": "needs-human"}],
        remove_labels=["risk-ok"],
        comment="risk approval please",
    )
    assert raised["ask"]["reason"] == "risk-ok"
    signed = tickets.update_ticket(
        factory, _caller(board, MANAGER), ticket, add_labels=[{"key": "risk-ok"}]
    )
    assert signed["ask"] is None

    rules = software_template().document()
    rules["approvals"][1]["when"] = [{"kinds": ["bug", "feature"], "requester": "non_owner"}]
    factory.settings.update(
        _project,
        actor_user_id=OWNER,
        changes={"work_rules": rules},
        expected_config='"' + work_rules_fingerprint(factory_settings(owner.project.config)) + '"',
    )
    owner, editor = _caller(board, OWNER), _caller(board, EDITOR)
    custom = tickets.create_ticket(factory, editor, title="Review incident policy")["id"]
    raised = tickets.update_ticket(
        factory,
        owner,
        custom,
        add_labels=[{"key": "kind", "value": "bug"}, {"key": "needs-human"}],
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


def test_configured_kind_policy_grid() -> None:
    from omnigent.factory.signoffs import applies, pending_sign_offs
    from omnigent.factory.work_rules import ApprovalCondition, ApprovalRule

    rules = software_template()
    for condition, expected in [
        (ApprovalCondition(), [True, True, True, True]),
        (ApprovalCondition(no_kind=True), [True, False, False, True]),
        (ApprovalCondition(kinds=["bug", "feature"]), [False, True, True, False]),
    ]:
        rule = ApprovalRule(name="Acceptance", when=[condition], ask_at="start")
        assert [
            applies(rules, rule, {"kind": kind}, EDITOR, OWNER, "open")
            for kind in ("", " BUG ", "feature", "other")
        ] == expected

    rule = ApprovalRule.model_validate(
        {
            "name": "Release",
            "when": [
                {
                    "kinds": ["feature"],
                    "requester": "owner",
                    "labels": [
                        {"key": "priority", "value": "high"},
                        {"key": "draft", "exclude": True},
                        {"key": "release"},
                        {"key": "area", "value": "docs", "exclude": True},
                    ],
                },
                {"kinds": ["bug"]},
            ],
        }
    )
    labels = {"kind": "feature", "priority": "high", "release": "", "area": "app"}
    assert applies(rules, rule, labels, OWNER, OWNER, "open")
    assert not applies(rules, rule, labels, EDITOR, OWNER, "open")
    assert not applies(rules, rule, {"kind": "feature", "priority": "high"}, OWNER, OWNER, "open")
    for mismatch in ({"priority": "High"}, {"area": "docs"}, {"draft": ""}, {"kind": "other"}):
        assert not applies(rules, rule, labels | mismatch, OWNER, OWNER, "open")
    assert applies(rules, rule, {"kind": "bug"}, EDITOR, OWNER, "open")

    paired = ApprovalRule(
        name="Stage and kind",
        when=[
            ApprovalCondition(kinds=["feature"], stages=["review"]),
            ApprovalCondition(kinds=["bug"], stages=["in_progress"]),
        ],
    )
    for kind, stage, expected in [
        ("feature", "review", True),
        ("bug", "in_progress", True),
        ("feature", "in_progress", False),
        ("bug", "review", False),
        ("feature", "open", False),
        ("other", "review", False),
    ]:
        assert applies(rules, paired, {"kind": kind}, OWNER, OWNER, stage) is expected

    moving = {
        "requested_by": EDITOR,
        "owner": OWNER,
        "stage_id": "in_progress",
        "settings": software_template().document(),
    }
    moving["settings"] = {"work_rules": moving["settings"]}
    assert pending_sign_offs([], **moving) == []
    assert pending_sign_offs([], previous_stage_id="review", **moving) == ["approved"]
    from omnigent.entities import Project
    from omnigent.factory.asks import answers, route_ask

    named = route_ask(
        [{"key": "needs-human"}],
        **moving,
        previous_stage_id="review",
        members={OWNER: LEVEL_MANAGE, EDITOR: LEVEL_EDIT},
        asker=None,
        question=f"@{EDITOR} please check the release",
    )
    assert named.reason == "approved" and named.responders == (OWNER, EDITOR)
    assert named.view(owner=OWNER)["deciders"] == [OWNER]
    assert named.view(owner=OWNER)["responders"] == [OWNER, EDITOR]
    project = Project(id="a" * 32, name="Review", user_id=OWNER, created_at=0)
    assert not answers(FactoryCaller(EDITOR, project, LEVEL_EDIT), named, creator=False)
    assert answers(FactoryCaller(OWNER, project, LEVEL_MANAGE), named, creator=False)
    assert not answers(
        FactoryCaller(OWNER, project, LEVEL_MANAGE), replace(named, asker=OWNER), creator=False
    )
    choice = route_ask(
        [{"key": "needs-human"}],
        **moving,
        previous_stage_id="review",
        members={OWNER: LEVEL_MANAGE, EDITOR: LEVEL_EDIT},
        asker=None,
        question=f"@{EDITOR} which wording should we use?",
        choice_question=True,
    )
    assert choice.reason == "question" and choice.responders == (EDITOR,)
    assert "deciders" not in choice.view(owner=OWNER)
    assert answers(FactoryCaller(EDITOR, project, LEVEL_EDIT), choice, creator=False)
    human = route_ask(
        [{"key": "needs-human"}],
        **(moving | {"stage_id": "review"}),
        members={OWNER: LEVEL_MANAGE, EDITOR: LEVEL_EDIT},
        asker=OWNER,
        question=f"@{EDITOR} please check the release",
    )
    assert human.reason == "question" and human.responders == (EDITOR,)
    assert answers(FactoryCaller(EDITOR, project, LEVEL_EDIT), human, creator=False)
    assert not answers(FactoryCaller(OWNER, project, LEVEL_MANAGE), human, creator=False)
    from omnigent.factory.ticket_store import EventActor, TicketEvent

    before = [{"key": "needs-human", "value": "Please review"}]
    for settings, ask, sign_off, comment, cleared_by in (
        (moving["settings"], named, "product-ok", None, None),
        (moving["settings"], named, "approved", None, "approved"),
        (moving["settings"], named, "product-ok", "Owner's reply", "comment"),
        (moving["settings"], choice, "approved", None, None),
        ({}, choice, "approved", None, None),
        ({}, choice, "product-ok", None, "product-ok"),
    ):
        project.config["factory"] = settings
        raised = TicketEvent(
            workspace_id=0,
            project_id=project.id,
            ticket_id="b" * 32,
            id="c" * 32,
            position=0,
            kind="ask",
            actor=EventActor(user_id=OWNER, session_id="d" * 32),
            payload=ask.payload(),
            created_at=0,
            notification_state=0,
        )
        after = [*before, {"key": sign_off, "value": "a" * 40 if sign_off == "approved" else ""}]
        settled = tickets._settle(
            FactoryCaller(OWNER, project, LEVEL_MANAGE),
            tickets._Reads(creator=True),
            before=before,
            after=after,
            requested_by=EDITOR,
            stage_id="in_progress",
            latest_ask=raised,
            comment=comment,
            explicit=False,
        )
        assert settled.cleared_by == cleared_by
        assert (tickets.needs_human(settled.labels) is None) == (cleared_by is not None)

    project.config["factory"] = {
        "work_rules": {
            "format": 3,
            "kinds": [],
            "approvals": [
                {"id": key, "name": key, "when": [{"stages": ["review"]}]}
                for key in ("product-ok", "approved")
            ],
        }
    }
    for reason, order in (
        ("product-ok", ("product-ok", "approved")),
        ("product-ok", ("approved", "product-ok")),
        ("approved", ("product-ok", "approved")),
        ("approved", ("approved", "product-ok")),
    ):
        labels = list(before)
        raised = replace(raised, payload={**named.payload(), "reason": reason})
        for sign_off in order:
            person = MANAGER if reason == "product-ok" and sign_off == "product-ok" else OWNER
            settled = tickets._settle(
                FactoryCaller(person, project, LEVEL_MANAGE),
                tickets._Reads(creator=person == OWNER),
                before=labels,
                after=[
                    *labels,
                    {"key": sign_off, "value": "a" * 40 if sign_off == "approved" else ""},
                ],
                requested_by=EDITOR,
                stage_id="review",
                latest_ask=raised,
                comment=None,
                explicit=False,
            )
            labels = settled.labels
            given = {label["key"] for label in labels}
            cleared = "product-ok" in given and (reason != "approved" or "approved" in given)
            assert (tickets.needs_human(labels) is None) == cleared, (reason, order, sign_off)

    assert (
        pending_sign_offs(
            [{"key": "approved", "value": "a" * 40}], previous_stage_id="review", **moving
        )
        == []
    )


def test_approval_rules_replace_implicit_requirements() -> None:
    from omnigent.factory.asks import open_ask, route_ask
    from omnigent.factory.role_guidance import LEAD_SKILL, _kind_policy_applied, for_session
    from omnigent.factory.signoffs import pending_sign_offs
    from omnigent.factory.work_rules import default_work_rules, project_work_rules

    document = default_work_rules().document()
    labels = [{"key": "kind", "value": "feature"}, {"key": "risk"}]
    settings = {"work_rules": document}
    options = {
        "settings": settings,
        "owner": OWNER,
        "requested_by": "github:contributor",
        "stage_id": "open",
    }
    assert pending_sign_offs(labels, **options) == []
    guidance = _kind_policy_applied(LEAD_SKILL, settings)
    assert "every change gets an independent review" not in guidance
    assert "An empty list requires none" in guidance
    assert "match the Technical review (`approved`) approval at that destination" in for_session(
        None, router_id=None, settings=settings
    )
    custom = "a" * 32
    document["approvals"] = [
        {"id": "approved", "name": "Review", "when": [{}]},
        {"id": "product-ok", "name": "Product", "when": [{"risk": False}]},
        {"id": custom, "name": "Legal", "when": [{"requester": "external"}]},
    ]
    assert pending_sign_offs(labels, **options) == ["approved"]
    assert pending_sign_offs(labels[:1], **options) == ["product-ok", "approved"]
    ordinary = route_ask(
        labels[:1], **options, members={OWNER: LEVEL_MANAGE}, asker=None, question="Who can help?"
    )
    assert ordinary.reason == "question"
    asked = [*labels, {"key": "needs-human", "value": "Please approve completion"}]
    assert open_ask(asked, None, rules=project_work_rules(settings), **options) == open_ask(
        asked, None, **options
    )
    settings["work_rules"] = {"format": 99}
    assert pending_sign_offs(labels, **options) == ["owner-ok"]
    assert pending_sign_offs([*labels, {"key": "owner-ok", "value": "a" * 40}], **options) == []
    asked = [*labels, {"key": "needs-human", "value": "Please approve completion"}]
    routed = route_ask(
        asked,
        **options,
        members={OWNER: LEVEL_MANAGE, MANAGER: LEVEL_MANAGE},
        asker=None,
        question=None,
    )
    assert routed.reason == "owner-ok" and routed.responders == (OWNER,)
    opened = open_ask(asked, None, **options)
    assert opened and opened.reason == "owner-ok" and opened.responders == (OWNER,)
    assert open_ask(asked, None, rules=project_work_rules(settings), **options) == opened
    assert pending_sign_offs(labels, agent_ask=False, **options) == []
    for asker, question, responders in (
        (MANAGER, f"@{EDITOR} can you check this?", (EDITOR,)),
        (OWNER, f"@{EDITOR} can you check this?", (EDITOR,)),
        (OWNER, "Who can check this?", ()),
    ):
        human = route_ask(
            asked,
            **options,
            members={OWNER: LEVEL_MANAGE, MANAGER: LEVEL_MANAGE, EDITOR: LEVEL_EDIT},
            asker=asker,
            question=question,
        )
        assert human.reason == "question" and human.responders == responders


def test_delegated_decisions(board: tuple[FactoryRuntime, str], db_uri: str) -> None:
    """Current people, policy and membership govern decisions independently of labels."""
    from omnigent.stores.project_store import APPROVAL_MEMBERSHIP
    from omnigent.stores.project_store.access import DefaultProjectAccessProvider

    factory, project = board
    owner = _caller(board, OWNER)
    ticket = tickets.create_ticket(
        factory, owner, title="Release", labels=[{"key": "risk"}, {"key": "risk-ok"}]
    )["id"]
    work = software_template().document()
    risk = next(rule for rule in work["approvals"] if rule["id"] == "risk-ok")
    risk["approvers"] = {"members": ["unknown@example.com"]}
    work["approvals"] = [
        risk,
        {
            "id": "approved",
            "name": "Review",
            "when": [{}],
            "approvers": {"roles": ["editor"]},
        },
        {"name": "Legal", "when": [{}], "approvers": {"roles": ["manager"]}},
    ]

    def save() -> None:
        settings = factory_settings(_caller(board, OWNER).project.config)
        factory.settings.update(
            project,
            actor_user_id=OWNER,
            changes={"work_rules": work},
            expected_config=f'"{work_rules_fingerprint(settings)}"',
        )

    with pytest.raises(OmnigentError, match="Editor or Manager"):
        save()
    risk["approvers"] = {"members": [EDITOR]}
    save()

    def view(person: str) -> dict:
        return sign_off_actions.get_sign_offs(factory, _caller(board, person), ticket)

    def decide(person: str, key: str, **kwargs: Any) -> dict:
        return sign_off_actions.approve_sign_off(
            factory,
            _caller(board, person),
            ticket,
            id=key,
            snapshot=view(person)["snapshot"],
            **kwargs,
        )

    with pytest.MonkeyPatch.context() as patch:
        patch.setattr(factory, "_access_provider", DefaultProjectAccessProvider())
        with pytest.raises(OmnigentError, match="Approval delegation is unavailable"):
            save()
        with pytest.raises(OmnigentError, match="Approval delegation is unavailable"):
            view(OWNER)

    for person in (OWNER, MANAGER):
        assert view(person)["approvals"][0]["action"] is None
        with pytest.raises(OmnigentError, match="unavailable"):
            decide(person, "risk-ok")
    assert not view(EDITOR)["approvals"][0]["recorded"]
    assert view(MANAGER)["approvals"][1]["action"] is None
    assert view(OWNER)["approvals"][2]["action"] is None
    with pytest.raises(OmnigentError, match="approval action"):
        tickets.update_ticket(
            factory,
            _caller(board, OWNER),
            ticket,
            add_labels=[{"key": "risk-ok", "value": "forged"}],
        )
    assert decide(EDITOR, "risk-ok")["approvals"][0]["approved_by"] == EDITOR
    assert decide(EDITOR, "approved", sha="b" * 40)["stored_commits"][0]["sha"] == "b" * 40
    event = factory.tickets.latest_event(project, ticket, "ticket_approval")
    assert event
    stored = SqlAlchemyProjectStore(db_uri).update(
        project, user_id=OWNER, config={APPROVAL_MEMBERSHIP: "f" * 32}
    )
    assert stored and stored.config[APPROVAL_MEMBERSHIP] == event.payload["membership"]
    key = view(MANAGER)["approvals"][2]["id"]
    assert decide(MANAGER, key)["approvals"][2]["approved_by"] == MANAGER
    assert not decide(OWNER, key, withdraw=True)["approvals"][2]["recorded"]
    tickets.update_ticket(factory, _caller(board, OWNER), ticket, title="Edited")
    work = factory_settings(_caller(board, OWNER).project.config)["work_rules"]
    risk = work["approvals"][0]
    revision = risk["approvers"]["revision"]
    risk["name"] = "Release approval"
    risk["when"][0]["labels"] = []
    save()
    saved = factory_settings(_caller(board, OWNER).project.config)["work_rules"]
    assert saved["approvals"][0]["approvers"]["revision"] == revision
    assert view(OWNER)["approvals"][0]["recorded"]
    snapshot = view(EDITOR)["snapshot"]
    risk["approvers"]["members"] = [MANAGER]
    save()
    risk["approvers"]["members"] = [EDITOR]
    save()
    assert not view(EDITOR)["approvals"][0]["recorded"]
    with pytest.raises(OmnigentError, match="reload"):
        sign_off_actions.approve_sign_off(
            factory, _caller(board, EDITOR), ticket, id="risk-ok", snapshot=snapshot
        )
    assert decide(EDITOR, "risk-ok")["approvals"][0]["recorded"]
    editor = _caller(board, EDITOR)
    factory.access_provider.grant(owner.project, EDITOR, LEVEL_EDIT, actor=OWNER)
    assert view(OWNER)["approvals"][0]["recorded"]
    factory.access_provider.revoke(owner.project, EDITOR, actor=OWNER)
    with pytest.raises(OmnigentError):
        sign_off_actions.approve_sign_off(
            factory, editor, ticket, id="risk-ok", snapshot=view(OWNER)["snapshot"]
        )
    factory.access_provider.grant(owner.project, EDITOR, LEVEL_EDIT, actor=OWNER)
    assert not any(row["recorded"] for row in view(EDITOR)["approvals"])

    # Label filters determine applicability without changing ordinary edit permissions.
    editor = _caller(board, EDITOR)
    risk["when"] = [
        {"labels": [{"key": "priority", "value": "high"}, {"key": "draft", "exclude": True}]}
    ]
    risk["approvers"] = {"members": [MANAGER]}
    save()

    def release_approval() -> dict:
        return next(row for row in view(EDITOR)["approvals"] if row["id"] == "risk-ok")

    high = {"key": "priority", "value": "high"}
    tickets.update_ticket(factory, editor, ticket, add_labels=[high])
    assert release_approval()["action"] is None
    tickets.update_ticket(
        factory, editor, ticket, add_labels=[{"key": "priority", "value": "low"}]
    )
    assert not any(row["id"] == "risk-ok" for row in view(EDITOR)["pending"])
    tickets.update_ticket(factory, editor, ticket, add_labels=[high])
    assert any(row["id"] == "risk-ok" for row in view(EDITOR)["pending"])
    assert decide(MANAGER, "risk-ok")["approvals"][0]["recorded"]
    tickets.update_ticket(factory, editor, ticket, add_labels=[{"key": "draft"}])
    assert not release_approval()["applies"]
    tickets.update_ticket(factory, editor, ticket, remove_labels=["draft"])
    restored = release_approval()
    assert restored["applies"] and restored["approved_by"] == MANAGER
    tickets.update_ticket(factory, editor, ticket, remove_labels=["priority"])
    assert not release_approval()["applies"]
