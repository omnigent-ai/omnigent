"""Lead and role sessions never run in a mode that skips approvals; auto is the most allowed."""

from typing import Any
from uuid import uuid4

import httpx
import pytest
from fastapi import Request

from omnigent.codex_approval_modes import codex_permission_preset_from_thread_settings
from omnigent.errors import OmnigentError
from omnigent.harnesses.codex_native.forwarder import _codex_terminal_launch_args_from_settings
from omnigent.native.permission_modes import (
    APPROVAL_SKIPPING_PERMISSION_MODES,
    PERMISSION_LAUNCH_ARGS,
)
from omnigent.runner.identity import ORCHESTRATION_SOURCE_HEADER
from omnigent.server.role_session_modes import (
    ROLE_SESSION_CREATE_STATE,
    approval_skipping_choice,
    drop_stored_skip_modes,
    is_role_session,
    is_role_session_create,
    refuse_role_session_start,
    refuse_stored_skip_modes,
    with_auto_mode_default,
)
from omnigent.server.schemas import SessionCreateMetadata
from omnigent.stores.conversation_store import CODEX_NATIVE_BYPASS_SANDBOX_LABEL_KEY
from omnigent.stores.conversation_store.sqlalchemy_store import SqlAlchemyConversationStore
from omnigent.stores.project_store.sqlalchemy_store import SqlAlchemyProjectStore
from tests.server.routes.test_projects_crud import _as_agent
from tests.server.routes.test_projects_crud import project_agents as project_agents
from tests.server.routes.test_projects_crud import project_app as project_app
from tests.server.routes.test_projects_crud import project_client as project_client

CLAUDE_ARGS = PERMISSION_LAUNCH_ARGS["claude-native"]
# Each way a start or an edit can ask for a mode that skips approvals.
SKIPPING_CHOICES: list[dict[str, Any]] = [
    {"terminal_launch_args": CLAUDE_ARGS["bypassPermissions"]},
    {"terminal_launch_args": CLAUDE_ARGS["dontAsk"]},
    {"terminal_launch_args": ["--permission-mode=bypassPermissions"]},
    {"terminal_launch_args": ["--model", "m1", "--dangerously-skip-permissions"]},
    {"terminal_launch_args": PERMISSION_LAUNCH_ARGS["codex-native"]["full-access"]},
    {"terminal_launch_args": ["-c", "approval_policy=never"]},
    {"labels": {CODEX_NATIVE_BYPASS_SANDBOX_LABEL_KEY: "1"}},
]
# Other spellings with which some harness's launch args choose its permissions.
PERMISSION_SPELLINGS: list[list[str]] = [
    ["-a", "never"],
    ["-anever"],
    ["--ask-for-approval=never"],
    ["--settings", '{"permissions": {"defaultMode": "bypassPermissions"}}'],
    ["--allow-dangerously-skip-permissions"],
    ["--sandbox", "danger-full-access"],
    ["--profile", "unattended"],
    ["--yolo"],
    ["-y"],
    ["-f"],
    ["--force"],
    ["--approval-mode", "yolo"],
    ["--allowedTools", "Bash"],
    # Flags of other CLIs, and ones that load tools, plugins or settings, are refused too:
    # a role's launch args may only choose its mode, model and effort.
    ["--trust-all-tools"],
    ["--trust-tools=fs_write"],
    ["--plugin-dir", "/tmp/plugins"],
    ["--agents", '{"helper": {"permissionMode": "bypassPermissions"}}'],
    ["--yes"],
    ["--auto-approve"],
    ["--allow-all-tools"],
    ["--add-dir", "/tmp/other"],
    ["--model"],
    ["--model", "--yolo"],
    # A mode that keeps approvals, followed by one that doesn't.
    [*CLAUDE_ARGS["auto"], *CLAUDE_ARGS["bypassPermissions"]],
]


@pytest.mark.parametrize("mode", sorted(APPROVAL_SKIPPING_PERMISSION_MODES))
def test_every_approval_skipping_mode_is_found(mode: str) -> None:
    assert approval_skipping_choice(permission_mode=mode) == mode


