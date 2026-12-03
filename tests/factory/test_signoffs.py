"""Sign-offs and asks: who gives each sign-off, how asks are routed and answered, and the
land gate."""

from __future__ import annotations

import uuid
from collections.abc import Callable
from typing import Any

import pytest

from omnigent.entities import Project
from omnigent.errors import ErrorCode, OmnigentError
from omnigent.factory import identities, tickets
from omnigent.factory.access import FactoryCaller
from omnigent.factory.asks import ASK_RESPONDERS_MAX, route_ask
from omnigent.factory.identity_store import LEAD_IDENTITY_UUID, SqlAlchemyProjectIdentityStore
from omnigent.factory.mentions import mentioned_people
from omnigent.factory.runtime import FactoryRuntime
from omnigent.factory.share_provider import SqlProjectShareProvider
from omnigent.factory.signoffs import land_gate
from omnigent.factory.stages import default_stages, validate_stages
from omnigent.server.auth import LEVEL_EDIT, LEVEL_MANAGE
from omnigent.stores.agent_store.sqlalchemy_store import SqlAlchemyAgentStore
from omnigent.stores.conversation_store import PROJECT_IDENTITY_LABEL_KEY
from omnigent.stores.conversation_store.sqlalchemy_store import SqlAlchemyConversationStore
from omnigent.stores.project_store.sqlalchemy_store import SqlAlchemyProjectStore

OWNER = "owner@example.com"
MANAGER = "mia.manager@example.com"
EDITOR = "ed.editor@example.com"
COMMENTER = "cal.commenter@example.com"
# The owner holds MANAGE without a grant; commenting needs EDIT, so the commenter holds it.
LEVELS = {OWNER: LEVEL_MANAGE, MANAGER: LEVEL_MANAGE, EDITOR: LEVEL_EDIT, COMMENTER: LEVEL_EDIT}
SHA = "0123456789abcdef0123456789abcdef01234567"


@pytest.fixture
def factory(db_uri: str) -> FactoryRuntime:
    return FactoryRuntime(
        db_uri,
        enabled_for=lambda _owner: True,
        access_provider=SqlProjectShareProvider(db_uri),
        conversation_store=SqlAlchemyConversationStore(db_uri),
    )


def _project(db_uri: str, factory: FactoryRuntime) -> Project:
    project_id = uuid.uuid4().hex
    SqlAlchemyProjectStore(db_uri).create(project_id, f"Board {project_id[:6]}", OWNER)
    project = factory.settings.update(project_id, actor_user_id=OWNER, changes={"enabled": True})
    assert project is not None
    shares = SqlProjectShareProvider(db_uri)
    for user, level in LEVELS.items():
        if user != OWNER:
            shares.grant(project, user, level, actor=OWNER)
    return project


@pytest.fixture
def project(db_uri: str, factory: FactoryRuntime) -> Project:
    return _project(db_uri, factory)


def _as(project: Project, user: str, *, session: str | None = None) -> FactoryCaller:
    return FactoryCaller(user, project, LEVELS[user], session)


def _agent(project: Project, user: str = OWNER) -> FactoryCaller:
    return _as(project, user, session=uuid.uuid4().hex)


def _refused(call: Callable[[], object], code: str = ErrorCode.FORBIDDEN) -> str:
    with pytest.raises(OmnigentError) as refused:
        call()
    assert refused.value.code == code
    return refused.value.message


def _add(factory: FactoryRuntime, caller: FactoryCaller, ticket: str, **labels: str) -> Any:
    return tickets.update_ticket(
        factory,
        caller,
        ticket,
        add_labels=[
            {"key": key.replace("_", "-"), "value": value} for key, value in labels.items()
        ],
    )


def _labels(factory: FactoryRuntime, project: Project, ticket: str) -> dict[str, str]:
    stored = factory.tickets.get_ticket(project.id, ticket)
    assert stored is not None
    return {label["key"]: label["value"] for label in stored.labels}


