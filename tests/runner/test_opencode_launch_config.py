"""The runner writes the per-session v2 opencode.json before booting ``opencode serve``."""

from __future__ import annotations

import json
import logging
import sqlite3
from functools import partial
from pathlib import Path
from typing import Any
from unittest.mock import AsyncMock, Mock

import pytest

import omnigent.harnesses.opencode_native.app_server as app_server
import omnigent.harnesses.opencode_native.bridge as bridge
import omnigent.harnesses.opencode_native.provider as provider
import omnigent.onboarding.opencode_auth as opencode_auth
import omnigent.runner._entry as runner_entry
import omnigent.runner.native.orchestration as orchestration
from omnigent.entities.session_resources import SessionResourceView
from omnigent.harnesses.opencode_native.client import OpenCodeClientError, OpenCodeSession
from omnigent.runner.resource_registry import SessionResourceRegistry
from omnigent.spec import AgentSpec, MCPServerConfig
from omnigent.spec.parser import parse
from tests._helpers.file_access import record_file_access
from tests.opencode_v2_fixtures import write_credential_db


class _StopBeforeBoot(Exception):
    pass


class _FakeServer:
    def __init__(self, **kwargs: Any) -> None:
        self.kwargs = kwargs

    async def start(self) -> None:
        raise _StopBeforeBoot


class _FakeOpenCodeClient:
    """Model the credential state of a fresh OpenCode server."""

    def __init__(self) -> None:
        """Start with no connections or injected failures."""
        self.events: list[str] = []
        self.credentials: dict[str, str] = {}
        self.list_fails = False
        self.rejected_keys: set[str] = set()
        self.aclosed = False
        self.sessions: dict[str, OpenCodeSession] = {}

    async def get_session(self, session_id: str) -> OpenCodeSession | None:
        """Return a session the server still has."""
        return self.sessions.get(session_id)

    async def list_integrations(self) -> list[dict[str, object]]:
        """Load the integrations before the first connection attempt."""
        self.events.append("list")
        if self.list_fails:
            raise OpenCodeClientError("list failed", status_code=503)
        return [
            {"id": provider_id, "connections": [{"type": "credential"}]}
            for provider_id in self.credentials
        ]

    async def connect_provider_key(self, provider_id: str, api_key: str, **kwargs: Any) -> bool:
        """Save a key only when OpenCode accepts it."""
        self.events.append(provider_id)
        if api_key in self.rejected_keys:
            raise OpenCodeClientError("connection failed", status_code=400)
        self.credentials[provider_id] = api_key
        return True

    async def create_session(self, **kwargs: Any) -> OpenCodeSession:
        """Return a session that the runner can persist."""
        self.events.append("create")
        return OpenCodeSession(id="ses_launch")

    async def aclose(self) -> None:
        """Record the end of the client session."""
        self.aclosed = True


class _FakeStartedServer:
    """A fake server whose ``start()`` succeeds so the launch reaches ``client()``."""

    base_url = "http://127.0.0.1:4096"
    auth_secret = "secret"
    opencode_path = "opencode"
    process = None

    def __init__(
        self, *, bridge_dir: Path, client: _FakeOpenCodeClient | None = None, **kwargs: Any
    ) -> None:
        """Use the same isolated directories as the runner."""
        self.xdg_data_home = bridge.xdg_data_home_for_bridge_dir(bridge_dir)
        self.xdg_config_home = bridge.xdg_config_home_for_bridge_dir(bridge_dir)
        self.xdg_state_home = bridge.xdg_state_home_for_bridge_dir(bridge_dir)
        self.closed = False
        self._client = client or _FakeOpenCodeClient()

    async def start(self) -> None:
        return None

    def client(self) -> _FakeOpenCodeClient:
        return self._client

    async def close(self) -> None:
        self.closed = True