@pytest.mark.parametrize("args", PERMISSION_SPELLINGS)
def test_role_launch_args_choose_no_mode_in_any_other_spelling(args: list[str]) -> None:
    """Lead and role sessions take a mode only from permission_mode or a harness's own args."""
    assert approval_skipping_choice(terminal_launch_args=args) is not None


@pytest.mark.parametrize(
    ("harness", "mode"),
    [
        (harness, mode)
        for harness, modes in PERMISSION_LAUNCH_ARGS.items()
        for mode in modes
        if mode not in APPROVAL_SKIPPING_PERMISSION_MODES
    ],
)
def test_each_harnesss_own_args_for_a_mode_that_keeps_approvals_pass(harness, mode) -> None:
    args = PERMISSION_LAUNCH_ARGS[harness][mode]
    assert approval_skipping_choice(terminal_launch_args=["--model", "m1", *args]) is None
    assert approval_skipping_choice(terminal_launch_args=[*args, "--effort=high"]) is None


@pytest.mark.parametrize(
    ("harness", "launch_args", "expected"),
    [
        ("claude-native", None, CLAUDE_ARGS["auto"]),
        ("claude-native", [], CLAUDE_ARGS["auto"]),
        ("claude-native", ["--model", "m1"], ["--model", "m1", *CLAUDE_ARGS["auto"]]),
        # A mode someone chose, the manual one included, is kept.
        ("claude-native", CLAUDE_ARGS["default"], CLAUDE_ARGS["default"]),
        ("claude-native", CLAUDE_ARGS["plan"], CLAUDE_ARGS["plan"]),
        ("codex-native", None, PERMISSION_LAUNCH_ARGS["codex-native"]["approve-for-me"]),
        (
            "codex-native",
            PERMISSION_LAUNCH_ARGS["codex-native"]["ask-for-approval"],
            PERMISSION_LAUNCH_ARGS["codex-native"]["ask-for-approval"],
        ),
        # These harnesses have no auto mode to name.
        ("cursor-native", None, None),
        ("devin-native", [], []),
        (None, None, None),
    ],
)
def test_a_role_that_chose_no_mode_starts_in_its_harness_auto_mode(harness, launch_args, expected):
    assert with_auto_mode_default(harness, launch_args) == expected


async def test_a_lead_counts_even_when_the_caller_cant_read_its_project() -> None:
    """The project is read as the session's owner when the caller can't see it."""
    from types import SimpleNamespace

    lead = SimpleNamespace(id="lead", project_id="p1", labels={})
    project = SimpleNamespace(main_session_id="lead")
    projects = SimpleNamespace(
        get=lambda project_id, *, user_id: project if user_id == "owner" else None
    )
    conversations = SimpleNamespace(get_session_owner=lambda session_id: "owner")
    assert await is_role_session(lead, projects, conversations, user_id="co-owner")
    worker = SimpleNamespace(id="worker", project_id="p1", labels={})
    assert not await is_role_session(worker, projects, conversations, user_id="co-owner")


@pytest.mark.parametrize(
    "choice",
    [
        {"permission_mode": "auto"},
        {"permission_mode": "approve-for-me"},
        {"permission_mode": "default"},
        {"terminal_launch_args": CLAUDE_ARGS["auto"]},
        {"terminal_launch_args": ["--model", "m1"]},
        {"labels": {CODEX_NATIVE_BYPASS_SANDBOX_LABEL_KEY: "0"}},
        {},
    ],
)
def test_auto_and_modes_that_ask_are_not_skipping(choice: dict[str, Any]) -> None:
    assert approval_skipping_choice(**choice) is None


