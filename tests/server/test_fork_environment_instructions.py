"""A fork bound to another host or workspace is told its source's local files stayed behind."""

from __future__ import annotations

import dataclasses
import json
import uuid
from pathlib import Path

import pytest

from omnigent.entities import Conversation
from omnigent.runner import session_instructions as runner_instructions
from omnigent.runner.session_init_protocol import (
    SESSION_INIT_PAYLOAD_KEY,
    parse_runner_session_init_envelope,
)
from omnigent.server import session_instructions
from omnigent.server.fork_environment_instructions import (
    FORK_ENVIRONMENT_INSTRUCTIONS,
    ForkEnvironmentInstructionsProvider,
)
from omnigent.stores.conversation_store import (
    FORK_SOURCE_LABEL_KEY,
    SIDE_CHAT_LABEL_KEY,
    SIDE_CHAT_SOURCE_LABEL_KEY,
)
from omnigent.stores.conversation_store.sqlalchemy_store import SqlAlchemyConversationStore
from omnigent.stores.host_store import HostStore
from tests.server.test_factory_instructions import _app_without_factory, _init_body, _launch_text


def _hosts(db_uri: str) -> dict[str, str]:
    """Register the source's host and a second host, keyed by role."""
    hosts = HostStore(db_uri)
    ids = {role: uuid.uuid4().hex for role in ("source", "other")}
    for role, host_id in ids.items():
        hosts.upsert_on_connect(host_id, f"{role}-host", "owner@example.com")
    return ids


def _fork(
    db_uri: str,
    *,
    fork_host: str | None,
    fork_workspace: str | None,
    source_workspace: str = "/work/repo",
) -> Conversation:
    """Fork a source bound to the ``source`` host, then bind the fork to *fork_host*'s role."""
    store = SqlAlchemyConversationStore(db_uri)
    hosts = _hosts(db_uri)
    source = store.create_conversation(host_id=hosts["source"], workspace=source_workspace)
    fork = store.fork_conversation(source.id)
    assert fork.labels.get(FORK_SOURCE_LABEL_KEY) == source.id
    if fork_host is not None:
        fork = store.set_host_id(fork.id, hosts[fork_host], workspace=fork_workspace)
    return fork


@pytest.mark.parametrize(
    ("fork_host", "fork_workspace", "told"),
    [
        pytest.param("other", "/work/repo", True, id="new-host-same-path"),
        pytest.param("source", "/work/repo-worktree", True, id="same-host-new-directory"),
        pytest.param("source", "/work/repo/", False, id="same-host-same-directory"),
        pytest.param(None, None, False, id="not-yet-bound"),
    ],
)
def test_the_guidance_follows_the_fork_s_environment(
    db_uri: str, fork_host: str | None, fork_workspace: str | None, told: bool
) -> None:
    fork = _fork(db_uri, fork_host=fork_host, fork_workspace=fork_workspace)
    provider = ForkEnvironmentInstructionsProvider(SqlAlchemyConversationStore(db_uri))

    assert provider.applies(fork)
    assert provider.current_instructions(fork) == (FORK_ENVIRONMENT_INSTRUCTIONS if told else None)


class _UnreadStore:
    """A conversation store that fails if the provider reads it."""

    def __getattr__(self, name: str) -> object:
        raise AssertionError(f"a session that isn't a fork read the store: {name}")


def test_sessions_that_are_not_forks_are_not_read() -> None:
    session = Conversation(
        id="conv_plain",
        created_at=1,
        updated_at=1,
        root_conversation_id="conv_plain",
        host_id="host_plain",
        workspace="/work/repo",
    )
    provider = ForkEnvironmentInstructionsProvider(_UnreadStore())  # type: ignore[arg-type]

    assert not provider.applies(session)
    assert provider.current_instructions(session) is None


class _RecordingStore(SqlAlchemyConversationStore):
    """Record the label projection of each conversation lookup."""

    def __init__(self, db_uri: str) -> None:
        super().__init__(db_uri)
        self.label_keys: list[tuple[str, ...] | None] = []

    def get_conversation(
        self, conversation_id: str, *, label_keys: tuple[str, ...] | None = None
    ) -> Conversation | None:
        self.label_keys.append(label_keys)
        return super().get_conversation(conversation_id, label_keys=label_keys)


