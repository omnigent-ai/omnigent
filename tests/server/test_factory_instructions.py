"""The server registers Factory's instructions provider, so session-init messages carry its text.

With Factory present but the flag off, the init carries empty text, which clears what
the runner kept: no Factory store is read and native launches are what they are on a
server without any provider. A server without Factory registers no Factory provider.
"""

from __future__ import annotations

import asyncio
import json
import logging
import uuid
from collections.abc import Iterator
from contextlib import contextmanager
from contextvars import ContextVar
from dataclasses import replace
from pathlib import Path
from typing import Any

import pytest
from fastapi import FastAPI

from omnigent.db.db_models import DEFAULT_WORKSPACE_ID
from omnigent.db.envelope import FACTORY_ENVELOPE_DOMAIN, set_envelope_cipher
from omnigent.entities import Conversation
from omnigent.factory.background import set_background_scope
from omnigent.factory.beta.memory import memory_index
from omnigent.factory.connection_deliveries import CONNECTION_DELIVERY_AUTHORITY
from omnigent.factory.helper_limit import DEFAULT_MAX_CONCURRENT_HELPERS
from omnigent.factory.identity_store import LEAD_IDENTITY_UUID, SqlAlchemyProjectIdentityStore
from omnigent.factory.instructions import (
    UNTRUSTED_INPUT_NOTICE,
    FactoryInstructionsProvider,
    identity_block,
    mandate_block,
)
from omnigent.factory.project_settings import SqlAlchemyFactorySettingsStore
from omnigent.factory.role_guidance import (
    LEAD_SKILL,
    TICKET_WORK_INSTRUCTIONS,
    helper_limit_section,
)
from omnigent.runner import session_instructions as runner_instructions
from omnigent.runner.session_init_protocol import (
    SESSION_INIT_PAYLOAD_KEY,
    build_runner_session_init_payload,
    parse_runner_session_init_envelope,
)
from omnigent.runtime.agent_cache import AgentCache
from omnigent.runtime.project_instructions_notice import with_update_channel_note
from omnigent.server import session_instructions
from omnigent.server.app import create_app
from omnigent.server.feature_flags import resolve_feature_flags
from omnigent.server.fork_environment_instructions import ForkEnvironmentInstructionsProvider
from omnigent.server.routes._sessions.orchestration import _ensure_runner_session_initialized
from omnigent.server.runner_session_init import RunnerSessionInitializer
from omnigent.server.session_instructions import session_init_payload_with_window
from omnigent.spec.types import AgentSpec, ExecutorSpec
from omnigent.stores.agent_store.sqlalchemy_store import SqlAlchemyAgentStore
from omnigent.stores.artifact_store.local import LocalArtifactStore
from omnigent.stores.conversation_store import (
    AUTO_COMPACT_WINDOW_LABEL_KEY,
    PROJECT_IDENTITY_LABEL_KEY,
)
from omnigent.stores.conversation_store.sqlalchemy_store import SqlAlchemyConversationStore
from omnigent.stores.file_store.sqlalchemy_store import SqlAlchemyFileStore
from omnigent.stores.project_store.factory_seal import clear_opened_settings_cache
from omnigent.stores.project_store.sqlalchemy_store import SqlAlchemyProjectStore
from tests._helpers.statements import recorded_statements
from tests.db.test_envelope import _XorCipher
from tests.server.test_factory_feature_gate import _AllowlistFlags
from tests.server.test_factory_lifecycle import FACTORY_TABLES, _app
from tests.server.test_runner_session_init import _Agents, _Client, _Registry
from tests.server.test_session_instructions import _initializer, _recording_runner

# The helper section that role and Lead guidance ends with at the default limit.
DEFAULT_HELPERS = helper_limit_section(DEFAULT_MAX_CONCURRENT_HELPERS)