def test_stored_skipping_settings_are_dropped_at_start_but_auto_is_kept() -> None:
    """Settings saved before the rule start the session in its default mode instead."""
    payload = {"permission_mode": "bypassPermissions", "terminal_launch_args": ["--yolo"]}
    drop_stored_skip_modes(payload, project_id="p1")
    assert payload == {}
    payload = {"terminal_launch_args": ["--permission-mode=bypassPermissions"]}
    drop_stored_skip_modes(payload, project_id="p1")
    assert payload == {}
    payload = {"permission_mode": "auto", "terminal_launch_args": CLAUDE_ARGS["auto"]}
    drop_stored_skip_modes(payload, project_id="p1")
    assert payload == {"permission_mode": "auto", "terminal_launch_args": CLAUDE_ARGS["auto"]}


def test_saved_settings_refuse_a_new_skipping_mode_but_accept_auto_and_a_resend() -> None:
    for change in (
        {"permission_mode": "bypassPermissions"},
        {"terminal_launch_args": ["--dangerously-skip-permissions"]},
    ):
        with pytest.raises(OmnigentError, match="skips approvals"):
            refuse_stored_skip_modes(change, {})
    refuse_stored_skip_modes({"permission_mode": "auto"}, {})
    legacy = {"permission_mode": "bypassPermissions"}
    refuse_stored_skip_modes({**legacy, "model": "m2"}, legacy)


@pytest.mark.parametrize("caller", ["owner", "agent"])
@pytest.mark.parametrize("role", ["lead", "identity"])
@pytest.mark.parametrize("choice", SKIPPING_CHOICES)
def test_lead_and_role_starts_refuse_a_skipping_mode_whoever_asks(
    caller: str, role: str, choice: dict[str, Any]
) -> None:
    """An agent's call used to get no default but no refusal either; now both refuse."""
    headers = (
        [(ORCHESTRATION_SOURCE_HEADER.lower().encode(), b"source")] if caller == "agent" else []
    )
    request = Request({"type": "http", "headers": headers})
    setattr(request.state, ROLE_SESSION_CREATE_STATE, role == "identity")
    body = SessionCreateMetadata(
        project_id="project",
        project_main_session=role == "lead",
        expected_main_session_id=None,
        **choice,
    )
    assert is_role_session_create(request, body)
    with pytest.raises(OmnigentError, match="skips approvals"):
        refuse_role_session_start(body)


def test_ordinary_session_creates_are_not_role_starts() -> None:
    request = Request({"type": "http", "headers": []})
    body = SessionCreateMetadata(terminal_launch_args=["--dangerously-skip-permissions"])
    assert not is_role_session_create(request, body)


@pytest.mark.parametrize("choice", SKIPPING_CHOICES)
async def test_a_lead_never_starts_in_a_skipping_mode(
    project_client: httpx.AsyncClient, project_agents, db_uri: str, choice: dict[str, Any]
) -> None:
    project = SqlAlchemyProjectStore(db_uri).create(uuid4().hex, "Existing", None)
    agent = project_agents.get_by_name("claude-native-ui")
    refused = await project_client.post(
        "/v1/sessions",
        json={
            "agent_id": agent.id,
            "project_id": project.id,
            "project_main_session": True,
            "expected_main_session_id": None,
            **choice,
        },
        headers={"Idempotency-Key": str(uuid4())},
    )
    assert refused.status_code == 400, refused.text
    assert "skips approvals" in refused.text
    assert "most hands-off mode they can use is auto" in refused.text
    stored = SqlAlchemyProjectStore(db_uri).get(project.id, user_id=None)
    assert stored is not None and stored.main_session_id is None


async def test_a_lead_may_start_in_auto(
    project_client: httpx.AsyncClient, project_agents, db_uri: str
) -> None:
    project = SqlAlchemyProjectStore(db_uri).create(uuid4().hex, "Existing", None)
    agent = project_agents.get_by_name("claude-native-ui")
    started = await project_client.post(
        "/v1/sessions",
        json={
            "agent_id": agent.id,
            "project_id": project.id,
            "project_main_session": True,
            "expected_main_session_id": None,
            "terminal_launch_args": CLAUDE_ARGS["auto"],
        },
        headers={"Idempotency-Key": str(uuid4())},
    )
    assert started.status_code == 201, started.text
    stored = SqlAlchemyConversationStore(db_uri).get_conversation(started.json()["id"])
    assert stored.terminal_launch_args == CLAUDE_ARGS["auto"]