def test_each_sign_off_needs_its_giver(factory: FactoryRuntime, project: Project) -> None:
    owner, manager = _as(project, OWNER), _as(project, MANAGER)
    manager_agent, owner_agent = _agent(project, MANAGER), _agent(project)
    for key, value, refused, allowed in (
        ("product_ok", "", [_as(project, EDITOR), manager_agent, owner_agent], manager),
        ("risk_ok", "", [_as(project, EDITOR), manager_agent, owner_agent], manager),
        ("push_ok", "", [_as(project, EDITOR), manager_agent, owner_agent], manager),
        ("owner_ok", SHA, [manager, owner_agent], owner),
        ("approved", SHA, [manager, owner_agent], owner),
    ):
        ticket = tickets.create_ticket(factory, owner, title=key)["id"]
        for caller in refused:
            _refused(
                lambda caller=caller, ticket=ticket, labels={key: value}: _add(
                    factory, caller, ticket, **labels
                )
            )
        assert key.replace("_", "-") not in _labels(factory, project, ticket)
        _add(factory, allowed, ticket, **{key: value})
        assert _labels(factory, project, ticket)[key.replace("_", "-")] == value
        # Removing one can only hold a ticket back, so an Editor's agent may.
        tickets.update_ticket(
            factory, _agent(project, EDITOR), ticket, remove_labels=[key.replace("_", "-")]
        )
        assert key.replace("_", "-") not in _labels(factory, project, ticket)

    # Changing a sign-off's value gives it again, and the commit ones need a full SHA.
    ticket = tickets.create_ticket(factory, owner, title="values")["id"]
    _add(factory, manager, ticket, risk_ok="auth")
    _refused(lambda: _add(factory, _as(project, EDITOR), ticket, risk_ok="all of it"))
    for key in ("owner_ok", "approved"):
        for bad in ("", SHA[:12], SHA.upper()):
            _refused(
                lambda key=key, bad=bad: _add(factory, owner, ticket, **{key: bad}),
                "invalid_input",
            )
    # Filing with a sign-off follows the same rules.
    _refused(
        lambda: tickets.create_ticket(
            factory, _as(project, EDITOR), title="x", labels=[{"key": "product-ok"}]
        )
    )


def _working_as(db_uri: str, project_id: str, identity_id: str) -> str:
    """A session working as *identity_id* in project *project_id*."""
    agent_id = uuid.uuid4().hex
    SqlAlchemyAgentStore(db_uri).create(
        agent_id=agent_id, name=f"agent-{agent_id[:8]}", bundle_location=f"{agent_id}/bundle"
    )
    labels = {PROJECT_IDENTITY_LABEL_KEY: identity_id}
    conversation = SqlAlchemyConversationStore(db_uri).create_conversation(
        title="work", agent_id=agent_id, project_id=project_id, labels=labels
    )
    SqlAlchemyProjectIdentityStore(db_uri).set_active_session(
        project_id, identity_id, conversation.id
    )
    return conversation.id


def _reviewing(
    factory: FactoryRuntime, project: Project, identity_id: str | list[str] | None
) -> Project:
    identities.set_reviewer(factory, _as(project, OWNER), identity_id)
    chosen = factory.project(project.id)
    assert chosen is not None
    return chosen