def _app_without_factory(db_uri: str, tmp_path: Path) -> FastAPI:
    artifacts = LocalArtifactStore(str(tmp_path / "artifacts"))
    return create_app(
        agent_store=SqlAlchemyAgentStore(db_uri),
        file_store=SqlAlchemyFileStore(db_uri),
        conversation_store=SqlAlchemyConversationStore(db_uri),
        artifact_store=artifacts,
        agent_cache=AgentCache(artifact_store=artifacts, cache_dir=tmp_path / "cache"),
        feature_flags=resolve_feature_flags({"OMNIGENT_FEATURES": "factory"}),
    )


def _reviewer_session(db_uri: str, *, owner_id: str | None = None) -> Conversation:
    """A Reviewer session in an opted-in project with a mandate."""
    project_id = uuid.uuid4().hex
    SqlAlchemyProjectStore(db_uri).create(project_id, f"Board {project_id[:6]}", owner_id)
    SqlAlchemyFactorySettingsStore(db_uri).update(
        project_id,
        actor_user_id=owner_id,
        changes={"enabled": True, "mandate": "Ship weekly."},
    )
    reviewer = SqlAlchemyProjectIdentityStore(db_uri).create_identity(
        project_id, actor_user_id=owner_id, name="Reviewer", instructions="Review every PR."
    )
    return Conversation(
        id="conv_factory_instr",
        created_at=10,
        updated_at=11,
        root_conversation_id="conv_factory_instr",
        agent_id="agent_instr",
        runner_id="runner_instr",
        project_id=project_id,
        labels={PROJECT_IDENTITY_LABEL_KEY: reviewer.id},
    )


async def _init_body(conversation: Conversation, monkeypatch: pytest.MonkeyPatch) -> str:
    """The session-init body the server's shared initializer posts to the runner."""
    bodies: list[dict[str, Any]] = []
    async with _recording_runner(bodies) as runner:
        await _initializer(conversation, runner, monkeypatch)
    [body] = bodies
    return json.dumps(body, sort_keys=True)


async def _launch_text(session_id: str) -> str:
    """The instructions a native launch of *session_id* composes on this runner."""
    from omnigent.runner.native.orchestration import _native_startup_instructions

    spec = AgentSpec(
        spec_version=1, name="claude_code", instructions="Be concise.", executor=ExecutorSpec()
    )
    return await _native_startup_instructions(spec, None, session_id)


_principal: ContextVar[int | None] = ContextVar("test_background_principal", default=None)


@contextmanager
def _principal_scope(workspace_id: int) -> Iterator[None]:
    """The background principal a deployment's provider enters for a workspace."""
    token = _principal.set(workspace_id)
    try:
        yield
    finally:
        _principal.reset(token)


class _PrincipalCipher(_XorCipher):
    """A key service that refuses any decrypt made without a background principal."""

    def __init__(self) -> None:
        super().__init__()
        self.decrypt_principals: list[int | None] = []

    def decrypt(self, metadata: dict[str, str], ciphertext: bytes) -> bytes:
        principal = _principal.get()
        self.decrypt_principals.append(principal)
        if principal is None:
            raise RuntimeError("key service refused a decrypt with no principal")
        return super().decrypt(metadata, ciphertext)


@pytest.mark.asyncio
async def test_session_init_reads_sealed_settings_only_under_the_workspace_principal(
    runtime_init: None, db_uri: str, tmp_path: Path
) -> None:
    """A recovered session's init opens its sealed mandate under the workspace's principal."""
    cipher = _PrincipalCipher()
    set_envelope_cipher(cipher, domain=FACTORY_ENVELOPE_DOMAIN)
    set_background_scope(_principal_scope)
    try:
        app = _app(db_uri, tmp_path, "factory")
        with _principal_scope(DEFAULT_WORKSPACE_ID):
            conversation = _reviewer_session(db_uri)
        clear_opened_settings_cache()
        cipher.decrypt_principals.clear()
        async with app.router.lifespan_context(app):
            [provider] = [
                p
                for p in session_instructions._providers
                if isinstance(p, FactoryInstructionsProvider)
            ]
            # Session init reads providers in a worker thread, never on the event loop.
            text, window = await asyncio.to_thread(provider.current_launch, conversation)
    finally:
        set_background_scope(None)
        set_envelope_cipher(None, domain=FACTORY_ENVELOPE_DOMAIN)
        clear_opened_settings_cache()
    assert text is not None and mandate_block("Ship weekly.") in text
    # The role's window is the default, read in the same principal-scoped read.
    assert window == 250_000
    assert cipher.decrypt_principals
    assert set(cipher.decrypt_principals) == {DEFAULT_WORKSPACE_ID}