@pytest.mark.parametrize(
    ("fork_host", "fork_workspace", "told"),
    [
        pytest.param("other", "/work/repo", True, id="new-host"),
        pytest.param("source", "/work/repo-worktree", True, id="same-host-new-directory"),
        pytest.param("source", "/work/repo", False, id="same-host-same-directory"),
    ],
)
def test_a_side_chat_source_uses_its_host_session_s_environment(
    db_uri: str, fork_host: str, fork_workspace: str, told: bool
) -> None:
    """A side-chat source has no host or workspace of its own; it inherits its host session's."""
    store = _RecordingStore(db_uri)
    hosts = _hosts(db_uri)
    host_session = store.create_conversation(
        host_id=hosts["source"], workspace="/work/repo", runner_id="runner_source"
    )
    side_chat = store.create_conversation(
        runner_id="runner_source",
        labels={SIDE_CHAT_LABEL_KEY: "1", SIDE_CHAT_SOURCE_LABEL_KEY: host_session.id},
    )
    fork = Conversation(
        id=(fork_id := uuid.uuid4().hex),
        created_at=1,
        updated_at=1,
        root_conversation_id=fork_id,
        host_id=hosts[fork_host],
        workspace=fork_workspace,
        labels={FORK_SOURCE_LABEL_KEY: side_chat.id},
    )
    provider = ForkEnvironmentInstructionsProvider(store)

    assert provider.current_instructions(fork) == (FORK_ENVIRONMENT_INSTRUCTIONS if told else None)
    # The source and its host session are read, each with only the routing labels.
    assert store.label_keys == [(SIDE_CHAT_LABEL_KEY, SIDE_CHAT_SOURCE_LABEL_KEY)] * 2


def test_a_fork_whose_source_is_gone_is_not_told(db_uri: str) -> None:
    fork = Conversation(
        id=(fork_id := uuid.uuid4().hex),
        created_at=1,
        updated_at=1,
        root_conversation_id=fork_id,
        host_id=_hosts(db_uri)["other"],
        workspace="/work/repo",
        labels={FORK_SOURCE_LABEL_KEY: uuid.uuid4().hex},
    )
    provider = ForkEnvironmentInstructionsProvider(SqlAlchemyConversationStore(db_uri))

    assert provider.current_instructions(fork) is None


def test_a_side_chat_on_its_source_s_runner_is_not_told(db_uri: str) -> None:
    store = SqlAlchemyConversationStore(db_uri)
    source = store.create_conversation(host_id=_hosts(db_uri)["source"], workspace="/work/repo")
    # A side chat has no host of its own; it routes through its source.
    side_chat = Conversation(
        id=(side_chat_id := uuid.uuid4().hex),
        created_at=1,
        updated_at=1,
        root_conversation_id=side_chat_id,
        labels={
            FORK_SOURCE_LABEL_KEY: source.id,
            SIDE_CHAT_LABEL_KEY: "1",
            SIDE_CHAT_SOURCE_LABEL_KEY: source.id,
        },
    )

    assert ForkEnvironmentInstructionsProvider(store).current_instructions(side_chat) is None


# Last in the file: locally, a server lifespan in a test can stall later thread hand-offs.
@pytest.mark.asyncio
async def test_the_server_sends_the_guidance_to_a_fork_s_native_launch(
    runtime_init: None, db_uri: str, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    async def no_memory(*_args: object, workspace: object = None) -> str:
        return ""

    monkeypatch.setattr("omnigent.runner.native.orchestration.memory_startup_guidance", no_memory)
    monkeypatch.setattr(runner_instructions, "_latest", {})
    monkeypatch.setattr(runner_instructions, "_latest_update", {})
    # The initializer needs the agent and runner a bound session has.
    moved, in_place = (
        dataclasses.replace(
            _fork(db_uri, fork_host=host, fork_workspace="/work/repo"),
            agent_id="agent_fork",
            runner_id="runner_fork",
        )
        for host in ("other", "source")
    )
    app = _app_without_factory(db_uri, tmp_path)

    async with app.router.lifespan_context(app):
        moved_body = await _init_body(moved, monkeypatch)
        in_place_body = await _init_body(in_place, monkeypatch)
    assert not session_instructions.has_session_instructions_providers()

    envelope = json.loads(moved_body)[SESSION_INIT_PAYLOAD_KEY]
    assert envelope["session_instructions"] == FORK_ENVIRONMENT_INSTRUCTIONS
    # The note is for native launches; claude-sdk adds only the part sent for it.
    assert "sdk_session_instructions" not in envelope
    assert json.loads(in_place_body)[SESSION_INIT_PAYLOAD_KEY]["session_instructions"] == ""

    # The runner adds the text it was sent to each native launch of the fork.
    for conversation, body in ((moved, moved_body), (in_place, in_place_body)):
        parsed = parse_runner_session_init_envelope(json.loads(body))
        assert parsed is not None
        runner_instructions.remember_session_instructions(
            conversation.id, parsed.session_instructions
        )
    provider_less = await _launch_text("conv_never_initialized")
    assert await _launch_text(moved.id) == f"{provider_less}\n\n{FORK_ENVIRONMENT_INSTRUCTIONS}"
    assert await _launch_text(in_place.id) == provider_less