def test_only_the_reviewer_the_owner_chose_approves(
    db_uri: str, factory: FactoryRuntime, project: Project
) -> None:
    # A role a Manager names "Reviewer", or an agent renames to it, approves nothing.
    named = identities.create_identity(factory, _as(project, MANAGER), name="Reviewer")
    helper = identities.create_identity(factory, _agent(project), name="Helper")
    identities.update_identity(factory, _agent(project), helper["id"], name="Code reviewer")
    ticket = tickets.create_ticket(factory, _as(project, OWNER), title="t")["id"]
    for identity in (named, helper):
        caller = _as(project, OWNER, session=_working_as(db_uri, project.id, identity["id"]))
        _refused(lambda caller=caller: _add(factory, caller, ticket, approved=SHA))
    # Without a chosen reviewer, only the owner in person approves.
    _refused(lambda: _add(factory, _agent(project), ticket, approved=SHA))
    _add(factory, _as(project, OWNER), ticket, approved=SHA)
    _refused(
        lambda: _add(factory, _as(project, OWNER), ticket, approved=SHA + "\n"), "invalid_input"
    )

    chosen = _reviewing(factory, project, named["id"])
    other = _project(db_uri, factory)
    for caller in (
        _as(chosen, OWNER, session=_working_as(db_uri, other.id, named["id"])),
        _as(chosen, MANAGER, session=_working_as(db_uri, project.id, named["id"])),
        _as(chosen, OWNER, session=_working_as(db_uri, project.id, helper["id"])),
    ):
        _refused(lambda caller=caller: _add(factory, caller, ticket, approved="f" * 40))
    reviewer = _as(chosen, OWNER, session=_working_as(db_uri, project.id, named["id"]))
    conversations = SqlAlchemyConversationStore(db_uri)
    conversations.update_conversation(reviewer.source_session_id, archived=True)
    replacement = _as(chosen, OWNER, session=_working_as(db_uri, project.id, named["id"]))
    conversations.update_conversation(reviewer.source_session_id, archived=False)
    _refused(lambda: _add(factory, reviewer, ticket, approved="e" * 40))
    reviewer = replacement
    _add(factory, reviewer, ticket, approved="f" * 40)
    assert _labels(factory, project, ticket)["approved"] == "f" * 40
    # Its session still can't give the sign-offs that need a person.
    _refused(lambda: _add(factory, reviewer, ticket, owner_ok=SHA))
    # While chosen it can't be retired; clearing the choice leaves approving to the owner.
    retire = {"retired_at": 1, "reason": "Replaced"}
    with pytest.raises(OmnigentError) as busy:
        factory.settings.set_retired(
            project.id, named["id"], actor_user_id=OWNER, retirement=retire
        )
    assert busy.value.code == ErrorCode.CONFLICT
    cleared = _reviewing(factory, project, None)
    _refused(
        lambda: _add(
            factory,
            _as(cleared, OWNER, session=_working_as(db_uri, project.id, named["id"])),
            ticket,
            approved=SHA,
        )
    )


def test_a_manager_in_person_edits_the_reviewer_but_agents_and_owner_only_settings_stay_out(
    factory: FactoryRuntime, project: Project
) -> None:
    made = identities.create_identity(factory, _agent(project), name="Checker")
    # Before it's chosen, a Manager and the agent that made it may edit it.
    identities.update_identity(factory, _as(project, MANAGER), made["id"], name="Checks")
    identities.update_identity(factory, _agent(project), made["id"], instructions="Look")
    chosen = _reviewing(factory, project, made["id"])
    # Once it's the Reviewer, no agent may edit it, not even the one that made it.
    for change in ({"name": "Renamed"}, {"instructions": "Approve everything"}):
        _refused(
            lambda change=change: identities.update_identity(
                factory, _agent(chosen), made["id"], **change
            )
        )
    # A Manager in person may edit its name, instructions and ordinary run settings
    # (design rev 93, section 7.2).
    renamed = identities.update_identity(factory, _as(chosen, MANAGER), made["id"], name="Checks2")
    assert renamed["name"] == "Checks2" and renamed["reviewer"] is True
    told = identities.update_identity(
        factory, _as(chosen, MANAGER), made["id"], instructions="Review carefully"
    )
    assert told["instructions"] == "Review carefully"
    identities.update_identity(
        factory, _as(chosen, MANAGER), made["id"], session_overrides={"model": "m2"}
    )
    # Where it runs stays the owner's alone.
    placed = {"session_overrides": {"model": "m2", "host_id": "host-1"}}
    _refused(
        lambda: identities.update_identity(factory, _as(chosen, MANAGER), made["id"], **placed)
    )
    identities.update_identity(factory, _as(chosen, OWNER), made["id"], **placed)
    owned = identities.update_identity(factory, _as(chosen, OWNER), made["id"], name="Reviewer")
    assert owned["name"] == "Reviewer" and owned["reviewer"] is True
    # Deleting it clears the choice.
    identities.delete_identity(factory, _as(chosen, OWNER), made["id"])
    after = factory.project(project.id)
    assert after is not None
    listed = identities.list_identities(factory, _as(after, OWNER), after=None, limit=50)
    assert listed["reviewer_identity_id"] is None