# Last in the file: locally, a server lifespan in a test can stall later thread hand-offs.
@pytest.mark.asyncio
@pytest.mark.parametrize(
    "server", ["no-factory", "flag-off", "factory", "allowlisted-owner", "factory-empty-lead"]
)
async def test_the_server_registers_the_provider_for_its_lifetime(
    runtime_init: None,
    db_uri: str,
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    server: str,
) -> None:
    async def no_memory(*_args: object, workspace: object = None) -> str:
        return ""

    monkeypatch.setattr("omnigent.runner.native.orchestration.memory_startup_guidance", no_memory)
    monkeypatch.setattr(runner_instructions, "_latest", {})
    monkeypatch.setattr(runner_instructions, "_latest_update", {})
    monkeypatch.setattr(runner_instructions, "_latest_sdk", {})
    monkeypatch.setattr(runner_instructions, "_notice_servers", set())
    owner_id = "pilot@example.com" if server == "allowlisted-owner" else None
    conversation = _reviewer_session(db_uri, owner_id=owner_id)
    ordinary = conversation
    empty_lead = server == "factory-empty-lead"
    dispatch = "Report what you did instead of asking whether you should assign or start it."
    if empty_lead:
        # Blank owner settings must not hide dispatch guidance or give it to ordinary roles.
        SqlAlchemyFactorySettingsStore(db_uri).update(
            conversation.project_id, actor_user_id=owner_id, changes={"mandate": None}
        )
        conversation = replace(
            conversation,
            id="conv_lead_instr",
            labels={PROJECT_IDENTITY_LABEL_KEY: LEAD_IDENTITY_UUID},
        )
    if server == "no-factory":
        app = _app_without_factory(db_uri, tmp_path)
    else:
        app = _app(
            db_uri, tmp_path, "factory" if server in {"factory", "factory-empty-lead"} else ""
        )
        if server == "allowlisted-owner":
            app.state.feature_flags = _AllowlistFlags()
            assert not app.state.factory_enabled_for(None)
    assert not session_instructions.has_session_instructions_providers()
    unregistered = await _init_body(conversation, monkeypatch)
    enabled = server in {"factory", "allowlisted-owner", "factory-empty-lead"}

    async with app.router.lifespan_context(app):
        registered = list(session_instructions._providers)
        with recorded_statements(db_uri) as statements:
            body = await _init_body(conversation, monkeypatch)
        # Role sessions also get the shared memory index, with no entries here.
        index = memory_index([]) if enabled else ""
        if empty_lead:
            ordinary_body = await _init_body(ordinary, monkeypatch)
            ordinary_text = json.loads(ordinary_body)[SESSION_INIT_PAYLOAD_KEY][
                "session_instructions"
            ]
            assert ordinary_text == "\n\n".join(
                (
                    UNTRUSTED_INPUT_NOTICE,
                    identity_block("Reviewer", "Review every PR."),
                    index,
                    TICKET_WORK_INSTRUCTIONS,
                    DEFAULT_HELPERS,
                )
            )
            assert dispatch not in " ".join(ordinary_text.split())
    assert not session_instructions.has_session_instructions_providers()

    # Every server registers the fork provider, which skips this non-fork session.
    assert sum(isinstance(p, ForkEnvironmentInstructionsProvider) for p in registered) == 1
    factory_providers = [p for p in registered if isinstance(p, FactoryInstructionsProvider)]
    if server == "no-factory":
        assert app.state.factory is None and factory_providers == []
    else:
        [provider] = factory_providers
        assert provider._runtime is app.state.factory
    envelope = json.loads(body)[SESSION_INIT_PAYLOAD_KEY]
    text = envelope.pop("session_instructions", None)
    update_text = envelope.pop("session_update_instructions", None)
    sdk_text = envelope.pop("sdk_session_instructions", None)
    # Only the Lead's session of an active project is offered its setup skill.
    assert envelope.pop("session_skills", None) == (["setup-project"] if empty_lead else [])
    unregistered_envelope = json.loads(unregistered)[SESSION_INIT_PAYLOAD_KEY]
    # The window comes from the same Factory read; only a Factory identity session gets it.
    window = envelope["snapshot"]["labels"].pop(AUTO_COMPACT_WINDOW_LABEL_KEY, None)
    unregistered_labels = unregistered_envelope["snapshot"]["labels"]
    assert unregistered_labels.pop(AUTO_COMPACT_WINDOW_LABEL_KEY, None) is None
    assert window == (
        "250000" if server in {"factory", "allowlisted-owner", "factory-empty-lead"} else None
    )
    assert envelope == unregistered_envelope
    expected = "\n\n".join(
        (
            UNTRUSTED_INPUT_NOTICE,
            mandate_block("Ship weekly."),
            identity_block("Reviewer", "Review every PR."),
            index,
            TICKET_WORK_INSTRUCTIONS,
            DEFAULT_HELPERS,
        )
    )
    if empty_lead:
        expected = "\n\n".join(
            (
                UNTRUSTED_INPUT_NOTICE,
                identity_block("Lead", ""),
                index,
                LEAD_SKILL,
                CONNECTION_DELIVERY_AUTHORITY,
                DEFAULT_HELPERS,
            )
        )
        assert dispatch in " ".join(text.split())
    assert text == (expected if enabled else "")
    # Without a checkpoint, both texts match, so no separate update field is needed.
    assert update_text is None
    # claude-sdk gets the same Factory text; with Factory off the init leaves the part out.
    assert sdk_text == (expected if enabled else None)
    if server == "flag-off":
        # No Factory or project table is read, and no Factory store is even opened.
        tables = (*FACTORY_TABLES, "beta_factory", "projects")
        assert not [s for s in statements if any(table in s for table in tables)]
        assert app.state.factory._stores == {}

    # The runner keeps the text from each init. A Factory session's earlier text is
    # replaced, or cleared with the flag off, so that launch matches a provider-less one.
    runner_instructions.remember_session_instructions(conversation.id, "Earlier text.")
    parsed = parse_runner_session_init_envelope(json.loads(body))
    assert parsed is not None
    runner_instructions.remember_session_instructions(
        conversation.id, parsed.session_instructions, parsed.session_update_instructions
    )
    runner_instructions.remember_notice_server(
        conversation.id, parsed.accepts_project_instruction_notice
    )
    launch = await _launch_text(conversation.id)
    provider_less = await _launch_text("conv_never_initialized")
    noted = with_update_channel_note(
        expected, str(runner_instructions.session_instructions_nonce(conversation.id))
    )
    assert launch == (f"{provider_less}\n\n{noted}" if enabled else provider_less)
    runner_instructions.remember_sdk_session_instructions(
        conversation.id, "Earlier text.", session_instructions="Earlier text."
    )
    runner_instructions.remember_sdk_session_instructions(
        conversation.id,
        parsed.sdk_session_instructions,
        session_instructions=parsed.session_instructions,
    )
    sdk_launch = runner_instructions.claude_sdk_session_instructions("claude-sdk", conversation.id)
    assert sdk_launch == ((expected,) if enabled else ())