@pytest.mark.parametrize("caller", ["owner", "agent"])
async def test_a_role_starts_without_a_skipping_mode_saved_before_the_rule(
    project_client: httpx.AsyncClient, db_uri: str, caller: str
) -> None:
    """A role whose saved settings skip approvals starts in auto instead."""
    created = (await project_client.post("/v1/projects", json={"name": "P"})).json()
    projects = SqlAlchemyProjectStore(db_uri)
    projects.update(
        created["id"],
        user_id=None,
        config={
            **created["config"],
            "terminal_launch_args": ["--dangerously-skip-permissions"],
            "permission_mode": "bypassPermissions",
        },
    )
    identities = f"/v1/projects/{created['id']}/identities"
    pm = (await project_client.post(identities, json={"name": "PM", "instructions": "x"})).json()
    first = pm["active_session_id"]
    assert first is not None
    conversations = SqlAlchemyConversationStore(db_uri)
    assert conversations.get_conversation(first).terminal_launch_args == CLAUDE_ARGS["auto"]
    # A restart, whoever asks for it, starts without the saved mode too.
    assert (await project_client.delete(f"/v1/sessions/{first}")).status_code == 200
    headers = _as_agent(db_uri, created["main_session_id"]) if caller == "agent" else {}
    reopened = await project_client.post(
        f"{identities}/{pm['id']}/session", json={}, headers=headers
    )
    assert reopened.status_code == 200, reopened.text
    restarted = conversations.get_conversation(reopened.json()["session_id"])
    assert restarted.id != first
    assert restarted.terminal_launch_args == CLAUDE_ARGS["auto"]
    assert CODEX_NATIVE_BYPASS_SANDBOX_LABEL_KEY not in restarted.labels


async def test_a_roles_session_without_factory_starts_one_with_a_model_never_a_skip(
    project_client: httpx.AsyncClient, project_agents, db_uri: str
) -> None:
    """Without Factory, a session a role starts takes the board's safe settings."""
    created = (await project_client.post("/v1/projects", json={"name": "P"})).json()
    identities = f"/v1/projects/{created['id']}/identities"
    pm = (await project_client.post(identities, json={"name": "PM", "instructions": "x"})).json()
    agent = project_agents.get_by_name("claude-native-ui")

    async def start(args: list[str]) -> httpx.Response:
        return await project_client.post(
            "/v1/sessions",
            json={
                "agent_id": agent.id,
                "parent_session_id": pm["active_session_id"],
                "terminal_launch_args": args,
            },
            headers={"Idempotency-Key": str(uuid4())},
        )

    refused = await start(["--model", "m1", "--dangerously-skip-permissions"])
    assert refused.status_code == 400, refused.text
    assert "skips approvals" in refused.text
    started = await start(["--model", "m1", *CLAUDE_ARGS["auto"]])
    assert started.status_code == 201, started.text
    stored = SqlAlchemyConversationStore(db_uri).get_conversation(started.json()["id"])
    assert stored.terminal_launch_args == ["--model", "m1", *CLAUDE_ARGS["auto"]]


async def test_saved_role_settings_refuse_a_skipping_mode(
    project_client: httpx.AsyncClient,
) -> None:
    created = (await project_client.post("/v1/projects", json={"name": "P"})).json()
    path = f"/v1/projects/{created['id']}"
    config = created["config"]
    for change in (
        {"permission_mode": "bypassPermissions"},
        {"terminal_launch_args": ["--dangerously-skip-permissions"]},
        {"terminal_launch_args": ["--permission-mode=bypassPermissions"]},
    ):
        refused = await project_client.patch(path, json={"config": {**config, **change}})
        assert refused.status_code == 400, refused.text
        assert "skips approvals" in refused.text
    kept = await project_client.patch(
        path, json={"config": {**config, "terminal_launch_args": CLAUDE_ARGS["auto"]}}
    )
    assert kept.status_code == 200, kept.text
    new = await project_client.post(
        "/v1/projects", json={"name": "Q", "config": {"permission_mode": "bypassPermissions"}}
    )
    assert new.status_code == 400, new.text


