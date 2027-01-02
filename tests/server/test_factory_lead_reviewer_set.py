"""The Lead's reviewer_set tool: who may choose the project's reviewers, and when."""

from typing import Any

import pytest

from omnigent import debug_logging as dl
from omnigent.factory import tools as factory_tools
from omnigent.factory.identity_store import (
    LEAD_IDENTITY_UUID,
    REVIEWER_CHOICE_OPEN_SETTING,
    REVIEWER_SETTING,
    ROUTER_SETTING,
    api_identity_id,
)
from omnigent.factory.project_settings import SqlAlchemyFactorySettingsStore, factory_settings
from omnigent.runner.identity import ORCHESTRATION_SOURCE_HEADER, RUNNER_TUNNEL_TOKEN_HEADER
from omnigent.server.auth import LEVEL_EDIT
from omnigent.stores.conversation_store import (
    PROJECT_IDENTITY_LABEL_KEY,
    SIDE_CHAT_SOURCE_LABEL_KEY,
)
from tests.server.routes.test_factory_identity_sessions import (
    ALICE,
    HEADERS,
    _agent_in,
    _project_with_identity,
    client_for,  # noqa: F401
)
from tests.server.routes.test_factory_routes import _project
from tests.server.test_factory_tools import (
    _as,
    _call,
    _damage_cap,
    _rpc,
    _session_of,
    _with_tools,
)
from tests.server.test_project_access_provider import BOB

pytestmark = pytest.mark.asyncio


async def _team(make_client: Any, db_uri: str) -> tuple[Any, str, str, dict[str, str]]:
    """A Factory project with a person-made role, and the Lead's live session's headers."""
    client = make_client("factory")
    _with_tools(client, db_uri)
    project, role = await _project_with_identity(client, db_uri, factory_on=True)
    factory = client._transport.app.state.factory
    lead = _agent_in(db_uri, project)
    source, _ = _session_of(lead)
    factory.conversation_store.set_labels(source, {PROJECT_IDENTITY_LABEL_KEY: LEAD_IDENTITY_UUID})
    assert factory.identities.set_active_session(
        project, LEAD_IDENTITY_UUID, source, expected=None
    )
    return client, project, role, lead


def _reviewer(client: Any, project: str) -> object:
    stored = client._transport.app.state.factory.project(project)
    return factory_settings(stored.config).get(REVIEWER_SETTING)


