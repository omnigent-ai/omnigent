"""Reviewer handovers and routed asks survive real identity, ticket and event-store writes."""

from __future__ import annotations

import uuid
from collections.abc import Iterator

import pytest

from omnigent.errors import OmnigentError
from omnigent.factory import identities, tickets
from omnigent.factory.access import FactoryCaller
from omnigent.factory.identity_store import SqlAlchemyProjectIdentityStore
from omnigent.factory.runtime import FactoryRuntime
from omnigent.factory.share_provider import SqlProjectShareProvider
from omnigent.server.auth import LEVEL_EDIT, LEVEL_MANAGE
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


def _working_as(db_uri: str, project: str, identity: str) -> str:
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
    assert SqlAlchemyProjectIdentityStore(db_uri).set_active_session(project, identity, session.id)
    return session.id


def test_reviewer_handover_journey(board: tuple[FactoryRuntime, str], db_uri: str) -> None:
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
            _caller(board, OWNER, session),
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
        range(len(choices)), (OWNER, EDITOR, "github:outside", None), (False, True), (False, True)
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
                {"key": key, "value": sha} for key in ("product-ok", "risk-ok", "owner-ok")
            )
        options = {"requested_by": requester, "owner": OWNER, "settings": settings}
        pending = pending_sign_offs(labels, **options)
        owed = set() if supplied else required
        assert set(pending) & {"product-ok", "risk-ok", "owner-ok"} == owed
        blocked = profile is None or not profile["allowed"]
        assert set(pending) == owed
        decision = land_gate(labels, stage=default_stages().initial, sha=sha, **options)
        assert decision.may_land == (not blocked and not owed)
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

    for bad in (None, {}, {"format": 99, "kinds": []}):
        assert pending_sign_offs(
            [{"key": "kind", "value": "feature"}],
            requested_by=EDITOR,
            owner=OWNER,
            settings={"work_rules": bad},
        ) == ["product-ok"]
        for requester in (OWNER, EDITOR):
            labels = [
                {"key": "kind", "value": "fix"},
                *(
                    {"key": key, "value": sha}
                    for key in ("approved", "risk-ok", "product-ok", "owner-ok")
                ),
            ]
            options = {"requested_by": requester, "owner": OWNER, "settings": {"work_rules": bad}}
            assert pending_sign_offs(labels, **options) == []
            assert not land_gate(labels, stage=default_stages().initial, **options).may_land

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