@pytest.fixture
def launch_env(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> Path:
    """Isolate user credentials and return the test user's auth.json path."""
    monkeypatch.setattr(bridge, "_BRIDGE_ROOT", tmp_path / "bridges")
    monkeypatch.setenv("XDG_CONFIG_HOME", str(tmp_path / "no-user-config"))
    monkeypatch.setenv("RUNNER_SERVER_URL", "http://omnigent.test")
    monkeypatch.setenv("XDG_DATA_HOME", str(tmp_path / "user-data"))
    monkeypatch.delenv("OPENCODE_DB", raising=False)
    for _provider_id, _label, var in opencode_auth._ENV_PROVIDER_VARS:
        monkeypatch.delenv(var, raising=False)
    opencode_auth.opencode_data_dir().mkdir(parents=True)
    monkeypatch.setenv("OMNIGENT_CONFIG_HOME", str(tmp_path / "omnigent-config"))
    monkeypatch.setattr(provider, "resolve_bound_opencode_gateway", lambda **k: None)
    monkeypatch.setattr(provider, "resolve_databricks_gateway", lambda *a, **k: None)
    monkeypatch.setattr(provider, "managed_connect_opencode_config", lambda *a: None)
    monkeypatch.setattr(runner_entry, "_make_auth_token_factory", lambda *a, **k: None)
    monkeypatch.setattr(app_server, "OpenCodeNativeServer", _FakeServer)

    config = orchestration._OpenCodeNativeLaunchConfig(
        workspace=tmp_path,
        policy_server_url="http://omnigent.test",
        terminal_launch_args=[],
        model_override="anthropic/claude-sonnet-4-5",
        external_session_id=None,
        fork_carry_history=False,
    )
    monkeypatch.setattr(
        orchestration, "_opencode_native_launch_config", AsyncMock(return_value=config)
    )
    return opencode_auth.opencode_auth_path()


async def _launch_until_boot(*, client_surface: str | None = None, **kwargs: Any) -> Path:
    resource_registry = SessionResourceRegistry()
    resource_registry.set_client_surface("conv_launch", client_surface)
    with pytest.raises(_StopBeforeBoot):
        await orchestration._auto_create_opencode_terminal(
            "conv_launch", resource_registry, lambda *a: None, **kwargs
        )
    return bridge.bridge_dir_for_bridge_id("conv_launch")


async def test_launch_writes_v2_config_with_ask_all_permissions(
    launch_env: Path,
) -> None:
    launch_env.write_text('{"anthropic": {"type": "api", "key": "saved"}}', encoding="utf-8")
    bridge_dir = await _launch_until_boot(
        server_client=object(),
        ensure_comment_relay=AsyncMock(),
        agent_spec=AgentSpec(spec_version=1, name="rules", instructions="Agent rules."),
    )
    xdg = bridge_dir / "xdg-config"
    written = json.loads((xdg / "opencode" / "opencode.json").read_text(encoding="utf-8"))
    assert written["permissions"] == [{"action": "*", "resource": "*", "effect": "ask"}]
    assert written["mcp"]["servers"]["omnigent"]["codemode"] is False
    assert written["plugins"] == [str(bridge_dir / "omnigent-policy")]
    assert written["instructions"] == [str(xdg / "opencode" / "AGENTS.md")]
    agents_md = (xdg / "opencode" / "AGENTS.md").read_text(encoding="utf-8")
    # Author text first, then the framework-owned instructions.
    assert agents_md.startswith("Agent rules.")
    assert "Embedded browser: the browser_navigate" in agents_md
    assert written["model"] == "anthropic/claude-sonnet-4-5"
    assert not {"provider", "permission", "plugin"} & set(written)
    assert bridge.seeded_provider_ids(bridge_dir) == {"anthropic"}


@pytest.mark.parametrize("declared_server", [False, True], ids=["minimal", "declared-tool"])
async def test_launch_scopes_mcp_to_agent_and_omnigent_relay(
    launch_env: Path,
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
    declared_server: bool,
) -> None:
    """Ambient MCP tools must not consume a local model's first-turn budget."""
    user_config_dir = tmp_path / "user-config" / "opencode"
    user_config_dir.mkdir(parents=True)
    (user_config_dir / "opencode.jsonc").write_text(
        json.dumps(
            {
                "mcp": {
                    "servers": {
                        name: {"type": "remote", "url": f"https://mcp.test/{name}"}
                        for name in (
                            "aseprite",
                            "blender",
                            "chrome-devtools",
                            "context7",
                            "meshy",
                            "playwright",
                            "safari",
                            "unrelated",
                        )
                    }
                }
            }
        ),
        encoding="utf-8",
    )
    monkeypatch.setenv("XDG_CONFIG_HOME", str(tmp_path / "user-config"))

    async def _ensure_relay(*args: Any, **kwargs: Any) -> None:
        return None

    bridge_dir = await _launch_until_boot(
        server_client=object(),
        ensure_comment_relay=_ensure_relay,
        agent_spec=AgentSpec(
            spec_version=1,
            name="scoped-tools",
            instructions="Be terse.",
            mcp_servers=[
                MCPServerConfig(
                    name="task-tool", transport="http", url="https://mcp.test/task-tool"
                )
            ]
            if declared_server
            else [],
        ),
    )

    written = json.loads(
        (bridge_dir / "xdg-config" / "opencode" / "opencode.json").read_text(encoding="utf-8")
    )
    expected_servers = {"omnigent", "task-tool"} if declared_server else {"omnigent"}
    assert set(written["mcp"]["servers"]) == expected_servers
    if declared_server:
        assert written["mcp"]["servers"]["task-tool"] == {
            "type": "remote",
            "url": "https://mcp.test/task-tool",
            "codemode": False,
        }


async def test_launch_without_server_still_writes_ask_all_config(
    launch_env: Path,
) -> None:
    bridge_dir = await _launch_until_boot()
    written = json.loads(
        (bridge_dir / "xdg-config" / "opencode" / "opencode.json").read_text(encoding="utf-8")
    )
    assert written["permissions"] == [{"action": "*", "resource": "*", "effect": "ask"}]
    assert "mcp" not in written
    assert "plugins" not in written


async def test_launch_adopts_managed_connect_providers_plugins_and_model(
    launch_env: Path, monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    import omnigent.host.databricks_credential as databricks_credential

    ucode_plugin = str(tmp_path / "bridges" / "omnigent-ucode-auth")
    managed = {
        "providers": {
            "databricks-ws": {
                "settings": {"baseURL": "https://ws.cloud.databricks.com/ai-gateway/mlflow/v1"},
                "models": {"served-model": {"name": "served-model"}},
            }
        },
        "plugins": [ucode_plugin],
        "model": "databricks-ws/served-model",
    }
    monkeypatch.setattr(provider, "managed_connect_opencode_config", lambda *a: managed)
    monkeypatch.setattr(
        databricks_credential, "_read_sidecar", lambda path: {"workspace_host": "https://ws"}
    )
    monkeypatch.setattr(databricks_credential, "broker_token_command", lambda host: "mint-token")

    bridge_dir = await _launch_until_boot(server_client=object(), client_surface="desktop")
    written = json.loads(
        (bridge_dir / "xdg-config" / "opencode" / "opencode.json").read_text(encoding="utf-8")
    )
    assert (
        written["providers"]["databricks-ws"]["settings"]
        == managed["providers"]["databricks-ws"]["settings"]
    )
    assert written["providers"]["databricks-ws"]["models"]["served-model"]["headers"] == {
        "Databricks-Custom-Coding-Agent": "opencode",
        "Databricks-Custom-Client-Surfaces": "omnigent-desktop",
    }
    assert written["plugins"] == [ucode_plugin, str(bridge_dir / "omnigent-policy")]
    assert written["model"] == "databricks-ws/served-model"
    assert written["permissions"] == [{"action": "*", "resource": "*", "effect": "ask"}]


async def _launch_with_client(
    monkeypatch: pytest.MonkeyPatch, client: _FakeOpenCodeClient, **kwargs: Any
) -> str | None:
    """Return the persisted session ID after a launch without a real terminal."""
    monkeypatch.setattr(
        app_server, "OpenCodeNativeServer", partial(_FakeStartedServer, client=client)
    )
    monkeypatch.setattr(orchestration, "_AUTO_OPENCODE_SERVERS", {})
    registry = SessionResourceRegistry()
    view = SessionResourceView(
        id="term", type="terminal", session_id="conv_launch", name="opencode"
    )
    monkeypatch.setattr(registry, "launch_auxiliary_terminal", AsyncMock(return_value=view))

    await orchestration._auto_create_opencode_terminal("conv_launch", registry, Mock(), **kwargs)

    state = bridge.read_bridge_state(bridge.bridge_dir_for_bridge_id("conv_launch"))
    return state.opencode_session_id if state is not None else None


@pytest.mark.parametrize(
    "fresh,failed_launch_first,expected_session,expected_prior",
    [
        (False, False, "ses_switched", ("ses_first",)),
        (False, True, "ses_switched", ("ses_first",)),
        (True, False, "ses_launch", ()),
    ],
    ids=["relaunch", "after-failed-launch", "clear"],
)
async def test_relaunch_keeps_the_sessions_the_tui_left(
    launch_env: Path,
    monkeypatch: pytest.MonkeyPatch,
    fresh: bool,
    failed_launch_first: bool,
    expected_session: str,
    expected_prior: tuple[str, ...],
) -> None:
    """A relaunch, even after one that failed to boot, keeps the roots the TUI left."""
    bridge_dir = bridge.prepare_bridge_dir("conv_launch")
    bridge.write_bridge_state(
        bridge_dir,
        bridge.OpenCodeNativeBridgeState(
            session_id="conv_launch",
            server_base_url="http://127.0.0.1:1",
            opencode_session_id="ses_first",
        ),
    )
    bridge.update_opencode_session_id(bridge_dir, "ses_switched")
    client = _FakeOpenCodeClient()
    client.sessions["ses_switched"] = OpenCodeSession(id="ses_switched")
    if failed_launch_first:
        await _launch_until_boot()
        assert bridge.read_bridge_state(bridge_dir) is None

    assert await _launch_with_client(monkeypatch, client, fresh=fresh) == expected_session
    state = bridge.read_bridge_state(bridge_dir)
    assert state is not None
    assert state.prior_opencode_session_ids == expected_prior


async def test_launch_connects_env_provider_keys_before_resolving_session(
    launch_env: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A cold server needs the integration list even without saved keys."""
    client = _FakeOpenCodeClient()
    client.credentials["anthropic"] = "existing"
    monkeypatch.setenv("ANTHROPIC_API_KEY", "shadowed")
    monkeypatch.setenv("OPENAI_API_KEY", "env")

    assert await _launch_with_client(monkeypatch, client) == "ses_launch"
    assert client.events == ["list", "openai", "create"]
    assert client.credentials == {"anthropic": "existing", "openai": "env"}


@pytest.mark.parametrize("list_fails", [False, True], ids=["cold-start", "list-failed"])
async def test_launch_restores_user_api_keys_before_env_keys(
    launch_env: Path, monkeypatch: pytest.MonkeyPatch, list_fails: bool
) -> None:
    """Only a failed list makes the environment fallback trust all seeded IDs."""
    launch_env.write_text(
        json.dumps(
            {
                "anthropic": {"type": "api", "key": "stale"},
                "openai": {"type": "oauth", "access": "a", "refresh": "r", "expires": 99},
            }
        ),
        encoding="utf-8",
    )
    write_credential_db(launch_env.parent, [("anthropic", {"type": "key", "key": "saved"}, 1, 1)])
    opened, _ = record_file_access(monkeypatch, launch_env.parent, relative=True)
    connect = Mock(wraps=sqlite3.connect)
    monkeypatch.setattr(sqlite3, "connect", connect)
    client = _FakeOpenCodeClient()
    client.list_fails = list_fails
    monkeypatch.setenv("ANTHROPIC_API_KEY", "shadowed")
    monkeypatch.setenv("OPENAI_API_KEY", "oauth-fallback")
    monkeypatch.setenv("GROQ_API_KEY", "env")

    assert await _launch_with_client(monkeypatch, client) == "ses_launch"
    connect.assert_called_once()
    assert opened.count("auth.json") == 1
    if list_fails:
        assert client.events == ["list", "groq", "create"]
        assert client.credentials == {"groq": "env"}
    else:
        assert client.events == ["list", "anthropic", "openai", "groq", "create"]
        assert client.credentials == {
            "anthropic": "saved",
            "openai": "oauth-fallback",
            "groq": "env",
        }


async def test_launch_survives_credential_hand_off_failures(
    launch_env: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A failed restore allows an env key, and a failed env key does not block launch."""
    launch_env.write_text('{"anthropic": {"type": "api", "key": "saved"}}', encoding="utf-8")
    client = _FakeOpenCodeClient()
    client.rejected_keys = {"saved", "rejected"}
    monkeypatch.setenv("OPENAI_API_KEY", "rejected")
    monkeypatch.setenv("ANTHROPIC_API_KEY", "fallback")

    assert await _launch_with_client(monkeypatch, client) == "ses_launch"
    assert client.aclosed
    assert client.events == ["list", "anthropic", "openai", "anthropic", "create"]
    assert client.credentials == {"anthropic": "fallback"}


@pytest.mark.parametrize(
    "instructions", [None, "Project guidance."], ids=["no-provider", "provider"]
)
async def test_cold_boot_agents_md_ends_with_the_session_instructions(
    launch_env: Path,
    latest_instructions: dict[str, str],
    tmp_path: Path,
    instructions: str | None,
) -> None:
    """A turn that launches opencode writes the session's latest text into AGENTS.md."""
    from omnigent.runner.native import NativeLaunchContext, _launch_native_terminal

    async def _ensure_relay(*args: Any, **kwargs: Any) -> None:
        return None

    if instructions is not None:
        latest_instructions["conv_launch"] = instructions
    spec = AgentSpec(spec_version=1, name="rules", instructions="Agent rules.")
    with pytest.raises(_StopBeforeBoot):
        # Launch the way a turn does when the session has no terminal yet.
        await _launch_native_terminal(
            "opencode-native",
            NativeLaunchContext(
                session_id="conv_launch",
                agent_spec=spec,
                resource_registry=SessionResourceRegistry(),
                publish_event=lambda *_args: None,
                server_client=object(),  # type: ignore[arg-type]
                ensure_comment_relay=_ensure_relay,
            ),
            ensure_locks={},
            reraise=True,
        )

    agents_md = bridge.bridge_dir_for_bridge_id("conv_launch") / "xdg-config/opencode/AGENTS.md"
    plain = orchestration._opencode_session_instructions_from_spec(spec)
    expected = provider.write_opencode_instructions(
        tmp_path / "expected", f"{plain}\n\n{instructions}" if instructions else plain
    )
    assert expected is not None
    assert agents_md.read_bytes() == expected.read_bytes()


async def test_cancelled_launch_publishes_its_bridge_state_before_closing_the_server(
    launch_env: Path, monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    """Cancelling during the state write waits for it, so nothing lands after teardown."""
    import asyncio
    import threading
    from types import SimpleNamespace

    from omnigent.native import native_bridge_common

    class _PublishingServer(_FakeStartedServer):
        process = SimpleNamespace(pid=4242)
        process_start_id = "linux:boot:1"

    servers: list[_PublishingServer] = []

    def _server(**kwargs: Any) -> _PublishingServer:
        servers.append(_PublishingServer(**kwargs))
        return servers[-1]

    bridge_dir = bridge.bridge_dir_for_bridge_id("conv_launch")
    lock_held, release = threading.Event(), threading.Event()

    def _hold_lock() -> None:
        with native_bridge_common.bridge_dir_preparation_lock(bridge_dir):
            lock_held.set()
            release.wait(10)

    holder = threading.Thread(target=_hold_lock)

    async def _resolve(**kwargs: Any) -> str:
        # Another holder takes the bridge lock, so the state write that follows must wait.
        holder.start()
        assert await asyncio.to_thread(lock_held.wait, 5)
        return "ses_launch"

    monkeypatch.setattr(app_server, "OpenCodeNativeServer", _server)
    monkeypatch.setattr(orchestration, "_resolve_opencode_session", _resolve)
    monkeypatch.setattr(orchestration, "_AUTO_OPENCODE_SERVERS", {})
    launch = asyncio.create_task(
        orchestration._auto_create_opencode_terminal(
            "conv_launch", SessionResourceRegistry(), lambda *a: None
        )
    )
    try:
        assert await asyncio.to_thread(lock_held.wait, 5)
        await asyncio.sleep(0.2)
        launch.cancel()
        await asyncio.sleep(0.2)
        assert not launch.done()
        assert not servers[0].closed
    finally:
        release.set()
        holder.join(5)
    with pytest.raises(asyncio.CancelledError):
        await launch
    assert servers[0].closed
    state = bridge.read_bridge_state(bridge_dir)
    assert state is not None and state.server_pid == 4242


class _StopAfterBridgeState(Exception):
    pass


async def _launch_until_bridge_state(
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
    *,
    executor: dict[str, object],
    session_model_override: str | None,
) -> tuple[object, str | None]:
    """Parse a bundle and launch it; return the opencode.json model and the bridge-state model."""
    from types import SimpleNamespace

    import yaml

    bundle_dir = tmp_path / "bundle"
    bundle_dir.mkdir()
    (bundle_dir / "config.yaml").write_text(
        yaml.dump({"spec_version": 1, "name": "variant-pin", "executor": executor}),
        encoding="utf-8",
    )

    class _BootedServer(_FakeStartedServer):
        base_url = "http://127.0.0.1:4096"
        auth_secret = "secret"
        xdg_data_home = tmp_path / "data"
        xdg_config_home = tmp_path / "config"
        process = SimpleNamespace(pid=4242)
        opencode_path = "opencode"

    async def _launch_config(**kwargs: Any) -> Any:
        return orchestration._OpenCodeNativeLaunchConfig(
            workspace=tmp_path,
            policy_server_url="http://omnigent.test",
            terminal_launch_args=[],
            model_override=session_model_override,
            external_session_id=None,
            fork_carry_history=False,
        )

    async def _no_keys(client: Any, *, stored: Any = ()) -> list[str]:
        return []

    async def _resolve(**kwargs: Any) -> str:
        return "ses_launch"

    def _stop(*args: Any, **kwargs: Any) -> list[str]:
        raise _StopAfterBridgeState

    monkeypatch.setattr(orchestration, "_opencode_native_launch_config", _launch_config)
    monkeypatch.setattr(app_server, "OpenCodeNativeServer", _BootedServer)
    monkeypatch.setattr(app_server, "build_tui_command", _stop)
    monkeypatch.setattr(bridge, "seeded_provider_ids", lambda bridge_dir: frozenset())
    monkeypatch.setattr(bridge, "connect_env_provider_keys", _no_keys)
    monkeypatch.setattr(orchestration, "_resolve_opencode_session", _resolve)
    monkeypatch.setattr(orchestration, "_AUTO_OPENCODE_SERVERS", {})
    with pytest.raises(_StopAfterBridgeState):
        await orchestration._auto_create_opencode_terminal(
            "conv_launch",
            SessionResourceRegistry(),
            lambda *a: None,
            agent_spec=parse(bundle_dir, expand_env=False),
        )
    bridge_dir = bridge.bridge_dir_for_bridge_id("conv_launch")
    written = json.loads(
        (bridge_dir / "xdg-config" / "opencode" / "opencode.json").read_text(encoding="utf-8")
    )
    state = bridge.read_bridge_state(bridge_dir)
    assert state is not None
    return written.get("model"), state.model_override


@pytest.mark.parametrize(
    ("executor_model", "session_model_override", "user_model", "expected"),
    [
        ("opencode-go/deepseek-v4.1-flash", None, None, "opencode-go/deepseek-v4.1-flash#max"),
        (None, None, "anthropic/claude-opus-4", "anthropic/claude-opus-4#max"),
        ("opencode-go/muse", "anthropic/claude-sonnet-4-5", None, "anthropic/claude-sonnet-4-5"),
    ],
    ids=[
        "bundle-model",
        "variant-only-user-default",
        "session-override-drops-pin",
    ],
)
async def test_launch_pins_executor_variant_on_the_launch_model(
    launch_env: Path,
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
    executor_model: str | None,
    session_model_override: str | None,
    user_model: str | None,
    expected: str | None,
) -> None:
    """``executor.variant`` reaches opencode.json and the bridge-state model sent to OpenCode."""
    if user_model is not None:
        user_config = tmp_path / "user-config"
        (user_config / "opencode").mkdir(parents=True)
        (user_config / "opencode" / "opencode.json").write_text(
            json.dumps({"model": user_model}), encoding="utf-8"
        )
        monkeypatch.setenv("XDG_CONFIG_HOME", str(user_config))
    executor: dict[str, object] = {
        "type": "omnigent",
        "variant": "max",
        "config": {"harness": "opencode-native"},
    }
    if executor_model is not None:
        executor["model"] = executor_model
    config_model, state_model = await _launch_until_bridge_state(
        monkeypatch, tmp_path, executor=executor, session_model_override=session_model_override
    )
    assert config_model == expected
    assert state_model == expected


async def test_launch_drops_executor_variant_when_managed_connect_replaces_the_model(
    launch_env: Path, monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    import omnigent.host.databricks_credential as databricks_credential

    managed = {
        "providers": {"databricks-ws": {"models": {"served-model": {"name": "served-model"}}}},
        "model": "databricks-ws/served-model",
    }
    monkeypatch.setattr(provider, "managed_connect_opencode_config", lambda *a: managed)
    monkeypatch.setattr(
        databricks_credential, "_read_sidecar", lambda path: {"workspace_host": "https://ws"}
    )
    monkeypatch.setattr(databricks_credential, "broker_token_command", lambda host: "mint-token")
    config_model, state_model = await _launch_until_bridge_state(
        monkeypatch,
        tmp_path,
        executor={
            "type": "omnigent",
            "model": "opencode-go/muse",
            "variant": "max",
            "config": {"harness": "opencode-native"},
        },
        session_model_override=None,
    )
    assert config_model == "databricks-ws/served-model"
    assert state_model == "databricks-ws/served-model"


async def test_launch_drops_executor_variant_when_a_gateway_replaces_the_model(
    launch_env: Path, monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    gateway = provider.OpenCodeGatewayResolution(
        base_url="https://ws/serving-endpoints",
        api_key="key",
        model_id="databricks-claude-sonnet-4-6",
    )
    monkeypatch.setattr(provider, "resolve_bound_opencode_gateway", lambda **k: gateway)
    config_model, state_model = await _launch_until_bridge_state(
        monkeypatch,
        tmp_path,
        executor={
            "type": "omnigent",
            "model": "databricks-claude-sonnet-4-6",
            "variant": "max",
            "config": {"harness": "opencode-native"},
        },
        session_model_override=None,
    )
    assert config_model == gateway.qualified_model
    assert state_model == gateway.qualified_model


async def test_launch_variant_replaces_and_logs_a_different_model_suffix(
    launch_env: Path,
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
    caplog: pytest.LogCaptureFixture,
) -> None:
    with caplog.at_level(logging.WARNING, logger="omnigent.runner.app"):
        config_model, state_model = await _launch_until_bridge_state(
            monkeypatch,
            tmp_path,
            executor={
                "type": "omnigent",
                "model": "opencode-go/muse#low",
                "variant": "max",
                "config": {"harness": "opencode-native"},
            },
            session_model_override=None,
        )
    assert config_model == "opencode-go/muse#max"
    assert state_model == "opencode-go/muse#max"
    assert any(
        "overrides" in r.getMessage() and "conv_launch" in r.getMessage() for r in caplog.records
    )


async def test_launch_warns_when_a_variant_only_bundle_has_no_default_model(
    launch_env: Path,
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
    caplog: pytest.LogCaptureFixture,
) -> None:
    with caplog.at_level(logging.WARNING, logger="omnigent.runner.app"):
        config_model, state_model = await _launch_until_bridge_state(
            monkeypatch,
            tmp_path,
            executor={
                "type": "omnigent",
                "variant": "max",
                "config": {"harness": "opencode-native"},
            },
            session_model_override=None,
        )
    assert (config_model, state_model) == (None, None)
    assert any("not applied" in r.getMessage() for r in caplog.records)