async def test_the_factory_provider_reads_the_spaces_gate_at_each_use(
    runtime_init: None, db_uri: str, tmp_path: Path
) -> None:
    app = _app(db_uri, tmp_path, "factory")
    async with app.router.lifespan_context(app):
        [provider] = [
            p
            for p in session_instructions._providers
            if isinstance(p, FactoryInstructionsProvider)
        ]
        app.state.spaces_available = lambda: True
        assert provider._spaces_on() is True
        app.state.spaces_available = lambda: False
        assert provider._spaces_on() is False


@pytest.mark.asyncio
@pytest.mark.parametrize("path", ["initializer", "fallback", "create"])
@pytest.mark.parametrize("stored_window", [None, "250000"])
async def test_every_role_launch_posts_the_window_it_resolves_now(
    runtime_init: None,
    db_uri: str,
    tmp_path: Path,
    path: str,
    stored_window: str | None,
) -> None:
    """A role whose override changed after its session started launches with the current window."""
    conversation = _reviewer_session(db_uri)
    identity_id = conversation.labels[PROJECT_IDENTITY_LABEL_KEY]
    SqlAlchemyProjectIdentityStore(db_uri).update_identity(
        conversation.project_id,
        identity_id,
        actor_user_id=None,
        session_overrides={"auto_compact_window": 120_000},
    )
    labels = dict(conversation.labels)
    if stored_window is not None:
        labels[AUTO_COMPACT_WINDOW_LABEL_KEY] = stored_window
    conversation = replace(conversation, labels=labels)
    app = _app(db_uri, tmp_path, "factory")
    client = _Client()
    client.release.set()
    initializer = RunnerSessionInitializer(  # type: ignore[arg-type]
        _Registry(), server_version="test", agent_store=_Agents(conversation.agent_id)
    )
    async with app.router.lifespan_context(app):
        if path == "initializer":
            await initializer.initialize(conversation, client, timeout=1)  # type: ignore[arg-type]
        elif path == "fallback":
            await _ensure_runner_session_initialized(
                conversation.id,
                conversation,
                client,
                None,
                initializer=None,  # type: ignore[arg-type]
            )
        else:
            # The create route sends its own body, which is recorded before a later init.
            body = await session_init_payload_with_window(
                build_runner_session_init_payload(
                    conversation, server_version="test", suppress_recovery_turn=True
                ),
                conversation,
            )
            send = asyncio.create_task(
                initializer.record(
                    conversation,  # type: ignore[arg-type]
                    client,  # type: ignore[arg-type]
                    client.post("/v1/sessions", json=body, timeout=10.0),
                )
            )
            await asyncio.sleep(0)
            await initializer.initialize(conversation, client, timeout=1)  # type: ignore[arg-type]
            await send
    [posted] = client.calls
    assert posted["session_init"]["snapshot"]["labels"][AUTO_COMPACT_WINDOW_LABEL_KEY] == "120000"