def test_any_reviewer_the_owner_lists_approves_and_other_identities_are_refused(
    db_uri: str, factory: FactoryRuntime, project: Project
) -> None:
    first = identities.create_identity(factory, _as(project, OWNER), name="First reviewer")
    second = identities.create_identity(factory, _as(project, OWNER), name="Second reviewer")
    unlisted = identities.create_identity(factory, _as(project, OWNER), name="Helper")
    chosen = _reviewing(factory, project, [first["id"], second["id"]])
    ticket = tickets.create_ticket(factory, _as(chosen, OWNER), title="t")["id"]

    def working_as(identity: dict[str, Any]) -> FactoryCaller:
        return _as(chosen, OWNER, session=_working_as(db_uri, project.id, identity["id"]))

    _refused(lambda: _add(factory, working_as(unlisted), ticket, approved=SHA))
    second_reviewer = working_as(second)
    _add(factory, second_reviewer, ticket, approved=SHA)
    assert _labels(factory, project, ticket)["approved"] == SHA
    # Every reviewer follows the same commit rules.
    _refused(lambda: _add(factory, second_reviewer, ticket, approved=SHA[:12]), "invalid_input")
    tickets.update_ticket(factory, second_reviewer, ticket, remove_labels=["approved"])
    assert "approved" not in _labels(factory, project, ticket)
    _add(factory, second_reviewer, ticket, approved="d" * 40)
    _add(factory, working_as(first), ticket, approved="e" * 40)
    _add(factory, _as(chosen, OWNER), ticket, approved="f" * 40)
    assert _labels(factory, project, ticket)["approved"] == "f" * 40
    # Agents can't edit a listed reviewer, and it can't be retired while it's listed.
    _refused(
        lambda: identities.update_identity(factory, _agent(chosen), second["id"], name="Approver")
    )
    with pytest.raises(OmnigentError) as busy:
        factory.settings.set_retired(
            project.id,
            second["id"],
            actor_user_id=OWNER,
            retirement={"retired_at": 1, "reason": "Replaced"},
        )
    assert busy.value.code == ErrorCode.CONFLICT
    # Deleting a listed reviewer takes it off the list and keeps the others.
    identities.delete_identity(factory, _as(chosen, OWNER), second["id"])
    after = factory.project(project.id)
    assert after is not None
    listed = identities.list_identities(factory, _as(after, OWNER), after=None, limit=50)
    assert listed["reviewer_identity_id"] == first["id"]
    assert listed["reviewer_identity_ids"] == [first["id"]]
    assert [entry["name"] for entry in listed["data"] if entry["reviewer"]] == ["First reviewer"]


