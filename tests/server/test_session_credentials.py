"""Per-session runner credentials: what they bind, where they come from, and who they verify.

Two of Alice's sessions share one runner, so its token speaks for both. Each case below is
the second session trying to pass as the first, or the first session's own runner, at one of
the server's checks.
"""

from __future__ import annotations

import os
import uuid
from dataclasses import replace
from pathlib import Path
from types import SimpleNamespace
from typing import Any

import httpx
import pytest
from starlette.requests import Request

from omnigent.db.db_models import current_workspace_id
from omnigent.errors import ErrorCode, OmnigentError
from omnigent.process_logging import redact_log_text
from omnigent.runner.identity import (
    ORCHESTRATION_SOURCE_HEADER,
    RUNNER_TUNNEL_TOKEN_HEADER,
    SESSION_CREDENTIAL_HEADER,
    token_bound_runner_id,
)
from omnigent.runner.session_init_protocol import SESSION_INIT_PAYLOAD_KEY
from omnigent.runner.transports.ws_tunnel.frames import SESSION_CREDENTIALS_CAPABILITY
from omnigent.server import session_credentials
from omnigent.server.auth import LEVEL_OWNER, UnifiedAuthProvider
from omnigent.server.routes._agent_origin import resolve_agent_origin
from omnigent.server.routes._sessions.helpers import (
    _require_runner_owned_label_authority,
    _require_subagent_label_authority,
)
from omnigent.server.session_credentials import (
    SESSION_CREDENTIAL_SECRET_ENV_VAR,
    CredentialCheck,
    check_session_credential,
    derive_session_credential,
    session_credential_secret,
    with_session_credential,
)
from omnigent.server.session_orchestration import require_bound_source
from omnigent.stores.conversation_store import ASSISTANT_LABEL_KEY, PROJECT_IDENTITY_LABEL_KEY
from omnigent.stores.conversation_store.sqlalchemy_store import SqlAlchemyConversationStore
from omnigent.stores.permission_store.sqlalchemy_store import SqlAlchemyPermissionStore
from omnigent.stores.project_store.sqlalchemy_store import SqlAlchemyProjectStore

_ALICE = "alice@example.com"
_TOKEN = "shared-runner-token"
_RUNNER = token_bound_runner_id(_TOKEN)
_WRONG = "f" * 64


def _credential(conversations: SqlAlchemyConversationStore, session_id: str) -> str:
    state = conversations.session_credential_state(session_id)
    assert state is not None and state.runner_id is not None
    return derive_session_credential(
        session_credential_secret(),
        workspace_id=current_workspace_id(),
        session_id=session_id,
        runner_id=state.runner_id,
        epoch=state.epoch,
    )


def _request(headers: dict[str, str], app: Any) -> Request:
    return Request(
        {
            "type": "http",
            "method": "POST",
            "path": "/",
            "headers": [(key.lower().encode(), value.encode()) for key, value in headers.items()],
            "client": ("192.0.2.10", 12345),
            "app": app,
        }
    )


def _runner_request(app: Any, headers: dict[str, str] | None = None) -> Request:
    """A request the runner marks as an agent's, with *headers* added."""
    return _request({RUNNER_TUNNEL_TOKEN_HEADER: _TOKEN, **(headers or {})}, app)


@pytest.fixture
def shared_runner(db_uri: str) -> SimpleNamespace:
    """Alice's ``target`` and ``other`` sessions, both on one runner; ``target`` is marked."""
    conversations = SqlAlchemyConversationStore(db_uri)
    permissions = SqlAlchemyPermissionStore(db_uri)
    target = conversations.create_conversation()
    other = conversations.create_conversation()
    for session in (target, other):
        assert conversations.set_runner_id(session.id, _RUNNER)
        permissions.grant(_ALICE, session.id, LEVEL_OWNER)
    conversations.mark_requires_session_credential(target.id)
    app = SimpleNamespace(
        state=SimpleNamespace(
            runner_tunnel_runner_ids=None, tunnel_registry=None, project_store=None
        )
    )
    target_credential = _credential(conversations, target.id)
    # The target's credential before its runner was last bound.
    stale = derive_session_credential(
        session_credential_secret(),
        workspace_id=current_workspace_id(),
        session_id=target.id,
        runner_id=_RUNNER,
        epoch=0,
    )
    return SimpleNamespace(
        conversations=conversations,
        permissions=permissions,
        app=app,
        target=target.id,
        other=other.id,
        credentials={
            "own": target_credential,
            "other session's": _credential(conversations, other.id),
            "earlier binding's": stale,
            "wrong": _WRONG,
            "missing": None,
        },
    )