@pytest.mark.asyncio
async def test_a_terminal_ensure_resolves_the_window_after_an_override_change(
    runtime_init: None, db_uri: str, tmp_path: Path
) -> None:
    """A recreated terminal's window is the role's current override, read by the same provider."""
    conversation = _reviewer_session(db_uri)
    SqlAlchemyProjectIdentityStore(db_uri).update_identity(
        conversation.project_id,
        conversation.labels[PROJECT_IDENTITY_LABEL_KEY],
        actor_user_id=None,
        session_overrides={"auto_compact_window": 120_000},
    )
    app = _app(db_uri, tmp_path, "factory")
    async with app.router.lifespan_context(app):
        launch = await session_instructions.session_init_launch_window(conversation)
        assert launch.auto_compact_window == 120_000


@pytest.mark.asyncio
@pytest.mark.parametrize("failing_read", ["project", "router"])
async def test_a_failed_late_read_keeps_the_stored_window(
    runtime_init: None,
    db_uri: str,
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    caplog: pytest.LogCaptureFixture,
    failing_read: str,
) -> None:
    """A database error in the provider's read leaves the stored window in place.

    The project read runs first, before the window resolves, and the router lookup runs
    after it, so both must keep the launch unread rather than disabled.
    """
    from sqlalchemy.exc import OperationalError

    from omnigent.server.session_instructions import session_init_payload_with_window

    conversation = _reviewer_session(db_uri)
    identity_id = conversation.labels[PROJECT_IDENTITY_LABEL_KEY]
    SqlAlchemyProjectIdentityStore(db_uri).update_identity(
        conversation.project_id,
        identity_id,
        actor_user_id=None,
        session_overrides={"auto_compact_window": 120_000},
    )
    conversation = replace(
        conversation, labels={**conversation.labels, AUTO_COMPACT_WINDOW_LABEL_KEY: "90000"}
    )
    app = _app(db_uri, tmp_path, "factory")

    def database_gone(*_args: object) -> None:
        raise OperationalError("SELECT 1", {}, Exception("database is gone"))

    async with app.router.lifespan_context(app):
        if failing_read == "project":
            monkeypatch.setattr("omnigent.factory.runtime._ProjectReader.get", database_gone)
        else:
            # The read after the window resolves: a non-Lead role's router lookup.
            monkeypatch.setattr("omnigent.factory.identities.router_identity", database_gone)
        caplog.set_level(logging.WARNING)
        payload = build_runner_session_init_payload(conversation, server_version="test")
        body = await session_init_payload_with_window(payload, conversation)
    labels = body[SESSION_INIT_PAYLOAD_KEY]["snapshot"]["labels"]
    assert labels[AUTO_COMPACT_WINDOW_LABEL_KEY] == "90000"
    assert any("failed" in record.getMessage() for record in caplog.records)