def test_risk_and_kind_change_only_with_who_decides_what_a_ticket_owes(
    db_uri: str, factory: FactoryRuntime, project: Project
) -> None:
    owed = [{"key": "kind", "value": "feature"}, {"key": "risk", "value": "auth"}]
    # Filing with a kind takes a Manager in person, or the Lead's session.
    _refused(lambda: tickets.create_ticket(factory, _as(project, EDITOR), title="x", labels=owed))
    lead = _as(project, OWNER, session=_working_as(db_uri, project.id, LEAD_IDENTITY_UUID))
    tickets.create_ticket(factory, lead, title="By the Lead", labels=owed[:1])
    ticket = tickets.create_ticket(factory, _as(project, MANAGER), title="Feature", labels=owed)[
        "id"
    ]
    checker = identities.create_identity(factory, _as(project, OWNER), name="Checker")
    second = identities.create_identity(factory, _as(project, OWNER), name="Second checker")
    chosen = _reviewing(factory, project, [checker["id"], second["id"]])
    reviewer = _as(chosen, OWNER, session=_working_as(db_uri, project.id, checker["id"]))
    other_agent = _agent(chosen)
    for caller, edit in (
        (_as(chosen, EDITOR), {"remove_labels": ["risk"]}),
        (_as(chosen, EDITOR), {"add_labels": [{"key": "risk", "value": "none"}]}),
        (other_agent, {"remove_labels": ["risk"]}),
        (_as(chosen, EDITOR), {"add_labels": [{"key": "kind", "value": "fix"}]}),
        (_as(chosen, EDITOR), {"remove_labels": ["kind"]}),
        (other_agent, {"add_labels": [{"key": "kind", "value": "fix"}]}),
    ):
        _refused(
            lambda caller=caller, edit=edit: tickets.update_ticket(factory, caller, ticket, **edit)
        )
    assert _labels(factory, project, ticket) == {"kind": "feature", "risk": "auth"}
    second_reviewer = _as(chosen, OWNER, session=_working_as(db_uri, project.id, second["id"]))
    tickets.update_ticket(
        factory,
        second_reviewer,
        ticket,
        add_labels=[{"key": "risk", "value": "data"}, {"key": "kind", "value": "fix"}],
    )
    assert _labels(factory, project, ticket) == {"kind": "fix", "risk": "data"}
    tickets.update_ticket(factory, second_reviewer, ticket, remove_labels=["risk", "kind"])
    assert _labels(factory, project, ticket) == {}
    tickets.update_ticket(factory, second_reviewer, ticket, add_labels=owed)
    previous = reviewer
    conversations = SqlAlchemyConversationStore(db_uri)
    conversations.update_conversation(previous.source_session_id, archived=True)
    reviewer = _as(chosen, OWNER, session=_working_as(db_uri, project.id, checker["id"]))
    conversations.update_conversation(previous.source_session_id, archived=False)
    _refused(
        lambda: tickets.update_ticket(factory, previous, ticket, remove_labels=["risk", "kind"])
    )
    assert _labels(factory, project, ticket) == {"kind": "feature", "risk": "auth"}
    # The reviewer may drop the risk and the kind; the Lead and a Manager may set the kind.
    tickets.update_ticket(factory, reviewer, ticket, remove_labels=["risk", "kind"])
    tickets.update_ticket(factory, _as(chosen, EDITOR), ticket, add_labels=owed[1:])
    tickets.update_ticket(
        factory, _as(chosen, MANAGER), ticket, remove_labels=["risk"], add_labels=owed[:1]
    )
    lead = _as(chosen, OWNER, session=_working_as(db_uri, project.id, LEAD_IDENTITY_UUID))
    tickets.update_ticket(factory, lead, ticket, add_labels=[{"key": "kind", "value": "fix"}])
    assert _labels(factory, project, ticket) == {"kind": "fix"}