_REFUSED_CREDENTIALS = ("other session's", "earlier binding's", "wrong", "missing")


# ── What a credential binds ─────────────────────────────────────────────────


def test_a_credential_binds_its_session_runner_and_epoch() -> None:
    secret = b"k" * 32
    base = {"workspace_id": 0, "session_id": "s1", "runner_id": "r1", "epoch": 1}
    credential = derive_session_credential(secret, **base)

    assert derive_session_credential(secret, **base) == credential
    for change in ({"session_id": "s2"}, {"runner_id": "r2"}, {"epoch": 2}, {"workspace_id": 1}):
        assert derive_session_credential(secret, **{**base, **change}) != credential
    # Fields are JSON-encoded, so moving a separator between two fields changes the input.
    assert derive_session_credential(
        secret, workspace_id=0, session_id="s1\nr", runner_id="1", epoch=1
    ) != derive_session_credential(
        secret, workspace_id=0, session_id="s1", runner_id="r\n1", epoch=1
    )
    assert derive_session_credential(b"j" * 32, **base) != credential


def test_the_secret_outlives_a_restart_in_the_data_dir_unless_configured(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    monkeypatch.delenv(SESSION_CREDENTIAL_SECRET_ENV_VAR, raising=False)
    monkeypatch.setenv("OMNIGENT_DATA_DIR", str(tmp_path))
    monkeypatch.setattr(session_credentials, "_process_secret", None)

    secret = session_credential_secret()

    assert len(secret) == 32
    assert session_credential_secret() is secret
    key_file = tmp_path / session_credentials.SESSION_CREDENTIAL_KEY_FILE
    assert os.listdir(tmp_path) == [key_file.name]
    assert key_file.stat().st_mode & 0o777 == 0o600
    # A new server process reads the same key back.
    monkeypatch.setattr(session_credentials, "_process_secret", None)
    assert session_credential_secret() == secret


def test_a_data_dir_that_cant_hold_the_key_falls_back_to_memory(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    blocked = tmp_path / "not-a-directory"
    blocked.write_text("")
    monkeypatch.delenv(SESSION_CREDENTIAL_SECRET_ENV_VAR, raising=False)
    monkeypatch.setenv("OMNIGENT_DATA_DIR", str(blocked))
    monkeypatch.setattr(session_credentials, "_process_secret", None)

    secret = session_credential_secret()

    assert len(secret) == 32
    assert session_credential_secret() is secret

    monkeypatch.setenv(SESSION_CREDENTIAL_SECRET_ENV_VAR, "ab" * 32)
    assert session_credential_secret() == bytes.fromhex("ab" * 32)
    monkeypatch.setenv(SESSION_CREDENTIAL_SECRET_ENV_VAR, "ab" * 16)
    with pytest.raises(ValueError, match="at least 32 bytes"):
        session_credential_secret()


def test_each_new_runner_binding_starts_a_new_epoch(db_uri: str) -> None:
    conversations = SqlAlchemyConversationStore(db_uri)
    session = conversations.create_conversation()

    def epoch() -> int:
        state = conversations.session_credential_state(session.id)
        assert state is not None
        return state.epoch

    assert epoch() == 0
    assert conversations.set_runner_id(session.id, _RUNNER)
    assert epoch() == 1
    conversations.replace_runner_id(session.id, _RUNNER)
    assert epoch() == 1  # Same runner: the credential it holds stays valid.
    conversations.replace_runner_id(session.id, "another-runner")
    assert epoch() == 2
    conversations.replace_runner_id(session.id, _RUNNER, expected_runner_id="another-runner")
    assert epoch() == 3
    conversations.clear_runner_id(session.id)
    conversations.replace_runner_id(session.id, _RUNNER)
    # Detached and bound again to the same runner: a credential leaked before is dead.
    assert epoch() == 5
    assert conversations.get_conversation(session.id).session_credential_epoch == 5


def test_the_requirement_is_never_cleared(db_uri: str) -> None:
    conversations = SqlAlchemyConversationStore(db_uri)
    marked = conversations.create_conversation()
    bystander = conversations.create_conversation()
    elsewhere = conversations.create_conversation()
    assert conversations.set_runner_id(marked.id, _RUNNER)
    assert conversations.set_runner_id(bystander.id, _RUNNER)
    assert conversations.set_runner_id(elsewhere.id, "another-runner")

    conversations.mark_runner_sessions_require_credential(_RUNNER)
    conversations.replace_runner_id(marked.id, "an-older-runner")
    conversations.clear_runner_id(marked.id)

    required = {
        session.id: conversations.session_credential_state(session.id).required
        for session in (marked, bystander, elsewhere)
    }
    assert required == {marked.id: True, bystander.id: True, elsewhere.id: False}


# ── Who must present one ────────────────────────────────────────────────────


@pytest.mark.parametrize("label", [ASSISTANT_LABEL_KEY, PROJECT_IDENTITY_LABEL_KEY])
def test_otto_and_role_sessions_always_need_their_credential(db_uri: str, label: str) -> None:
    conversations = SqlAlchemyConversationStore(db_uri)
    session = conversations.create_conversation(labels={label: "1"})
    assert conversations.set_runner_id(session.id, _RUNNER)
    app = SimpleNamespace(state=SimpleNamespace(tunnel_registry=None, project_store=None))

    missing = check_session_credential(_runner_request(app), session.id, conversations)
    own = _request({SESSION_CREDENTIAL_HEADER: _credential(conversations, session.id)}, app)

    assert missing is CredentialCheck.REFUSED
    assert check_session_credential(own, session.id, conversations) is CredentialCheck.PROVEN


def test_a_projects_lead_always_needs_its_credential(db_uri: str) -> None:
    conversations = SqlAlchemyConversationStore(db_uri)
    projects = SqlAlchemyProjectStore(db_uri)
    lead = conversations.create_conversation()
    worker = conversations.create_conversation()
    project = projects.create(uuid.uuid4().hex, "Board", _ALICE)
    projects.update(project.id, user_id=_ALICE, main_session_id=lead.id)
    for session in (lead, worker):
        conversations.set_conversation_project(session.id, project.id)
        assert conversations.set_runner_id(session.id, _RUNNER)
    app = SimpleNamespace(state=SimpleNamespace(tunnel_registry=None, project_store=projects))
    request = _runner_request(app)

    assert check_session_credential(request, lead.id, conversations) is CredentialCheck.REFUSED
    assert check_session_credential(request, worker.id, conversations) is CredentialCheck.ABSENT


def test_an_unmarked_session_on_an_older_runner_works_as_before(db_uri: str) -> None:
    conversations = SqlAlchemyConversationStore(db_uri)
    session = conversations.create_conversation()
    assert conversations.set_runner_id(session.id, _RUNNER)
    app = SimpleNamespace(state=SimpleNamespace(tunnel_registry=None, project_store=None))

    def check(credential: str | None) -> CredentialCheck:
        headers = {SESSION_CREDENTIAL_HEADER: credential} if credential else {}
        return check_session_credential(_runner_request(app, headers), session.id, conversations)

    assert check(None) is CredentialCheck.ABSENT
    assert check(_WRONG) is CredentialCheck.REFUSED
    assert check(_credential(conversations, session.id)) is CredentialCheck.PROVEN


def test_a_runner_connected_with_credentials_needs_them_before_any_mark(db_uri: str) -> None:
    conversations = SqlAlchemyConversationStore(db_uri)
    session = conversations.create_conversation()
    assert conversations.set_runner_id(session.id, _RUNNER)
    tunnel = SimpleNamespace(hello=SimpleNamespace(capabilities=[SESSION_CREDENTIALS_CAPABILITY]))
    registry = SimpleNamespace(get=lambda runner_id: tunnel if runner_id == _RUNNER else None)
    app = SimpleNamespace(state=SimpleNamespace(tunnel_registry=registry, project_store=None))

    check = check_session_credential(_runner_request(app), session.id, conversations)

    assert check is CredentialCheck.REFUSED


# ── Each place that trusts a claim to be a session ─────────────────────────


def _resolve_agent_origin(world: SimpleNamespace, headers: dict[str, str]) -> bool:
    origin = resolve_agent_origin(
        _request(headers, world.app),
        owner=_ALICE,
        auth_provider=UnifiedAuthProvider(source="header", local_single_user=False),
        conversation_store=world.conversations,
        permission_store=world.permissions,
    )
    return origin.session_ids == frozenset({world.target})


def _require_bound_source(world: SimpleNamespace, headers: dict[str, str]) -> bool:
    try:
        require_bound_source(
            _request(headers, world.app),
            _ALICE,
            world.conversations,
            world.permissions,
            private=False,
        )
    except OmnigentError as refused:
        assert refused.code == ErrorCode.FORBIDDEN
        return False
    return True


def _runner_owned_label(world: SimpleNamespace, headers: dict[str, str]) -> bool:
    request = _request(headers, world.app)
    try:
        _require_runner_owned_label_authority(
            reserved_keys=("omnigent.claude_native.bridge_id",),
            agent_call=False,
            tunnel_token=headers.get(RUNNER_TUNNEL_TOKEN_HEADER),
            bound_runner_id=_RUNNER,
            allowed_tunnel_runner_ids=None,
            multi_user=True,
            credential=check_session_credential(request, world.target, world.conversations),
        )
    except OmnigentError:
        return False
    return True


def _subagent_create(world: SimpleNamespace, headers: dict[str, str]) -> bool:
    request = _request(headers, world.app)
    try:
        _require_subagent_label_authority(
            labels={"omnigent.subagent.dispatch_id": "subagent_a1b2c3d4e5f6"},
            agent_call=False,
            tunnel_token=headers.get(RUNNER_TUNNEL_TOKEN_HEADER),
            inherited_runner_id=_RUNNER,
            allowed_tunnel_runner_ids=None,
            multi_user=True,
            parent_credential=check_session_credential(request, world.target, world.conversations),
        )
    except OmnigentError:
        return False
    return True


_VERIFY_POINTS = {
    "named source": _resolve_agent_origin,
    "bound source": _require_bound_source,
    "runner-owned label": _runner_owned_label,
    "sub-agent create": _subagent_create,
}


@pytest.mark.parametrize("credential", ["own", *_REFUSED_CREDENTIALS])
@pytest.mark.parametrize("point", list(_VERIFY_POINTS))
def test_another_session_on_the_runner_cannot_pass_as_the_session(
    shared_runner: SimpleNamespace, point: str, credential: str
) -> None:
    headers = {
        ORCHESTRATION_SOURCE_HEADER: shared_runner.target,
        RUNNER_TUNNEL_TOKEN_HEADER: _TOKEN,
    }
    if shared_runner.credentials[credential]:
        headers[SESSION_CREDENTIAL_HEADER] = shared_runner.credentials[credential]

    assert _VERIFY_POINTS[point](shared_runner, headers) is (credential == "own")


@pytest.mark.parametrize("point", ["named source", "bound source", "runner-owned label"])
def test_the_sessions_own_credential_stands_in_for_the_token(
    shared_runner: SimpleNamespace, point: str
) -> None:
    own = shared_runner.credentials["own"]
    headers = {ORCHESTRATION_SOURCE_HEADER: shared_runner.target, SESSION_CREDENTIAL_HEADER: own}

    assert _VERIFY_POINTS[point](shared_runner, headers) is True


def test_a_token_for_another_runner_still_refuses_a_valid_credential(
    shared_runner: SimpleNamespace,
) -> None:
    headers = {
        ORCHESTRATION_SOURCE_HEADER: shared_runner.target,
        RUNNER_TUNNEL_TOKEN_HEADER: "a-different-runner-token",
        SESSION_CREDENTIAL_HEADER: shared_runner.credentials["own"],
    }

    assert _resolve_agent_origin(shared_runner, headers) is False
    assert _require_bound_source(shared_runner, headers) is False


def test_the_sub_agent_create_never_takes_a_credential_for_the_token(
    shared_runner: SimpleNamespace,
) -> None:
    headers = {SESSION_CREDENTIAL_HEADER: shared_runner.credentials["own"]}

    assert _subagent_create(shared_runner, headers) is False


def test_a_loopback_caller_without_a_token_still_needs_the_credential(
    shared_runner: SimpleNamespace,
) -> None:
    connection = Request(
        {
            "type": "http",
            "headers": [
                (ORCHESTRATION_SOURCE_HEADER.lower().encode(), shared_runner.target.encode())
            ],
            "client": ("127.0.0.1", 12345),
            "app": shared_runner.app,
        }
    )
    origin = resolve_agent_origin(
        connection,
        owner=_ALICE,
        auth_provider=UnifiedAuthProvider(source="header", local_single_user=False),
        conversation_store=shared_runner.conversations,
        permission_store=shared_runner.permissions,
    )

    assert origin.session_ids == frozenset()
    assert origin.missing == "the source session's credential"


# ── Delivery in session-init ────────────────────────────────────────────────


def _init_payload(session_id: str) -> dict[str, object]:
    return {SESSION_INIT_PAYLOAD_KEY: {"session_id": session_id}}


def _app_with_tunnel(conversations: Any, capabilities: list[str] | None) -> Any:
    tunnel = (
        None
        if capabilities is None
        else SimpleNamespace(hello=SimpleNamespace(capabilities=capabilities))
    )
    registry = SimpleNamespace(get=lambda runner_id: tunnel)
    return SimpleNamespace(
        state=SimpleNamespace(
            conversation_store=conversations, tunnel_registry=registry, project_store=None
        )
    )


async def test_a_runner_with_credentials_gets_one_and_marks_the_session(db_uri: str) -> None:
    conversations = SqlAlchemyConversationStore(db_uri)
    session = conversations.create_conversation()
    assert conversations.set_runner_id(session.id, _RUNNER)
    app = _app_with_tunnel(conversations, [SESSION_CREDENTIALS_CAPABILITY])

    payload = await with_session_credential(
        _init_payload(session.id), conversations.get_conversation(session.id), app.state
    )

    envelope = payload[SESSION_INIT_PAYLOAD_KEY]
    assert envelope["session_credential"] == _credential(conversations, session.id)
    assert conversations.session_credential_state(session.id).required is True


async def test_an_older_runner_gets_none_and_keeps_an_ordinary_session_working(
    db_uri: str,
) -> None:
    conversations = SqlAlchemyConversationStore(db_uri)
    session = conversations.create_conversation()
    assert conversations.set_runner_id(session.id, _RUNNER)
    app = _app_with_tunnel(conversations, [])
    payload = _init_payload(session.id)

    assert (
        await with_session_credential(
            payload, conversations.get_conversation(session.id), app.state
        )
        == payload
    )
    assert conversations.session_credential_state(session.id).required is False


@pytest.mark.parametrize("marked", ["marked", "otto"])
async def test_an_older_runner_cannot_host_a_session_that_needs_a_credential(
    db_uri: str, marked: str
) -> None:
    conversations = SqlAlchemyConversationStore(db_uri)
    session = conversations.create_conversation(
        labels={ASSISTANT_LABEL_KEY: "1"} if marked == "otto" else None
    )
    assert conversations.set_runner_id(session.id, _RUNNER)
    if marked == "marked":
        conversations.mark_requires_session_credential(session.id)
    app = _app_with_tunnel(conversations, [])

    with pytest.raises(OmnigentError) as refused:
        await with_session_credential(
            _init_payload(session.id), conversations.get_conversation(session.id), app.state
        )

    assert refused.value.code == ErrorCode.RUNNER_CAPABILITY_MISMATCH


async def test_an_embedded_runner_gets_one_without_marking(db_uri: str) -> None:
    conversations = SqlAlchemyConversationStore(db_uri)
    session = conversations.create_conversation()
    assert conversations.set_runner_id(session.id, _RUNNER)
    app = _app_with_tunnel(conversations, None)
    conversation = conversations.get_conversation(session.id)

    payload = await with_session_credential(_init_payload(session.id), conversation, app.state)

    assert payload[SESSION_INIT_PAYLOAD_KEY]["session_credential"] == _credential(
        conversations, session.id
    )
    assert conversations.session_credential_state(session.id).required is False
    # Without a server app there is nothing to deliver.
    assert await with_session_credential(_init_payload(session.id), conversation, None) == (
        _init_payload(session.id)
    )


def test_logs_redact_the_credential_as_a_header_and_as_an_envelope_field() -> None:
    credential = "0123456789abcdef" * 4
    lines = (
        f"{SESSION_CREDENTIAL_HEADER}: {credential}",
        f'{{"session_credential": "{credential}"}}',
    )

    for line in lines:
        assert credential not in redact_log_text(line)


def test_a_request_without_a_runners_markers_is_the_persons_and_isnt_checked(
    db_uri: str,
) -> None:
    conversations = SqlAlchemyConversationStore(db_uri)
    session = conversations.create_conversation(labels={ASSISTANT_LABEL_KEY: "1"})
    assert conversations.set_runner_id(session.id, _RUNNER)
    app = SimpleNamespace(state=SimpleNamespace(tunnel_registry=None, project_store=None))

    check = check_session_credential(_request({}, app), session.id, conversations)

    assert check is CredentialCheck.ABSENT


# ── Wakes nobody asked for in chat ──────────────────────────────────────────


class _CapturingRunner:
    """A runner that records each session-init body and accepts it."""

    def __init__(self) -> None:
        self.bodies: list[dict[str, Any]] = []

    async def post(self, path: str, **kwargs: Any) -> httpx.Response:
        self.bodies.append(kwargs["json"])
        return httpx.Response(201, json={}, request=httpx.Request("POST", path))


async def test_an_unattended_wake_re_sends_the_current_credential(db_uri: str) -> None:
    """A doorbell, scheduled fire or goal wake of an idle session re-delivers its credential.

    After a runner or server restart the runner's copy is stale. These wakes initialize
    without the readiness cache, so each one re-sends session-init with the current one.
    """
    from omnigent.server.routes._sessions.orchestration import _ensure_runner_session_initialized

    conversations = SqlAlchemyConversationStore(db_uri)
    session = conversations.create_conversation()
    assert conversations.set_runner_id(session.id, _RUNNER)
    app = _app_with_tunnel(conversations, [SESSION_CREDENTIALS_CAPABILITY])
    conversation = replace(conversations.get_conversation(session.id), agent_id="agent_test")
    runner = _CapturingRunner()

    for _wake in range(2):
        await _ensure_runner_session_initialized(
            session.id,
            conversation,
            runner,  # type: ignore[arg-type]
            conversations,
            credentials_state=app.state,
        )

    expected = _credential(conversations, session.id)
    assert [body[SESSION_INIT_PAYLOAD_KEY]["session_credential"] for body in runner.bodies] == [
        expected,
        expected,
    ]


def test_a_malformed_secret_stops_the_server_at_startup(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    from omnigent.runtime.agent_cache import AgentCache
    from omnigent.server.app import create_app
    from omnigent.stores.agent_store.sqlalchemy_store import SqlAlchemyAgentStore
    from omnigent.stores.artifact_store.local import LocalArtifactStore
    from omnigent.stores.file_store.sqlalchemy_store import SqlAlchemyFileStore

    monkeypatch.setenv(SESSION_CREDENTIAL_SECRET_ENV_VAR, "not-hex")
    uri = f"sqlite:///{tmp_path / 'startup.db'}"
    artifacts = LocalArtifactStore(str(tmp_path / "artifacts"))

    with pytest.raises(ValueError, match="hexadecimal"):
        create_app(
            agent_store=SqlAlchemyAgentStore(uri),
            file_store=SqlAlchemyFileStore(uri),
            conversation_store=SqlAlchemyConversationStore(uri),
            artifact_store=artifacts,
            agent_cache=AgentCache(artifact_store=artifacts, cache_dir=tmp_path / "cache"),
        )