@pytest.mark.asyncio
async def test_switching_factory_off_clears_the_persisted_window_on_restart(
    runtime_init: None, db_uri: str, tmp_path: Path
) -> None:
    """A role with a window persisted while Factory was on launches with none once it is off."""
    conversation = _reviewer_session(db_uri)
    conversation = replace(
        conversation, labels={**conversation.labels, AUTO_COMPACT_WINDOW_LABEL_KEY: "120000"}
    )
    SqlAlchemyFactorySettingsStore(db_uri).update(
        conversation.project_id, actor_user_id=None, changes={"enabled": False}
    )
    app = _app(db_uri, tmp_path, "factory")
    async with app.router.lifespan_context(app):
        payload = build_runner_session_init_payload(conversation, server_version="test")
        body = await session_init_payload_with_window(payload, conversation)
    assert (
        AUTO_COMPACT_WINDOW_LABEL_KEY not in body[SESSION_INIT_PAYLOAD_KEY]["snapshot"]["labels"]
    )


@pytest.mark.asyncio
async def test_a_deployment_with_factory_off_strips_the_persisted_window(
    runtime_init: None, db_uri: str, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """With the deployment's Factory off, no provider reads it, and the window is stripped."""
    conversation = replace(
        _reviewer_session(db_uri),
        labels={**_reviewer_session(db_uri).labels, AUTO_COMPACT_WINDOW_LABEL_KEY: "120000"},
    )
    app = _app(db_uri, tmp_path, "factory")
    async with app.router.lifespan_context(app):
        monkeypatch.setattr(app.state.factory, "_may_be_enabled", lambda: False)
        payload = build_runner_session_init_payload(conversation, server_version="test")
        body = await session_init_payload_with_window(payload, conversation)
    assert (
        AUTO_COMPACT_WINDOW_LABEL_KEY not in body[SESSION_INIT_PAYLOAD_KEY]["snapshot"]["labels"]
    )