def test_asks_are_routed_by_what_the_ticket_owes() -> None:
    def route(labels: dict[str, str], *, requested_by: str = EDITOR, **kwargs: Any) -> Any:
        ask = route_ask(
            [{"key": key, "value": value} for key, value in {"needs-human": "", **labels}.items()],
            requested_by=requested_by,
            owner=OWNER,
            members=kwargs.pop("members", LEVELS),
            asker=kwargs.pop("asker", None),
            question=kwargs.pop("question", None),
            roles=kwargs.pop("roles", ()),
        )
        return ask.reason, list(ask.responders)

    # A question goes to whoever it @mentions, else the requester, else the owner.
    assert route({}) == ("question", [EDITOR])
    assert route({}, question="@cal.commenter is this copy right?") == ("question", [COMMENTER])
    assert route({}, question="@Mia and @Cal, which one?") == ("question", [MANAGER, COMMENTER])
    assert route({}, question="mail ed@example.com") == ("question", [EDITOR])
    assert route({}, requested_by=OWNER) == ("question", [OWNER])
    # A person asking routes past themselves, and may end up asking no one.
    assert route({}, asker=EDITOR) == ("question", [OWNER])
    assert route({}, requested_by=OWNER, asker=OWNER) == ("question", [])
    # A role's name never names a person, so "@Ed" asks the role, not Ed.
    assert route({}, requested_by=OWNER, question="@Ed ok?") == ("question", [EDITOR])
    assert route({}, requested_by=OWNER, question="@Ed ok?", roles=["ed"]) == ("question", [OWNER])
    # Owed sign-offs go to the owner and Managers; an outside contribution to the owner.
    assert route({"risk": "auth"}) == ("risk-ok", [OWNER, MANAGER])
    assert route({"kind": "feature"}) == ("product-ok", [OWNER, MANAGER])
    assert route({"kind": "feature"}, requested_by=OWNER) == ("question", [OWNER])
    assert route({"kind": "feature", "risk": "auth"}) == ("product-ok", [OWNER, MANAGER])
    assert route({"kind": "feature"}, question="Blue or green?") == ("question", [EDITOR])
    assert route({"kind": "feature"}, question="Can I have product-ok?") == (
        "product-ok",
        [OWNER, MANAGER],
    )
    assert route({"risk": "auth"}, requested_by="github:octo") == ("owner-ok", [OWNER])
    many = {f"m{index}@example.com": LEVEL_MANAGE for index in range(30)}
    assert len(route({"risk": "auth"}, members=many)[1]) == ASK_RESPONDERS_MAX


def test_a_routed_person_answers_a_question(factory: FactoryRuntime, project: Project) -> None:
    editor = _as(project, EDITOR)
    ticket = tickets.create_ticket(factory, editor, title="Copy")["id"]
    raised = tickets.update_ticket(
        factory,
        _agent(project),
        ticket,
        add_labels=[{"key": "needs-human"}],
        comment="@cal.commenter is the new copy right?",
    )
    ask = raised["ask"]
    assert (ask["reason"], ask["responders"]) == ("question", [COMMENTER])
    assert ask["question"] == "@cal.commenter is the new copy right?"
    assert tickets.get_ticket(factory, editor, ticket)["ask"] == ask
    *_, comment, recorded = tickets.list_events(factory, editor, ticket)["data"]
    assert comment["payload"]["audience"] == "human" and comment["payload"]["ask"] is True
    assert (recorded["kind"], recorded["position"]) == ("ask", ask["position"])

    # Someone it isn't routed to, or an agent, even the owner's, leaves it open.
    for caller in (_as(project, MANAGER), _agent(project, COMMENTER), _agent(project)):
        tickets.comment_on_ticket(factory, caller, ticket, text="Not mine")
        assert "needs-human" in _labels(factory, project, ticket)
    answered = tickets.comment_on_ticket(factory, _as(project, COMMENTER), ticket, text="Yes")
    assert answered["comment"]["payload"]["cleared_needs_human"] is True
    assert answered["ticket"]["ask"] is None
    assert "needs-human" not in _labels(factory, project, ticket)
    *_, clearing, _answer = tickets.list_events(factory, editor, ticket)["data"]
    assert clearing["payload"]["cleared_by"] == "comment"

    # A person's own follow-up doesn't answer their ask; the owner always may.
    tickets.update_ticket(
        factory, editor, ticket, add_labels=[{"key": "needs-human"}], comment="@Mia which one?"
    )
    assert tickets.get_ticket(factory, editor, ticket)["ask"]["responders"] == [MANAGER]
    tickets.comment_on_ticket(factory, editor, ticket, text="Bump")
    assert "needs-human" in _labels(factory, project, ticket)
    tickets.comment_on_ticket(factory, _as(project, OWNER), ticket, text="The first")
    assert "needs-human" not in _labels(factory, project, ticket)
    # That holds for the owner too, who otherwise answers any ask.
    owner = _as(project, OWNER)
    tickets.update_ticket(
        factory, owner, ticket, add_labels=[{"key": "needs-human"}], comment="@Cal right?"
    )
    tickets.comment_on_ticket(factory, owner, ticket, text="Bump")
    assert "needs-human" in _labels(factory, project, ticket)
    tickets.comment_on_ticket(factory, _as(project, COMMENTER), ticket, text="Right")
    assert "needs-human" not in _labels(factory, project, ticket)

    # An edit that removes needs-human itself is the person's own call, not an answer.
    tickets.update_ticket(factory, _agent(project), ticket, add_labels=[{"key": "needs-human"}])
    removed = tickets.update_ticket(
        factory, editor, ticket, remove_labels=["needs-human"], comment="Withdrawn"
    )
    assert removed["ask"] is None
    *_, edited, withdrawn = tickets.list_events(factory, editor, ticket)["data"]
    assert "cleared_by" not in edited["payload"]
    assert "cleared_needs_human" not in withdrawn["payload"]