async def test_the_lead_marks_the_reviewer_it_created_and_the_call_is_audited(
    client_for: Any,  # noqa: F811
    db_uri: str,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """As /setup-project does: the Lead creates the reviewing role, then marks it. The
    request's audit row names the tool, the Lead's session, the asker and the role."""
    client, project, role, lead = await _team(client_for, db_uri)
    audited: list[dict[str, object]] = []
    monkeypatch.setattr(factory_tools, "add_audit_attrs", lambda **attrs: audited.append(attrs))
    failed, created = await _call(
        client, lead, "identity_create", name="Code Reviewer", instructions="Review changes."
    )
    assert not failed, created
    failed, message = await _call(
        client,
        lead,
        "reviewer_set",
        identity_ids=[api_identity_id(role), created["id"]],
        parse_json=False,
    )
    assert failed and "Extra reviewers must be identities created by a person" in message
    assert _reviewer(client, project) is None
    audited.clear()
    failed, chosen = await _call(client, lead, "reviewer_set", identity_ids=[created["id"]])
    assert not failed, chosen
    assert chosen["identity_id"] == created["id"] and chosen["identity_ids"] == [created["id"]]
    assert api_identity_id(str(_reviewer(client, project))) == created["id"]
    assert audited == [
        {"factory_tool": "reviewer_set", "project_id": project},
        {
            "factory_tool": "reviewer_set",
            "source_session_id": lead[ORCHESTRATION_SOURCE_HEADER],
            "asker_user_id": ALICE,
            "reviewer_identity_ids": created["id"],
        },
    ]
    # Chosen once, it's the owner's to change: a second call is refused.
    failed, message = await _call(
        client, lead, "reviewer_set", identity_ids=[created["id"]], parse_json=False
    )
    assert failed and "are the owner's to choose" in message


async def test_tool_audit_tags_dispatched_calls_and_unknown_names(
    client_for: Any,  # noqa: F811
    db_uri: str,
) -> None:
    """Calls that reach the provider record bounded tool and project context; schema-rejected
    calls are refused before dispatch."""
    # Local import: the home-space test module imports this module's _team.
    from tests.server.test_factory_lead_home_space_set import _emitted_audit_rows

    client, project, _, lead = await _team(client_for, db_uri)
    with _emitted_audit_rows() as rows:
        failed, page = await _call(client, lead, "ticket_list")
    assert not failed, page
    end_rows = [
        row["attributes"]
        for row in rows
        if row["attributes"].get("phase") == "ok"
        and row["attributes"].get("factory_tool") == "ticket_list"
    ]
    assert len(end_rows) == 1
    assert end_rows[0]["project_id"] == project
    # Unknown names bypass provider dispatch at the gateway; exercise the provider directly.
    factory = client._transport.app.state.factory
    conversation = factory.conversation_store.get_conversation(lead[ORCHESTRATION_SOURCE_HEADER])
    assert conversation is not None
    # A fresh request audit bag, restored afterwards so nothing leaks into other tests.
    token = dl._audit_attrs_var.set(None)
    try:
        dl.reset_request_audit_attrs()
        result = await factory_tools.FactoryTools(factory).call(
            conversation, "unrecognized_tool", {}, None
        )
        bag = dl.current_request_audit_attrs()
    finally:
        dl._audit_attrs_var.reset(token)
    assert result["isError"]
    assert bag["factory_tool"] == "unknown" and bag["project_id"] == project


@pytest.mark.parametrize("choice", [[], "the role"], ids=["cleared", "set, then cleared"])
async def test_a_choice_the_owner_made_stays_theirs_even_once_cleared(
    client_for: Any,  # noqa: F811
    db_uri: str,
    choice: object,
) -> None:
    """An owner who cleared the reviewers, to keep approving in person, leaves a project
    that looks new; the Lead still may not choose them."""
    client, project, role, lead = await _team(client_for, db_uri)
    path = f"/v1/projects/{project}/factory/reviewer"
    if choice == "the role":
        response = await client.put(
            path, json={"identity_ids": [api_identity_id(role)]}, headers=HEADERS
        )
        assert response.status_code == 200, response.text
    response = await client.put(path, json={"identity_ids": []}, headers=HEADERS)
    assert response.status_code == 200, response.text
    assert _reviewer(client, project) is None
    failed, message = await _call(
        client, lead, "reviewer_set", identity_ids=[api_identity_id(role)], parse_json=False
    )
    assert failed and "are the owner's to choose" in message, message
    assert _reviewer(client, project) is None


@pytest.mark.parametrize("history", ["set up before", "cleared on an older server"])
async def test_a_project_without_the_open_choice_stays_the_owners(
    client_for: Any,  # noqa: F811
    db_uri: str,
    history: str,
) -> None:
    """A project an older server set up never stored the open choice, and neither did an
    older server's set or clear, so nothing shows the owner left it to the Lead: refused."""
    client, project, role, lead = await _team(client_for, db_uri)
    settings = SqlAlchemyFactorySettingsStore(db_uri)
    if history == "cleared on an older server":
        # An older server sets, then clears, the reviewer without touching the open choice;
        # its project, set up before this release, never had one.
        settings.update(project, actor_user_id=ALICE, changes={REVIEWER_SETTING: role})
        settings.update(project, actor_user_id=ALICE, changes={REVIEWER_SETTING: None})
    settings.update(project, actor_user_id=ALICE, changes={REVIEWER_CHOICE_OPEN_SETTING: None})
    stored = client._transport.app.state.factory.project(project)
    assert REVIEWER_CHOICE_OPEN_SETTING not in factory_settings(stored.config)
    failed, message = await _call(
        client, lead, "reviewer_set", identity_ids=[api_identity_id(role)], parse_json=False
    )
    assert failed and "are the owner's to choose" in message, message
    assert _reviewer(client, project) is None


async def test_the_owner_deleting_the_reviewer_the_lead_chose_keeps_the_choice_theirs(
    client_for: Any,  # noqa: F811
    db_uri: str,
) -> None:
    """Only a person deletes a role. Deleting the reviewer the Lead chose leaves none set,
    and the Lead may not choose again."""
    client, project, role, lead = await _team(client_for, db_uri)
    failed, created = await _call(
        client, lead, "identity_create", name="Code Reviewer", instructions="Review changes."
    )
    assert not failed, created
    failed, chosen = await _call(client, lead, "reviewer_set", identity_ids=[created["id"]])
    assert not failed, chosen
    deleted = await client.delete(
        f"/v1/projects/{project}/identities/{created['id']}", headers=HEADERS
    )
    assert deleted.status_code == 200, deleted.text
    assert _reviewer(client, project) is None
    failed, message = await _call(
        client, lead, "reviewer_set", identity_ids=[api_identity_id(role)], parse_json=False
    )
    assert failed and "are the owner's to choose" in message, message
    assert _reviewer(client, project) is None


async def test_the_router_check_reuses_the_session_it_read(
    client_for: Any,  # noqa: F811
    db_uri: str,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Without a conversation, live_router_session reads the router's session as before;
    given that very session, it reads nothing more; given another, it ignores it."""
    client, project, _, lead = await _team(client_for, db_uri)
    factory = client._transport.app.state.factory
    store = factory.conversation_store
    source, _ = _session_of(lead)
    other, _ = _session_of(_agent_in(db_uri, project))
    stored = factory.project(project)
    real_get = store.get_conversation
    given, unrelated = real_get(source), real_get(other)
    reads: list[str] = []

    def counted(session_id: str, **kwargs: Any) -> Any:
        reads.append(session_id)
        return real_get(session_id, **kwargs)

    monkeypatch.setattr(store, "get_conversation", counted)
    for conversation, expected in ((None, [source]), (given, []), (unrelated, [source])):
        reads.clear()
        router = factory.live_router_session(stored, conversation=conversation)
        assert router is not None and router.id == source
        assert reads == expected


@pytest.mark.parametrize(
    "caller",
    [
        "another role",
        "the router, when it isn't the Lead",
        "the Lead, when another role routes",
        "a side chat of the Lead",
        "a replaced Lead session",
        "a session of another project",
        "another session's runner token",
        "a session capped below Manager",
        "an asker without Manager access",
    ],
)
async def test_only_the_leads_own_session_may_choose_reviewers(
    client_for: Any,  # noqa: F811
    db_uri: str,
    caller: str,
) -> None:
    client, project, role, lead = await _team(client_for, db_uri)
    factory = client._transport.app.state.factory
    store = factory.conversation_store
    source, _ = _session_of(lead)
    other = _agent_in(db_uri, project)
    other_id, _ = _session_of(other)
    headers = lead
    if caller in ("another role", "the router, when it isn't the Lead"):
        store.set_labels(other_id, {PROJECT_IDENTITY_LABEL_KEY: role})
        assert factory.identities.set_active_session(project, role, other_id, expected=None)
        headers = other
    if caller in ("the router, when it isn't the Lead", "the Lead, when another role routes"):
        if caller == "the Lead, when another role routes":
            store.set_labels(other_id, {PROJECT_IDENTITY_LABEL_KEY: role})
            assert factory.identities.set_active_session(project, role, other_id, expected=None)
        SqlAlchemyFactorySettingsStore(db_uri).update(
            project, actor_user_id=ALICE, changes={ROUTER_SETTING: role}
        )
    elif caller == "a side chat of the Lead":
        store.set_labels(source, {SIDE_CHAT_SOURCE_LABEL_KEY: other_id})
        store.set_labels(other_id, {PROJECT_IDENTITY_LABEL_KEY: LEAD_IDENTITY_UUID})
    elif caller == "a replaced Lead session":
        store.set_labels(other_id, {PROJECT_IDENTITY_LABEL_KEY: LEAD_IDENTITY_UUID})
        assert factory.identities.set_active_session(
            project, LEAD_IDENTITY_UUID, other_id, expected=source
        )
    elif caller == "a session of another project":
        store.set_conversation_project(source, await _project(client, db_uri))
    elif caller == "another session's runner token":
        headers = {**lead, RUNNER_TUNNEL_TOKEN_HEADER: other[RUNNER_TUNNEL_TOKEN_HEADER]}
    elif caller == "a session capped below Manager":
        _damage_cap(db_uri, lead, str(LEVEL_EDIT))
    elif caller == "an asker without Manager access":
        _as(db_uri, lead, BOB)
    refusal = await _refusal(client, headers, role)
    expected = {
        "a side chat of the Lead": "a side chat of it can read and comment",
        "another session's runner token": "This agent cannot change that session",
        "a session capped below Manager": "needs Manager access to the project",
        "an asker without Manager access": "needs a Manager or the owner to ask",
    }.get(caller, "Only the project's Lead, in its own session, can choose")
    assert refusal is not None and expected in refusal, refusal
    assert _reviewer(client, project) is None


async def _refusal(client: Any, headers: dict[str, str], role: str) -> str | None:
    """The refusal *headers*' session gets choosing *role*, or ``None`` if it's accepted.
    A token bound to another session's runner is refused before the tool runs."""
    response = await _rpc(
        client,
        headers,
        "tools/call",
        {"name": "reviewer_set", "arguments": {"identity_ids": [api_identity_id(role)]}},
    )
    if response.status_code == 403:
        return response.text
    assert response.status_code == 200, response.text
    result = response.json()["result"]
    return result["content"][0]["text"] if result.get("isError") else None


@pytest.mark.parametrize("named", ["the Lead", "a retired role", "an unknown role", "no one"])
async def test_the_lead_cant_name_itself_a_retired_or_an_unknown_role(
    client_for: Any,  # noqa: F811
    db_uri: str,
    named: str,
) -> None:
    client, project, role, lead = await _team(client_for, db_uri)
    ids: list[str] = []
    if named == "the Lead":
        ids = [api_identity_id(LEAD_IDENTITY_UUID)]
    elif named == "a retired role":
        retired = await client.post(
            f"/v1/projects/{project}/identities/{api_identity_id(role)}/retire",
            json={"reason": "Not needed"},
            headers=HEADERS,
        )
        assert retired.status_code == 200, retired.text
        ids = [api_identity_id(role)]
    elif named == "an unknown role":
        ids = ["0123456789abcdef0123456789abcdef"]
    failed, message = await _call(client, lead, "reviewer_set", identity_ids=ids, parse_json=False)
    assert failed
    expected = {
        "the Lead": "The Lead can't review",
        "a retired role": "A retired identity can't review",
        "an unknown role": "not found",
        "no one": "identity_ids",
    }
    assert expected[named] in message, message
    assert _reviewer(client, project) is None
