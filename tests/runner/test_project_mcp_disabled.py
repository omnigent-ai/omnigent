"""Runner launches take each session's project MCP disables from its own carrier."""

from __future__ import annotations

import json

import httpx
import pytest

from omnigent.mcp_disabled_servers import (
    MCP_PROJECT_DISABLED_ENV_VAR,
    ServerKey,
    project_entries_from_env,
)
from omnigent.runner.native.orchestration import (
    _codex_native_launch_config,
    _load_claude_launch_metadata,
    fetch_session_mcp_project_disabled,
)
from omnigent.runner.project_mcp_disabled import with_project_mcp_disabled_spawn_env
from omnigent.runner.session_init_protocol import parse_runner_session_init_envelope

BROWSER = {"harness": "claude", "server": "browser"}
TICKETS = {"harness": "codex", "server": "tickets"}


class _Server:
    """A session endpoint whose project disables the test edits between launches."""

    def __init__(self, disabled: dict[str, list[dict[str, str]] | None]) -> None:
        self.disabled = disabled
        self.requests: list[httpx.Request] = []

    def client(self) -> httpx.AsyncClient:
        def handle(request: httpx.Request) -> httpx.Response:
            self.requests.append(request)
            session_id = request.url.path.rsplit("/", 1)[-1]
            body: dict[str, object] = {"id": session_id, "workspace": "/tmp/repo", "labels": {}}
            entries = self.disabled.get(session_id)
            if entries is not None and request.url.params.get("include_mcp_project_disabled"):
                body["mcp_project_disabled"] = entries
            return httpx.Response(200, json=body)

        return httpx.AsyncClient(base_url="http://server", transport=httpx.MockTransport(handle))


def _envelope(session_id: str, disabled: list[dict[str, str]] | None):  # type: ignore[no-untyped-def]
    snapshot: dict[str, object] = {"created_at": 1, "updated_at": 1}
    if disabled is not None:
        snapshot["mcp_project_disabled"] = disabled
    envelope = parse_runner_session_init_envelope(
        {
            "session_init": {
                "protocol_version": 2,
                "server_version": "test",
                "session_id": session_id,
                "agent_id": "agent",
                "snapshot": snapshot,
            }
        }
    )
    assert envelope is not None
    return envelope


async def test_terminal_recreation_reads_the_current_list() -> None:
    server = _Server({"conv_1": [BROWSER]})
    async with server.client() as client:
        first = await _load_claude_launch_metadata(
            server_client=client, session_id="conv_1", session_init=None
        )
        # Edit the project, then recreate only the terminal.
        server.disabled["conv_1"] = [BROWSER, {"harness": "claude", "server": "github"}]
        second = await _load_claude_launch_metadata(
            server_client=client, session_id="conv_1", session_init=None
        )
        # Unfiling clears it on the next launch.
        server.disabled["conv_1"] = []
        third = await _load_claude_launch_metadata(
            server_client=client, session_id="conv_1", session_init=None
        )
    assert first.mcp_project_disabled == (ServerKey("claude", "browser"),)
    assert second.mcp_project_disabled == (
        ServerKey("claude", "browser"),
        ServerKey("claude", "github"),
    )
    assert third.mcp_project_disabled == ()


async def test_first_start_uses_the_init_snapshot_without_a_read() -> None:
    server = _Server({"conv_1": [{"harness": "claude", "server": "stale"}]})
    async with server.client() as client:
        metadata = await _load_claude_launch_metadata(
            server_client=client, session_id="conv_1", session_init=_envelope("conv_1", [BROWSER])
        )
    assert metadata.mcp_project_disabled == (ServerKey("claude", "browser"),)
    assert server.requests == []