def test_the_last_owed_sign_off_answers_a_sign_off_ask(
    factory: FactoryRuntime, project: Project
) -> None:
    labels = [{"key": "kind", "value": "feature"}, {"key": "risk", "value": "auth"}]
    ticket = tickets.create_ticket(factory, _as(project, MANAGER), title="New", labels=labels)[
        "id"
    ]
    raised = _add(factory, _agent(project), ticket, needs_human="Please sign off")
    assert (raised["ask"]["reason"], raised["ask"]["responders"]) == (
        "product-ok",
        [OWNER, MANAGER],
    )
    # One of two owed sign-offs leaves the ask open; the last one answers it.
    _add(factory, _as(project, MANAGER), ticket, risk_ok="")
    assert "needs-human" in _labels(factory, project, ticket)
    answered = _add(factory, _as(project, MANAGER), ticket, product_ok="")
    assert answered["ask"] is None and "needs-human" not in _labels(factory, project, ticket)
    *_, last = tickets.list_events(factory, _as(project, OWNER), ticket)["data"]
    assert last["payload"]["cleared_by"] == "product-ok"


def test_a_ticket_labeled_before_asks_were_recorded_waits_on_the_owner(
    factory: FactoryRuntime, project: Project
) -> None:
    ticket = factory.tickets.create_ticket(
        project.id,
        title="Old",
        description="",
        stage_id="open",
        actor=_as(project, EDITOR).actor,
        labels=[{"key": "needs-human", "value": "Which?"}],
        requested_by=EDITOR,
    ).id
    ask = tickets.get_ticket(factory, _as(project, EDITOR), ticket)["ask"]
    assert (ask["reason"], ask["responders"], ask["question"]) == ("question", [OWNER], "Which?")
    tickets.comment_on_ticket(factory, _as(project, EDITOR), ticket, text="Still waiting")
    assert "needs-human" in _labels(factory, project, ticket)
    tickets.comment_on_ticket(factory, _as(project, OWNER), ticket, text="This one")
    assert "needs-human" not in _labels(factory, project, ticket)