@pytest.mark.parametrize("choice", SKIPPING_CHOICES)
async def test_running_lead_and_role_sessions_refuse_a_switch_into_a_skipping_mode(
    project_client: httpx.AsyncClient, db_uri: str, choice: dict[str, Any]
) -> None:
    created = (await project_client.post("/v1/projects", json={"name": "P"})).json()
    identities = f"/v1/projects/{created['id']}/identities"
    pm = (await project_client.post(identities, json={"name": "PM", "instructions": "x"})).json()
    conversations = SqlAlchemyConversationStore(db_uri)
    for session_id in (pm["active_session_id"], created["main_session_id"]):
        before = conversations.get_conversation(session_id)
        refused = await project_client.patch(f"/v1/sessions/{session_id}", json=choice)
        assert refused.status_code == 400, refused.text
        assert "skips approvals" in refused.text
        after = conversations.get_conversation(session_id)
        assert after.terminal_launch_args == before.terminal_launch_args
        assert after.labels == before.labels


async def test_a_safe_field_doesnt_hide_a_skipping_mode_label_on_a_role(
    project_client: httpx.AsyncClient, db_uri: str
) -> None:
    created = (await project_client.post("/v1/projects", json={"name": "P"})).json()
    identities = f"/v1/projects/{created['id']}/identities"
    pm = (await project_client.post(identities, json={"name": "PM", "instructions": "x"})).json()
    refused = await project_client.patch(
        f"/v1/sessions/{pm['active_session_id']}",
        json={
            "permission_mode": "default",
            "labels": {CLAUDE_MODE_LABEL: "bypassPermissions"},
        },
    )
    assert refused.status_code == 400, refused.text
    assert "skips approvals" in refused.text


async def test_ordinary_sessions_still_switch_into_a_skipping_mode(
    project_client: httpx.AsyncClient, project_agents
) -> None:
    """Outside the Lead and roles, nothing changes: the owner may still choose bypass."""
    created = (await project_client.post("/v1/projects", json={"name": "P"})).json()
    agent = project_agents.get_by_name("claude-native-ui")
    worker = (
        await project_client.post(
            "/v1/sessions", json={"agent_id": agent.id, "project_id": created["id"]}
        )
    ).json()
    switched = await project_client.patch(
        f"/v1/sessions/{worker['id']}",
        json={"terminal_launch_args": ["--dangerously-skip-permissions"]},
    )
    assert switched.status_code == 200, switched.text
    assert switched.json()["terminal_launch_args"] == ["--dangerously-skip-permissions"]


CODEX_ARGS = PERMISSION_LAUNCH_ARGS["codex-native"]
CLAUDE_MODE_LABEL = "omnigent.claude_native.permission_mode"
CODEX_MODE_LABEL = "omnigent.codex_native.approval_mode"


async def _report(client: httpx.AsyncClient, session_id: str, event: str, data: dict) -> None:
    """Post what the session's runner saw in its terminal."""
    response = await client.post(
        f"/v1/sessions/{session_id}/events", json={"type": event, "data": data}
    )
    assert response.status_code == 202, response.text