async def test_codex_launch_config_carries_the_list(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("RUNNER_SERVER_URL", "http://127.0.0.1:8123")
    server = _Server({"conv_1": [TICKETS]})
    async with server.client() as client:
        fetched = await _codex_native_launch_config(session_id="conv_1", server_client=client)
    assert fetched.mcp_project_disabled == (ServerKey("codex", "tickets"),)


async def test_two_sessions_on_one_runner_get_their_own_lists() -> None:
    server = _Server({"parent": [BROWSER], "child": [TICKETS]})
    async with server.client() as client:
        parent = await with_project_mcp_disabled_spawn_env(
            None,
            harness="claude-sdk",
            session_id="parent",
            envelope=None,
            server_carries=None,
            server_client=client,
        )
        child = await with_project_mcp_disabled_spawn_env(
            {"HARNESS_CODEX_MODEL": "model"},
            harness="codex",
            session_id="child",
            envelope=None,
            server_carries=None,
            server_client=client,
        )
    assert parent is not None and child is not None
    assert project_entries_from_env(parent) == (ServerKey("claude", "browser"),)
    assert project_entries_from_env(child) == (ServerKey("codex", "tickets"),)
    assert child["HARNESS_CODEX_MODEL"] == "model"


async def test_respawn_after_idle_reap_reads_the_current_list() -> None:
    server = _Server({"conv_1": [BROWSER]})
    async with server.client() as client:
        # The init envelope has expired and the project changed since.
        server.disabled["conv_1"] = [{"harness": "claude", "server": "github"}]
        respawn = await with_project_mcp_disabled_spawn_env(
            {"KEEP": "1"},
            harness="claude-sdk",
            session_id="conv_1",
            envelope=None,
            server_carries=True,
            server_client=client,
        )
    assert respawn is not None
    assert respawn["KEEP"] == "1"
    assert project_entries_from_env(respawn) == (ServerKey("claude", "github"),)


async def test_spawn_reads_nothing_when_the_server_applies_no_project_disables() -> None:
    server = _Server({"conv_1": [BROWSER]})
    async with server.client() as client:
        # The session's last init envelope had no list: gate off or an older server.
        spawn_env = await with_project_mcp_disabled_spawn_env(
            {"KEEP": "1"},
            harness="codex",
            session_id="conv_1",
            envelope=None,
            server_carries=False,
            server_client=client,
        )
    assert spawn_env == {"KEEP": "1"}
    assert server.requests == []


async def test_spawn_prefers_a_fresh_envelope_and_skips_other_harnesses() -> None:
    server = _Server({"conv_1": [{"harness": "claude", "server": "stale"}]})
    async with server.client() as client:
        from_envelope = await with_project_mcp_disabled_spawn_env(
            None,
            harness="claude-sdk",
            session_id="conv_1",
            server_carries=True,
            envelope=_envelope("conv_1", [BROWSER]),
            server_client=client,
        )
        # An envelope from a server that sent no list means none, without a read.
        absent = await with_project_mcp_disabled_spawn_env(
            None,
            harness="codex",
            session_id="conv_1",
            server_carries=True,
            envelope=_envelope("conv_1", None),
            server_client=client,
        )
        other = await with_project_mcp_disabled_spawn_env(
            None,
            harness="openai-agents",
            session_id="conv_1",
            envelope=None,
            server_carries=None,
            server_client=client,
        )
    assert from_envelope is not None and absent is not None
    assert json.loads(from_envelope[MCP_PROJECT_DISABLED_ENV_VAR]) == [BROWSER]
    assert json.loads(absent[MCP_PROJECT_DISABLED_ENV_VAR]) == []
    assert other is None
    assert server.requests == []


@pytest.mark.parametrize(
    "response",
    [
        httpx.Response(503),
        httpx.Response(200, text="not json"),
        httpx.Response(200, json={"id": "conv_1"}),
    ],
)
async def test_fetch_fails_open(response: httpx.Response) -> None:
    def handle(request: httpx.Request) -> httpx.Response:
        assert request.url.params["include_mcp_project_disabled"] == "true"
        return response

    async with httpx.AsyncClient(
        base_url="http://server", transport=httpx.MockTransport(handle)
    ) as client:
        assert await fetch_session_mcp_project_disabled(client, "conv_1") == ()
    assert await fetch_session_mcp_project_disabled(None, "conv_1") == ()


async def test_runner_completes_every_harness_spawn_env() -> None:
    from omnigent.runner.app import create_runner_app

    class _Manager:
        """Records the hooks the runner registers; spawns nothing."""

        spawn_env_hook = None

        def set_respawn_hook(self, hook: object) -> None:
            del hook

        def set_spawn_env_hook(self, hook: object) -> None:
            self.spawn_env_hook = hook

    server = _Server({"conv_1": [BROWSER]})
    manager = _Manager()
    async with server.client() as client:
        create_runner_app(process_manager=manager, server_client=client)  # type: ignore[arg-type]
        assert manager.spawn_env_hook is not None
        # Session init and turns spawn through get_client, which calls this hook.
        env = await manager.spawn_env_hook("conv_1", "claude-sdk", {"BASE": "1"})
    assert env["BASE"] == "1"
    assert project_entries_from_env(env) == (ServerKey("claude", "browser"),)