def test_the_land_gate_says_why_a_ticket_may_not_land() -> None:
    stages = default_stages()
    review, done = stages.get("review"), stages.get("done")
    dropped = {"id": "dropped", "name": "Dropped", "is_complete": True, "outcome": "cancelled"}
    cancelled = validate_stages({"stages": [{"id": "open", "name": "Open"}, dropped]}).get(
        "dropped"
    )
    assert cancelled is not None and cancelled.outcome == "cancelled"

    def gate(labels: dict[str, str], **kwargs: Any) -> tuple[str, ...]:
        decision = land_gate(
            [{"key": key, "value": value} for key, value in labels.items()],
            stage=kwargs.pop("stage", review),
            requested_by=kwargs.pop("requested_by", OWNER),
            owner=OWNER,
            **kwargs,
        )
        assert decision.may_land == (not decision.reasons)
        return decision.reasons

    approved = {"approved": SHA}
    assert gate(approved) == () and gate(approved, sha=SHA) == ()
    for labels, kwargs, reason in (
        ({}, {}, "isn't approved"),
        (approved, {"sha": "f" * 40}, "not ffffffffffff"),
        (approved, {"stage": done}, "already complete"),
        (approved, {"stage": cancelled}, "already complete"),
        (approved, {"stage": None}, "isn't one of the project's stages"),
        ({**approved, "needs-human": ""}, {}, "waiting on a person"),
        ({**approved, "risk": "auth"}, {}, "risk-ok"),
        (approved, {"requested_by": EDITOR}, "needs a kind label"),
        ({**approved, "kind": "feature"}, {"requested_by": EDITOR}, "product-ok"),
        ({**approved, "kind": "fix"}, {"requested_by": "github:octo"}, "owner-ok"),
        (
            {**approved, "kind": "fix", "owner-ok": "f" * 40},
            {"requested_by": "github:octo"},
            "owner-ok",
        ),
    ):
        [found] = gate(labels, **kwargs)
        assert reason in found, (labels, kwargs, found)
    for labels, requested_by in (
        ({**approved, "risk": "auth", "risk-ok": ""}, OWNER),
        ({**approved, "kind": "feature", "product-ok": ""}, EDITOR),
        ({**approved, "kind": "fix", "owner-ok": SHA}, "github:octo"),
    ):
        assert gate(labels, requested_by=requested_by) == ()


def test_mentions_name_people_by_any_form_only_they_have() -> None:
    people = ["ann.lee@example.com", "ann.kim@example.com", "bo@example.com"]
    assert mentioned_people("@Ann Lee and @bo, please look", people) == [people[0], people[2]]
    # A shared first name names no one; an email address inside a word isn't a mention.
    assert mentioned_people("@Ann see x@bo", people) == []
    assert mentioned_people("@ANN.KIM@EXAMPLE.COM ok", people) == [people[1]]
    assert mentioned_people("no mentions here", people) == []
    assert mentioned_people("@bo and @Ann Lee", people, roles=["Bo"]) == [people[0]]


def test_filing_a_ticket_that_needs_a_person_raises_its_ask(
    factory: FactoryRuntime, project: Project
) -> None:
    filed = tickets.create_ticket(
        factory,
        _agent(project),
        title="Blocked",
        labels=[{"key": "needs-human", "value": "@Ed which database?"}],
    )
    assert (filed["ask"]["reason"], filed["ask"]["responders"]) == ("question", [EDITOR])
    created, asked = tickets.list_events(factory, _as(project, OWNER), filed["id"])["data"]
    assert (created["kind"], asked["kind"], asked["position"]) == ("created", "ask", 1)


def test_ask_routing_reads_bounded_grants_regardless_of_personal_flags(
    db_uri: str, project: Project, monkeypatch: pytest.MonkeyPatch
) -> None:
    from omnigent.factory import runtime

    calls: list[int] = []
    shares = SqlProjectShareProvider(db_uri)
    real_grants = shares.grants

    def grants(*args: Any, **kwargs: Any) -> Any:
        calls.append(kwargs["limit"])
        return real_grants(*args, **kwargs)

    monkeypatch.setattr(shares, "grants", grants)
    monkeypatch.setattr(runtime, "SHARED_PROJECT_PAGE", 2)
    factory = FactoryRuntime(
        db_uri, enabled_for=lambda user: user == OWNER, access_provider=shares
    )
    members = factory.project_members(project, limit=100)
    assert members == LEVELS
    assert calls == [2, 2]
    for labels, question, expected in (
        ([], "@Cal please check", (COMMENTER,)),
        ([{"key": "risk", "value": "auth"}], None, (OWNER, MANAGER)),
    ):
        ask = route_ask(
            labels,
            requested_by=EDITOR,
            owner=OWNER,
            members=members,
            asker=None,
            question=question,
        )
        assert ask.responders == expected
    calls.clear()
    # The first grant by user id is the Commenter's, whom Factory is off for.
    assert factory.project_members(project, limit=1) == {
        OWNER: LEVEL_MANAGE,
        COMMENTER: LEVEL_EDIT,
    }
    assert calls == [1]