@pytest.mark.parametrize("target", ["role", "lead"])
async def test_a_reported_skip_mode_is_never_kept_for_a_roles_next_launch(
    project_client: httpx.AsyncClient, db_uri: str, target: str
) -> None:
    """A switch made inside the terminal shows live but isn't saved for the next launch."""
    created = (await project_client.post("/v1/projects", json={"name": "P"})).json()
    identities = f"/v1/projects/{created['id']}/identities"
    pm = (await project_client.post(identities, json={"name": "PM", "instructions": "x"})).json()
    session_id = pm["active_session_id"] if target == "role" else created["main_session_id"]
    conversations = SqlAlchemyConversationStore(db_uri)
    saved = conversations.get_conversation(session_id).terminal_launch_args
    assert saved == CLAUDE_ARGS["auto"]
    for mode in ("bypassPermissions", "dontAsk"):
        await _report(
            project_client,
            session_id,
            "external_permission_mode_change",
            {"permission_mode": mode, "initial_observation": False},
        )
        after = conversations.get_conversation(session_id)
        assert after.terminal_launch_args == saved
        assert after.labels[CLAUDE_MODE_LABEL] == mode
    # A mode that keeps approvals is still saved for the next launch.
    await _report(
        project_client,
        session_id,
        "external_permission_mode_change",
        {"permission_mode": "default", "initial_observation": False},
    )
    assert (
        conversations.get_conversation(session_id).terminal_launch_args == CLAUDE_ARGS["default"]
    )


async def test_an_ordinary_session_still_keeps_a_reported_skip_mode(
    project_client: httpx.AsyncClient, project_agents, db_uri: str
) -> None:
    created = (await project_client.post("/v1/projects", json={"name": "P"})).json()
    agent = project_agents.get_by_name("claude-native-ui")
    worker = (
        await project_client.post(
            "/v1/sessions", json={"agent_id": agent.id, "project_id": created["id"]}
        )
    ).json()
    await _report(
        project_client,
        worker["id"],
        "external_permission_mode_change",
        {"permission_mode": "bypassPermissions", "initial_observation": False},
    )
    stored = SqlAlchemyConversationStore(db_uri).get_conversation(worker["id"])
    assert stored.terminal_launch_args == CLAUDE_ARGS["bypassPermissions"]


# The thread settings Codex reports for each /permissions preset.
CODEX_THREAD_SETTINGS = {
    "ask-for-approval": {
        "approvalPolicy": "on-request",
        "sandboxPolicy": {"type": "workspace-write"},
        "approvalsReviewer": "user",
    },
    "approve-for-me": {
        "approvalPolicy": "on-request",
        "sandboxPolicy": {"type": "workspace-write"},
        "approvalsReviewer": "auto_review",
    },
    "read-only": {
        "approvalPolicy": "on-request",
        "sandboxPolicy": {"type": "read-only"},
        "approvalsReviewer": "user",
    },
    "full-access": {"approvalPolicy": "never", "sandboxPolicy": {"type": "danger-full-access"}},
}


def _codex_report(preset: str) -> dict[str, Any]:
    """The event data the Codex forwarder posts after a switch to *preset*."""
    settings = CODEX_THREAD_SETTINGS[preset]
    assert codex_permission_preset_from_thread_settings(settings) == preset
    return {
        "terminal_launch_args": _codex_terminal_launch_args_from_settings(settings),
        "approval_mode": preset,
    }


async def _codex_role(client: httpx.AsyncClient, project_agents) -> str:
    created = (await client.post("/v1/projects", json={"name": "P"})).json()
    codex = project_agents.get_by_name("codex-native-ui")
    pm = (
        await client.post(
            f"/v1/projects/{created['id']}/identities",
            json={"name": "PM", "instructions": "x", "agent_id": codex.id},
        )
    ).json()
    return pm["active_session_id"]


async def test_a_codex_roles_next_launch_keeps_its_safe_switches_but_not_full_access(
    project_client: httpx.AsyncClient, project_agents, db_uri: str
) -> None:
    """Each switch a person makes in the TUI is kept unless it skips approvals."""
    session_id = await _codex_role(project_client, project_agents)
    conversations = SqlAlchemyConversationStore(db_uri)
    assert (
        conversations.get_conversation(session_id).terminal_launch_args
        == (CODEX_ARGS["approve-for-me"])
    )
    for preset, kept in (
        ("full-access", "approve-for-me"),
        ("read-only", "read-only"),
        ("full-access", "read-only"),
        ("ask-for-approval", "ask-for-approval"),
        ("approve-for-me", "approve-for-me"),
    ):
        await _report(
            project_client,
            session_id,
            "external_codex_approval_mode_change",
            _codex_report(preset),
        )
        after = conversations.get_conversation(session_id)
        assert after.terminal_launch_args == CODEX_ARGS[kept], preset
        assert after.labels[CODEX_MODE_LABEL] == preset


async def test_a_codex_roles_kept_switch_keeps_its_other_args(
    project_client: httpx.AsyncClient, project_agents, db_uri: str
) -> None:
    session_id = await _codex_role(project_client, project_agents)
    edited = await project_client.patch(
        f"/v1/sessions/{session_id}",
        json={"terminal_launch_args": ["--model", "m1", *CODEX_ARGS["ask-for-approval"]]},
    )
    assert edited.status_code == 200, edited.text
    await _report(
        project_client,
        session_id,
        "external_codex_approval_mode_change",
        _codex_report("read-only"),
    )
    stored = SqlAlchemyConversationStore(db_uri).get_conversation(session_id)
    assert stored.terminal_launch_args == ["--model", "m1", *CODEX_ARGS["read-only"]]


async def test_an_ordinary_codex_session_still_keeps_a_reported_full_access(
    project_client: httpx.AsyncClient, project_agents, db_uri: str
) -> None:
    created = (await project_client.post("/v1/projects", json={"name": "P"})).json()
    codex = project_agents.get_by_name("codex-native-ui")
    worker = (
        await project_client.post(
            "/v1/sessions", json={"agent_id": codex.id, "project_id": created["id"]}
        )
    ).json()
    report = _codex_report("full-access")
    await _report(project_client, worker["id"], "external_codex_approval_mode_change", report)
    stored = SqlAlchemyConversationStore(db_uri).get_conversation(worker["id"])
    assert stored.terminal_launch_args == report["terminal_launch_args"]


async def test_a_declined_claude_report_names_auto_on_mode_less_args(
    project_client: httpx.AsyncClient, db_uri: str
) -> None:
    """A role whose args were saved before roles named a mode gets auto named."""
    created = (await project_client.post("/v1/projects", json={"name": "P"})).json()
    identities = f"/v1/projects/{created['id']}/identities"
    pm = (await project_client.post(identities, json={"name": "PM", "instructions": "x"})).json()
    session_id = pm["active_session_id"]
    conversations = SqlAlchemyConversationStore(db_uri)
    conversations.update_conversation(session_id, terminal_launch_args=["--model", "m1"])
    await _report(
        project_client,
        session_id,
        "external_permission_mode_change",
        {"permission_mode": "bypassPermissions", "initial_observation": False},
    )
    stored = conversations.get_conversation(session_id)
    assert stored.terminal_launch_args == ["--model", "m1", *CLAUDE_ARGS["auto"]]
    assert stored.labels[CLAUDE_MODE_LABEL] == "bypassPermissions"


async def test_editing_a_roles_args_keeps_its_mode_named(
    project_client: httpx.AsyncClient, db_uri: str
) -> None:
    """New args that choose no mode start the next launch in auto, named explicitly."""
    created = (await project_client.post("/v1/projects", json={"name": "P"})).json()
    identities = f"/v1/projects/{created['id']}/identities"
    pm = (await project_client.post(identities, json={"name": "PM", "instructions": "x"})).json()
    for session_id in (pm["active_session_id"], created["main_session_id"]):
        edited = await project_client.patch(
            f"/v1/sessions/{session_id}", json={"terminal_launch_args": ["--model", "m1"]}
        )
        assert edited.status_code == 200, edited.text
        assert edited.json()["terminal_launch_args"] == ["--model", "m1", *CLAUDE_ARGS["auto"]]
        cleared = await project_client.patch(
            f"/v1/sessions/{session_id}", json={"terminal_launch_args": []}
        )
        assert cleared.json()["terminal_launch_args"] == CLAUDE_ARGS["auto"]
        # Picking the manual mode keeps it.
        manual = await project_client.patch(
            f"/v1/sessions/{session_id}", json={"terminal_launch_args": CLAUDE_ARGS["default"]}
        )
        assert manual.json()["terminal_launch_args"] == CLAUDE_ARGS["default"]
