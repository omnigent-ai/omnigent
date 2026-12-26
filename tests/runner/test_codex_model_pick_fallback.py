"""Model picks are checked against the model list of the actual Codex launch shape."""

from __future__ import annotations

import asyncio
import json
import os
import threading
import time
from collections.abc import AsyncIterator, Sequence
from dataclasses import dataclass
from pathlib import Path
from types import SimpleNamespace
from typing import Any
from unittest.mock import AsyncMock, Mock

import httpx
import pytest

from omnigent.entities.session_resources import SessionResourceView
from omnigent.harnesses.codex_native import app_server as codex_app
from omnigent.harnesses.codex_native import bridge as codex_native_bridge
from omnigent.models import model_catalog_store
from omnigent.models.databricks_model_discovery import (
    discover_databricks_codex_models as _REAL_DISCOVER_CODEX_MODELS,
)
from omnigent.models.model_resolver import ModelResolutionError
from omnigent.runner.app import ResolvedSpec
from omnigent.runner.native import orchestration as runner_native
from omnigent.runner.resource_registry import SessionResourceRegistry
from omnigent.spec.types import AgentSpec, ExecutorSpec, ToolGroupsConfig
from tests._helpers.polling import poll_until_async
from tests.runner.conftest import (
    REAL_CODEX_LAUNCH_CATALOG,
    REAL_CODEX_REPROBED_LAUNCH_CATALOG,
    REAL_PROFILE_CODEX_LAUNCH_MODELS,
)

_CODEX_PATH = "/missing-test-bin/codex"
_SESSION_ID = "c91a9d508b344ad59c65628ed80b5230"
_PROVIDER_DEFAULT = "gpt-5.6-terra"
_RETIRED_PICK = "gpt-5.4-retired"
# Captured before the fixture swaps in its scripted resolver.
_REAL_RESOLVE_NATIVE_CODEX_LAUNCH = codex_app.resolve_native_codex_launch
_REAL_BUILD_CODEX_NATIVE_SERVER = codex_app.build_codex_native_server
# Ambient Codex detection reads ~/.codex/config.toml and needs self-contained auth.
_GATEWAY_PROVIDER_TOML = (
    'model_provider = "aigateway"\n\n'
    "[model_providers.aigateway]\n"
    'name = "AI Gateway"\n'
    'base_url = "https://gateway.example.com/openai/v1"\n'
    'experimental_bearer_token = "gateway-test-token"\n'
    'wire_api = "responses"\n'
)


def _unavailable_notice(pick: str, launched: str) -> dict[str, str]:
    """The in-session notice a launch posts when it replaces an unavailable pick."""
    return {
        "source": "execution",
        "code": "codex_native_model_unavailable",
        "message": f"{pick} isn't available on this host; using {launched}.",
        "level": "info",
    }


@dataclass
class _LaunchHarness:
    """A real runner launch with scripted provider configuration and processes."""

    agent_spec: AgentSpec | ResolvedSpec
    snapshot: dict[str, Any]
    server_client: httpx.AsyncClient
    app_server: SimpleNamespace
    event_client: SimpleNamespace
    registry: SessionResourceRegistry
    events: list[str]
    builds: list[dict[str, Any]]
    resets: list[dict[str, Any]]
    notices: list[dict[str, Any]]
    probe: AsyncMock
    response_status: dict[str, int]
    workspace_models: Mock
    routing: dict[str, bool]
    servers: list[Any]
    home: Path

    def use_real_launch_building(self, monkeypatch: pytest.MonkeyPatch) -> None:
        """Run the real resolver and server builder; only the app-server process is faked."""
        # Ambient provider detection reads HOME, so give it a scratch home with its own provider.
        monkeypatch.setenv("HOME", str(self.home))
        (self.home / ".codex").mkdir(parents=True, exist_ok=True)
        (self.home / ".codex" / "config.toml").write_text(_GATEWAY_PROVIDER_TOML)
        monkeypatch.setattr(
            codex_app, "resolve_native_codex_launch", _REAL_RESOLVE_NATIVE_CODEX_LAUNCH
        )

        def build_real_server(**kwargs: Any) -> Any:
            self.builds.append(kwargs)
            server = _REAL_BUILD_CODEX_NATIVE_SERVER(**kwargs)
            self.servers.append(server)
            return server

        monkeypatch.setattr(codex_app, "build_codex_native_server", build_real_server)
        monkeypatch.setattr(codex_app.CodexNativeAppServer, "start", AsyncMock())
        monkeypatch.setattr(codex_app.CodexNativeAppServer, "close", AsyncMock())

    async def launch(self, *, bundle_dir: Path | None = None) -> SessionResourceView:
        """Run the production launch path, including snapshot and catalog reads."""
        return await runner_native._auto_create_codex_terminal(
            _SESSION_ID,
            self.registry,
            lambda _sid, _event: None,
            agent_spec=self.agent_spec,
            server_client=self.server_client,
            bundle_dir=bundle_dir,
        )

    def catalog_shape(self, *, ambient: bool = False) -> codex_app.NativeCodexLaunch:
        """Resolve the catalog shape without a per-session model selection."""
        spec = (
            self.agent_spec.spec if isinstance(self.agent_spec, ResolvedSpec) else self.agent_spec
        )
        return codex_app.resolve_native_codex_launch(model=None, spec=None if ambient else spec)

    def seed_catalog(
        self,
        rows: list[dict[str, Any]],
        *,
        stale: bool = False,
        ambient: bool = False,
    ) -> str:
        """Seed a real store entry, optionally older than its freshness budget."""
        fingerprint = codex_app.codex_catalog_fingerprint(
            self.catalog_shape(ambient=ambient), codex_path=_CODEX_PATH
        )
        model_catalog_store.write_catalog("codex-native", fingerprint, rows)
        if stale:
            old = time.time() - model_catalog_store.CATALOG_STALE_AFTER_S - 60
            os.utime(model_catalog_store.catalog_path("codex-native", fingerprint), (old, old))
        return fingerprint


@pytest.fixture
async def codex_launch_harness(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> AsyncIterator[_LaunchHarness]:
    """Keep the real catalog store and launcher isolated from all live CLIs."""
    monkeypatch.setattr(codex_native_bridge, "_BRIDGE_ROOT", tmp_path / "codex-bridge")
    monkeypatch.setenv("OMNIGENT_CONFIG_HOME", str(tmp_path / "config"))
    # Catalog fingerprints also include Codex's source config and credential files.
    monkeypatch.setenv("CODEX_HOME", str(tmp_path / "codex-home"))
    monkeypatch.setenv("OMNIGENT_RUNNER_WORKSPACE", str(tmp_path / "workspace"))
    monkeypatch.setenv("RUNNER_SERVER_URL", "http://runner.test")
    monkeypatch.setattr("omnigent.config.load_effective_config", dict)
    monkeypatch.setattr("omnigent.runner._entry._make_auth_token_factory", lambda: None)
    monkeypatch.setattr("omnigent.inner.codex_executor._find_codex_cli", lambda: _CODEX_PATH)
    monkeypatch.setattr(codex_app, "_find_codex_cli", lambda: _CODEX_PATH)
    monkeypatch.setattr(
        "omnigent.harnesses.codex_native.process_registry.reap_codex_native_processes_for_state_dir",
        lambda _path: None,
    )
    databrickscfg = tmp_path / "databrickscfg"
    databrickscfg.write_text("[session-provider]\nhost = https://workspace.example.com\n")
    monkeypatch.setenv("DATABRICKS_CONFIG_FILE", str(databrickscfg))
    monkeypatch.setattr(
        "omnigent.runtime.credentials.databricks.resolve_databricks_workspace",
        lambda _profile: SimpleNamespace(token="workspace-token"),
    )
    workspace_models = Mock(return_value=())
    monkeypatch.setattr(
        "omnigent.models.databricks_model_discovery.discover_databricks_codex_models",
        workspace_models,
    )

    routing = {"databricks_profile": False}

    def resolve_launch(
        *,
        model: str | None,
        spec: AgentSpec | None = None,
        terminal_launch_args: Sequence[str] = (),
    ) -> codex_app.NativeCodexLaunch:
        del terminal_launch_args
        provider = "session-provider" if spec is not None else "ambient-provider"
        if routing["databricks_profile"]:
            return codex_app.NativeCodexLaunch([], model or _PROVIDER_DEFAULT, provider)
        return codex_app.NativeCodexLaunch(
            config_overrides=[f'model_provider="{provider}"'],
            model=model or _PROVIDER_DEFAULT,
            profile=None,
        )

    monkeypatch.setattr(codex_app, "resolve_native_codex_launch", resolve_launch)
    monkeypatch.setattr(codex_app, "codex_launch_catalog", REAL_CODEX_LAUNCH_CATALOG)
    monkeypatch.setattr(
        codex_app, "codex_reprobed_launch_catalog", REAL_CODEX_REPROBED_LAUNCH_CATALOG
    )
    monkeypatch.setattr(
        codex_app, "_profile_codex_launch_models", REAL_PROFILE_CODEX_LAUNCH_MODELS
    )
    probe = AsyncMock(return_value=[])
    monkeypatch.setattr(codex_app, "probe_codex_model_options", probe)
    events: list[str] = []
    builds: list[dict[str, Any]] = []
    resets: list[dict[str, Any]] = []
    notices: list[dict[str, Any]] = []
    snapshot: dict[str, Any] = {"model_override": _RETIRED_PICK}
    response_status = {"reset": 200, "notice": 200}
    initial_probes = set(model_catalog_store._inflight.values())

    def request(request: httpx.Request) -> httpx.Response:
        if request.method == "GET":
            assert request.url.path == f"/v1/sessions/{_SESSION_ID}"
            return httpx.Response(200, json=snapshot)
        if request.method == "PATCH" and set(json.loads(request.content)) == {
            "external_session_id"
        }:
            # A fork records the Codex thread it minted.
            return httpx.Response(200, json={})
        assert request.method == "POST", "fallback must never unconditionally PATCH the pick"
        if request.url.path == f"/v1/sessions/{_SESSION_ID}/events":
            events.append("notice")
            notices.append(json.loads(request.content)["data"]["item_data"])
            return httpx.Response(response_status["notice"], json={})
        assert request.url.path == f"/v1/sessions/{_SESSION_ID}/model-override/reset"
        reset = json.loads(request.content)
        assert set(reset) == {"expected_model_override"}
        events.append("reset")
        resets.append(reset)
        if response_status["reset"] >= 400:
            return httpx.Response(response_status["reset"], json={"error": "reset unavailable"})
        applied = snapshot["model_override"] == reset["expected_model_override"]
        if applied:
            snapshot["model_override"] = None
        return httpx.Response(200, json={"reset": applied})

    app_server = SimpleNamespace(
        codex_path=_CODEX_PATH,
        codex_cli_version=(0, 145, 0),
        codex_home=tmp_path / "unused-home",
        env={"OPENAI_API_KEY": "test-key"},
        config_overrides=[],
        listen_url=None,
        start=AsyncMock(side_effect=lambda: events.append("app-server-start")),
        close=AsyncMock(),
    )

    def build_server(**kwargs: Any) -> SimpleNamespace:
        builds.append(kwargs)
        app_server.codex_home = kwargs["codex_home"]
        # The real builder writes provider definitions into the private config.
        app_server.config_overrides = [
            override
            for override in kwargs["extra_config_overrides"]
            if not override.startswith("model_providers.")
        ]
        return app_server

    async def launch_terminal(**kwargs: Any) -> SessionResourceView:
        events.append("terminal-launch")
        return SessionResourceView(
            id="terminal_codex_main",
            type="terminal",
            session_id=kwargs["session_id"],
            name="Codex",
        )

    event_client = SimpleNamespace(connect=AsyncMock(), close=AsyncMock())
    forwarder_release = asyncio.Event()

    async def forwarder(**_kwargs: Any) -> None:
        await forwarder_release.wait()

    monkeypatch.setattr(codex_app, "build_codex_native_server", build_server)
    monkeypatch.setattr(codex_app, "CodexAppServerClient", lambda **_kwargs: event_client)
    monkeypatch.setattr(runner_native, "_codex_discover_thread_and_forward", forwarder)
    registry = SessionResourceRegistry()
    registry.set_client_surface(_SESSION_ID, "desktop")
    monkeypatch.setattr(
        registry, "launch_auxiliary_terminal", AsyncMock(side_effect=launch_terminal)
    )
    async with httpx.AsyncClient(
        transport=httpx.MockTransport(request), base_url="http://runner.test"
    ) as server_client:
        yield _LaunchHarness(
            agent_spec=AgentSpec(
                spec_version=1,
                name="codex",
                executor=ExecutorSpec(config={"harness": "codex-native"}),
            ),
            snapshot=snapshot,
            server_client=server_client,
            app_server=app_server,
            event_client=event_client,
            registry=registry,
            events=events,
            builds=builds,
            resets=resets,
            notices=notices,
            probe=probe,
            response_status=response_status,
            workspace_models=workspace_models,
            routing=routing,
            servers=[],
            home=tmp_path / "home",
        )
    await runner_native._cancel_auto_forwarder_task(_SESSION_ID)
    runner_native._AUTO_CODEX_APP_SERVERS.pop(_SESSION_ID, None)
    pending_probes = set(model_catalog_store._inflight.values()) - initial_probes
    for task in pending_probes:
        task.cancel()
    await asyncio.gather(*pending_probes, return_exceptions=True)
    await asyncio.sleep(0)


@pytest.mark.asyncio
@pytest.mark.parametrize("pick", ["databricks-gpt-5-6-sol", "system.ai.gpt-5-6-sol"])
async def test_equivalent_gateway_pick_launches_without_reset(
    pick: str, codex_launch_harness: _LaunchHarness
) -> None:
    """Gateway prefixes and endpoint punctuation do not make a pick unavailable."""
    harness = codex_launch_harness
    harness.snapshot["model_override"] = pick
    harness.seed_catalog([{"id": "gpt-5.6-sol", "model": "gpt-5.6-sol", "isDefault": True}])

    await harness.launch()

    assert harness.builds[0]["model"] == pick
    assert harness.builds[0]["session_id"] == _SESSION_ID
    assert harness.app_server.env["OMNIGENT_CLIENT_SURFACE"] == "desktop"
    assert harness.resets == []
    assert harness.notices == []
    harness.probe.assert_not_awaited()
    harness.workspace_models.assert_not_called()


@pytest.mark.asyncio
async def test_launch_with_omnigent_memory_turns_codex_memory_off_and_offers_its_notes(
    codex_launch_harness: _LaunchHarness, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """The memory override reaches Codex's config and the import offer its instructions."""
    harness = codex_launch_harness
    monkeypatch.setenv("OMNIGENT_DATA_DIR", str(tmp_path / "omnigent-data"))
    notes = tmp_path / "codex-home" / "memories" / "MEMORY.md"
    notes.parent.mkdir(parents=True)
    notes.write_text("# Task Group: repo\n")
    harness.snapshot["model_override"] = "gpt-5.6-sol"
    harness.seed_catalog([{"id": "gpt-5.6-sol", "model": "gpt-5.6-sol", "isDefault": True}])

    def request(request: httpx.Request) -> httpx.Response:
        if request.url.path == "/v1/info":
            return httpx.Response(200, json={"memory": True})
        if request.url.path == "/v1/memory/entries":
            return httpx.Response(200, json={"entries": [], "next_page_token": None})
        return httpx.Response(200, json=harness.snapshot)

    async with httpx.AsyncClient(
        transport=httpx.MockTransport(request), base_url="http://runner.test"
    ) as memory_server:
        harness.server_client = memory_server
        await harness.launch()

    assert harness.builds[0]["extra_config_overrides"][-1] == "features.memories=false"
    assert "## Codex's own memory" in harness.builds[0]["developer_instructions"]


@pytest.mark.asyncio
@pytest.mark.parametrize("native_setting", [None, True, False])
@pytest.mark.parametrize("feature_off", [False, True])
async def test_codex_launch_opt_out_matches_feature_off(
    codex_launch_harness: _LaunchHarness,
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    native_setting: bool | None,
    feature_off: bool,
) -> None:
    from omnigent.spec.skill_sources import FRAMEWORK_SKILLS_DIR

    harness = codex_launch_harness
    monkeypatch.setenv("OMNIGENT_DATA_DIR", str(tmp_path / "data"))
    home = tmp_path / "codex-home"
    home.mkdir(parents=True, exist_ok=True)
    config = home / "config.toml"
    contents = (
        "" if native_setting is None else f"[features]\nmemories = {str(native_setting).lower()}\n"
    )
    config.write_text(contents)
    notes = home / "memories" / "MEMORY.md"
    notes.parent.mkdir(parents=True)
    notes.write_text("A local note")
    bundle = tmp_path / "bundle"
    stale_skill = bundle / "skills" / "import-memory"
    stale_skill.parent.mkdir(parents=True)
    stale_skill.symlink_to(FRAMEWORK_SKILLS_DIR / "import-memory", target_is_directory=True)
    harness.agent_spec = AgentSpec(
        spec_version=1,
        executor=ExecutorSpec(config={"harness": "codex-native"}),
        memory_preference_available=not feature_off,
        tool_groups=ToolGroupsConfig(memory=not feature_off),
    )
    harness.snapshot["model_override"] = "gpt-5.6-sol"
    harness.seed_catalog([{"id": "gpt-5.6-sol", "model": "gpt-5.6-sol", "isDefault": True}])
    paths: list[str] = []

    def request(request: httpx.Request) -> httpx.Response:
        paths.append(request.url.path)
        if request.url.path == "/v1/settings/managed-memory":
            return httpx.Response(200, json={"enabled": False})
        if request.url.path == "/v1/info":
            return httpx.Response(200, json={"memory": True})
        return httpx.Response(200, json=harness.snapshot)

    async with httpx.AsyncClient(
        transport=httpx.MockTransport(request), base_url="http://runner.test"
    ) as memory_server:
        harness.server_client = memory_server
        await harness.launch(bundle_dir=bundle)

    assert "features.memories=false" not in harness.builds[0]["extra_config_overrides"]
    instructions = harness.builds[0]["developer_instructions"]
    assert "## Long-term memory" not in instructions
    assert "## Codex's own memory" not in instructions
    assert "/v1/memory/entries" not in paths
    assert not stale_skill.exists()
    assert config.read_text() == contents


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("pick", "live_listing", "cached_listing", "kept", "wire_served_id"),
    [
        pytest.param(
            "gpt-6.1-sol",
            ("system.ai.gpt-5-6-sol", "system.ai.gpt-6-1-sol"),
            None,
            True,
            None,
            id="live-serves",
        ),
        pytest.param(
            "gpt-6.1-sol",
            ("system.ai.gpt-5-6-sol",),
            ["system.ai.gpt-6-1-sol"],
            False,
            None,
            id="live-lacks",
        ),
        pytest.param(
            "gpt-6.1-sol",
            OSError("listing failed"),
            ["system.ai.gpt-5-6-sol"],
            True,
            None,
            id="cache-lacks",
        ),
        pytest.param("gpt-6.1-sol", OSError("listing failed"), None, True, None, id="no-listing"),
        pytest.param(
            "databricks-gpt-6-2-sol",
            OSError("listing failed"),
            ["system.ai.gpt-6-2-sol"],
            True,
            "system.ai.gpt-6-2-sol",
            id="stored-lacks-legacy-alias",
        ),
    ],
)
async def test_profile_launch_validates_the_pick_against_its_workspace_listing(
    pick: str,
    live_listing: tuple[str, ...] | Exception,
    cached_listing: list[str] | None,
    kept: bool,
    wire_served_id: str | None,
    codex_launch_harness: _LaunchHarness,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A live listing decides; a failed one falls back to its cached copy."""
    harness = codex_launch_harness
    harness.routing["databricks_profile"] = True
    harness.snapshot["model_override"] = pick
    # Codex's own list disagrees with the workspace, so only the workspace can decide.
    harness.seed_catalog(
        [{"id": "gpt-5.6-sol", "isDefault": True}, *([] if kept else [{"id": pick}])]
    )
    if isinstance(live_listing, Exception):
        harness.workspace_models.side_effect = live_listing
    else:
        harness.workspace_models.return_value = live_listing
    cached_state = (
        None
        if cached_listing is None
        else SimpleNamespace(codex_models=cached_listing, agent=lambda _name: None)
    )
    monkeypatch.setattr(
        "omnigent.onboarding.ucode_state.read_ucode_state", lambda _host: cached_state
    )
    requests: list[httpx.Request] = []
    stored = [{"id": "system.ai.gpt-5-5", "model": "system.ai.gpt-5-5", "isDefault": True}]
    fingerprint = model_catalog_store.fingerprint_of(
        "session-provider", "https://workspace.example.com"
    )
    if wire_served_id is not None:
        # The wire case runs the real builder over HTTP, with the stored list lacking the alias.
        assert isinstance(harness.agent_spec, AgentSpec)
        harness.agent_spec.executor.config["profile"] = "session-provider"
        harness.use_real_launch_building(monkeypatch)
        monkeypatch.setattr(
            codex_app,
            "build_codex_remote_args",
            lambda **_kwargs: ["--remote", "ws://runner.test"],
        )
        model_catalog_store.write_catalog("codex-native-databricks-profile", fingerprint, stored)

        def answer(request: httpx.Request) -> httpx.Response:
            requests.append(request)
            return httpx.Response(500, json={"error_code": "INTERNAL_ERROR"})

        transport = httpx.MockTransport(answer)
        real_client = httpx.Client
        monkeypatch.setattr(
            httpx, "Client", lambda **kwargs: real_client(**{**kwargs, "transport": transport})
        )
        monkeypatch.setattr(
            "omnigent.models.databricks_model_discovery.discover_databricks_codex_models",
            _REAL_DISCOVER_CODEX_MODELS,
        )

    await harness.launch()

    assert harness.builds[0]["profile"] == "session-provider"
    if wire_served_id is not None:
        assert len(requests) == 1
        assert f'model="{wire_served_id}"' in harness.servers[0].config_overrides
        assert harness.resets == []
        assert harness.snapshot["model_override"] == pick
        assert (
            model_catalog_store.read_catalog("codex-native-databricks-profile", fingerprint)
            == stored
        )
        harness.probe.assert_not_awaited()
        return
    if kept:
        assert harness.builds[0]["model"] == pick
        assert harness.resets == []
        assert harness.notices == []
        assert harness.snapshot["model_override"] == pick
    else:
        assert harness.builds[0]["model"] == "system.ai.gpt-5-6-sol"
        assert harness.resets == [{"expected_model_override": pick}]
        assert harness.notices == [_unavailable_notice(pick, "gpt-5.6-sol")]
        assert harness.snapshot["model_override"] is None
    harness.workspace_models.assert_called_once_with(
        "https://workspace.example.com", "workspace-token"
    )
    harness.probe.assert_not_awaited()


@pytest.mark.asyncio
async def test_profile_fallback_prefers_the_agents_listed_model(
    codex_launch_harness: _LaunchHarness,
) -> None:
    """A profile fallback prefers the agent's listed model over the workspace default."""
    harness = codex_launch_harness
    harness.routing["databricks_profile"] = True
    assert isinstance(harness.agent_spec, AgentSpec)
    harness.agent_spec.executor.config["model"] = "gpt-5.5"
    harness.workspace_models.return_value = ("system.ai.gpt-5-6-sol", "system.ai.gpt-5-5")

    await harness.launch()

    assert harness.builds[0]["model"] == "gpt-5.5"
    assert harness.resets == [{"expected_model_override": _RETIRED_PICK}]
    assert harness.notices == [_unavailable_notice(_RETIRED_PICK, "gpt-5.5")]


@pytest.mark.asyncio
async def test_codex_policy_hook_token_refresh_keeps_runner_responsive(
    codex_launch_harness: _LaunchHarness,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    harness = codex_launch_harness
    harness.snapshot["model_override"] = None
    loop = asyncio.get_running_loop()
    loop_progressed: list[bool] = []

    def token_factory() -> str:
        released = threading.Event()
        loop.call_soon_threadsafe(released.set)
        loop_progressed.append(released.wait(timeout=1.0))
        return "test-hook-token"

    monkeypatch.setattr("omnigent.runner._entry._make_auth_token_factory", lambda: token_factory)
    await harness.launch()

    assert harness.builds[0]["ap_auth_headers"]["Authorization"] == "Bearer test-hook-token"
    assert loop_progressed == [True], "Codex hook token refresh blocked the runner event loop"


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("agent_model"),
    [None, "gpt-5.6-astra"],
)
async def test_unavailable_pick_resets_only_after_fallback_terminal_launch(
    agent_model: str | None,
    codex_launch_harness: _LaunchHarness,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Fresh evidence retires a pick, and says so, only after its replacement terminal exists."""
    harness = codex_launch_harness
    assert isinstance(harness.agent_spec, AgentSpec)
    pick = _RETIRED_PICK
    harness.snapshot["model_override"] = pick
    if agent_model is not None:
        harness.agent_spec.executor.config["model"] = agent_model
    harness.seed_catalog(
        [
            {"id": "gpt-5.6-sol", "isDefault": True},
            {"id": _PROVIDER_DEFAULT},
            {"id": "gpt-5.6-astra"},
        ]
    )

    loop = asyncio.get_running_loop()
    resolve_launch = codex_app.resolve_native_codex_launch
    loop_progressed: list[bool] = []

    def resolve_without_blocking_loop(**kwargs: Any) -> codex_app.NativeCodexLaunch:
        if kwargs.get("model") != pick:
            released = threading.Event()
            loop.call_soon_threadsafe(released.set)
            loop_progressed.append(released.wait(timeout=1.0))
        return resolve_launch(**kwargs)

    monkeypatch.setattr(codex_app, "resolve_native_codex_launch", resolve_without_blocking_loop)
    await harness.launch()

    assert loop_progressed and all(loop_progressed), "fallback routing blocked the event loop"
    assert harness.builds[0]["model"] == (agent_model or _PROVIDER_DEFAULT)
    assert harness.resets == [{"expected_model_override": pick}]
    assert harness.snapshot["model_override"] is None
    assert harness.notices == [_unavailable_notice(pick, agent_model or _PROVIDER_DEFAULT)]
    assert harness.events.index("terminal-launch") < harness.events.index("reset")
    assert harness.events.index("terminal-launch") < harness.events.index("notice")


@pytest.mark.asyncio
async def test_unavailable_pick_also_pinned_by_the_spec_launches_on_the_default(
    codex_launch_harness: _LaunchHarness,
) -> None:
    """`omnigent codex --model` pins one unlisted id in both places; neither may launch."""
    harness = codex_launch_harness
    assert isinstance(harness.agent_spec, AgentSpec)
    harness.agent_spec.executor.config["model"] = _RETIRED_PICK
    harness.seed_catalog([{"id": "gpt-5.6-sol", "isDefault": True}, {"id": _PROVIDER_DEFAULT}])

    await harness.launch()

    assert harness.builds[0]["model"] == _PROVIDER_DEFAULT
    assert harness.resets == [{"expected_model_override": _RETIRED_PICK}]


@pytest.mark.asyncio
@pytest.mark.parametrize("refresh", ["hit", "miss", "empty", "error"])
async def test_stale_miss_awaits_reprobe_before_deciding_fallback(
    refresh: str, codex_launch_harness: _LaunchHarness
) -> None:
    """A stale miss reloads once; only a fresh miss resets, and an unknown reload keeps it."""
    harness = codex_launch_harness
    pick = "databricks-gpt-5-6-sol"
    harness.snapshot["model_override"] = pick
    stale_rows = [{"id": "gpt-5.4-yesterday", "isDefault": True}]
    fingerprint = harness.seed_catalog(stale_rows, stale=True)
    fresh_rows = [{"id": _PROVIDER_DEFAULT, "isDefault": True}]
    if refresh == "hit":
        fresh_rows.append({"id": "gpt-5.6-sol"})
    probe_started = asyncio.Event()
    release_probe = asyncio.Event()

    async def reprobe(**kwargs: Any) -> list[dict[str, Any]]:
        assert kwargs == {"codex_path": _CODEX_PATH, "launch": harness.catalog_shape()}
        probe_started.set()
        await release_probe.wait()
        if refresh == "error":
            raise RuntimeError("catalog temporarily unavailable")
        return [] if refresh == "empty" else fresh_rows

    harness.probe.side_effect = reprobe
    launch = asyncio.create_task(harness.launch())
    try:
        await asyncio.wait_for(probe_started.wait(), timeout=2.0)
        assert not launch.done(), "the launch must join the stale catalog's pending re-probe"
        assert harness.builds == []
        assert harness.resets == []
    finally:
        release_probe.set()
        await launch

    assert harness.builds[0]["model"] == (_PROVIDER_DEFAULT if refresh == "miss" else pick)
    expected_resets = [{"expected_model_override": pick}] if refresh == "miss" else []
    assert harness.resets == expected_resets
    assert harness.notices == (
        [_unavailable_notice(pick, _PROVIDER_DEFAULT)] if refresh == "miss" else []
    )
    harness.probe.assert_awaited_once()
    assert model_catalog_store.read_catalog("codex-native", fingerprint) == (
        fresh_rows if refresh in {"hit", "miss"} else stale_rows
    )


@pytest.mark.asyncio
async def test_stale_catalog_hit_does_not_wait_for_background_refresh(
    codex_launch_harness: _LaunchHarness,
) -> None:
    """A still-served pick does not need to wait for an unrelated catalog refresh."""
    harness = codex_launch_harness
    harness.seed_catalog([{"id": harness.snapshot["model_override"]}], stale=True)
    release_probe = asyncio.Event()

    async def reprobe(**_kwargs: Any) -> list[dict[str, Any]]:
        await release_probe.wait()
        return [{"id": _PROVIDER_DEFAULT, "isDefault": True}]

    harness.probe.side_effect = reprobe
    try:
        await asyncio.wait_for(harness.launch(), timeout=2.0)
        assert harness.builds[0]["model"] == harness.snapshot["model_override"]
        assert harness.resets == []
    finally:
        release_probe.set()


@pytest.mark.asyncio
@pytest.mark.parametrize("probe_fails", [False, True])
async def test_no_catalog_keeps_explicit_pick(
    probe_fails: bool, codex_launch_harness: _LaunchHarness
) -> None:
    """An absent catalog is not evidence that a requested model is unavailable."""
    harness = codex_launch_harness
    if probe_fails:
        harness.probe.side_effect = RuntimeError("catalog temporarily unavailable")

    await harness.launch()

    assert harness.builds[0]["model"] == harness.snapshot["model_override"]
    assert harness.resets == []
    harness.probe.assert_awaited_once_with(codex_path=_CODEX_PATH, launch=harness.catalog_shape())


@pytest.mark.asyncio
@pytest.mark.parametrize("failure", ["app-server", "discovery", "terminal"])
async def test_failed_fallback_launch_does_not_reset_pick(
    failure: str, codex_launch_harness: _LaunchHarness
) -> None:
    """Starting the fallback is not sufficient to retire the persisted selection."""
    harness = codex_launch_harness
    harness.seed_catalog([{"id": _PROVIDER_DEFAULT, "isDefault": True}])
    failing_call = {
        "app-server": harness.app_server.start,
        "discovery": harness.event_client.connect,
        "terminal": harness.registry.launch_auxiliary_terminal,
    }[failure]
    failing_call.side_effect = RuntimeError(f"{failure} launch failed")

    with pytest.raises(RuntimeError, match=f"{failure} launch failed"):
        await harness.launch()

    assert harness.builds[0]["model"] == _PROVIDER_DEFAULT
    assert harness.resets == []
    assert harness.notices == []
    if failure != "app-server":
        harness.app_server.close.assert_awaited_once()


@pytest.mark.asyncio
@pytest.mark.parametrize("wrapped_spec", [False, True])
@pytest.mark.parametrize("stale", [False, True])
@pytest.mark.parametrize("spec_serves_pick", [False, True])
async def test_spec_catalog_is_not_replaced_by_ambient_provider_catalog(
    wrapped_spec: bool,
    stale: bool,
    spec_serves_pick: bool,
    codex_launch_harness: _LaunchHarness,
    tmp_path: Path,
) -> None:
    """The agent's provider controls catalog lookup, freshness, and re-probing."""
    harness = codex_launch_harness
    if wrapped_spec:
        assert isinstance(harness.agent_spec, AgentSpec)
        harness.agent_spec = ResolvedSpec(spec=harness.agent_spec, workdir=tmp_path)
    pick = harness.snapshot["model_override"]
    ambient_model = _PROVIDER_DEFAULT if spec_serves_pick else pick
    harness.seed_catalog([{"id": ambient_model, "isDefault": True}], ambient=True)
    session_rows = [{"id": _PROVIDER_DEFAULT, "isDefault": True}]
    if spec_serves_pick:
        session_rows.append({"id": pick})
    fingerprint = harness.seed_catalog(session_rows, stale=stale)
    harness.probe.return_value = session_rows

    await harness.launch()

    assert harness.builds[0]["model"] == (pick if spec_serves_pick else _PROVIDER_DEFAULT)
    assert 'model_provider="session-provider"' in harness.builds[0]["extra_config_overrides"]
    assert harness.resets == ([] if spec_serves_pick else [{"expected_model_override": pick}])
    if stale:
        task = model_catalog_store._inflight.get(("codex-native", fingerprint))
        if task is not None:
            await task
        harness.probe.assert_awaited_once_with(
            codex_path=_CODEX_PATH, launch=harness.catalog_shape()
        )
    else:
        harness.probe.assert_not_awaited()


@pytest.mark.asyncio
async def test_generic_provider_fallback_rebuilds_model_config_overrides(
    codex_launch_harness: _LaunchHarness, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Fallback replaces the resolved launch, including its embedded model config."""
    harness = codex_launch_harness
    pick = harness.snapshot["model_override"]

    def resolve_launch(
        *,
        model: str | None,
        spec: AgentSpec | None = None,
        terminal_launch_args: Sequence[str] = (),
    ) -> codex_app.NativeCodexLaunch:
        del spec, terminal_launch_args
        model = model or _PROVIDER_DEFAULT
        return codex_app.NativeCodexLaunch(
            config_overrides=[
                'model_provider="configured-provider"',
                'model_providers.configured-provider.base_url="https://provider.test/v1"',
                f"model={json.dumps(model)}",
            ],
            model=model,
            profile=None,
        )

    monkeypatch.setattr(codex_app, "resolve_native_codex_launch", resolve_launch)
    harness.seed_catalog([{"id": _PROVIDER_DEFAULT, "isDefault": True}])
    harness.workspace_models.return_value = (f"system.ai.{pick}",)

    await harness.launch()

    assert harness.builds[0]["model"] == _PROVIDER_DEFAULT
    assert f'model="{_PROVIDER_DEFAULT}"' in harness.builds[0]["extra_config_overrides"]
    assert all(pick not in override for override in harness.builds[0]["extra_config_overrides"])
    assert harness.resets == [{"expected_model_override": pick}]
    harness.workspace_models.assert_not_called()


@pytest.mark.asyncio
@pytest.mark.parametrize("status", [404, 500])
async def test_failed_pick_reset_keeps_successfully_launched_terminal(
    status: int,
    codex_launch_harness: _LaunchHarness,
) -> None:
    """Failed reset and notice posts keep the terminal and pick; never retry with PATCH."""
    harness = codex_launch_harness
    harness.seed_catalog([{"id": _PROVIDER_DEFAULT, "isDefault": True}])
    harness.response_status["reset"] = status
    harness.response_status["notice"] = status

    resource = await harness.launch()

    assert resource.id == "terminal_codex_main"
    assert harness.resets == [{"expected_model_override": _RETIRED_PICK}]
    assert harness.notices == [_unavailable_notice(_RETIRED_PICK, _PROVIDER_DEFAULT)]
    assert harness.snapshot["model_override"] == _RETIRED_PICK
    assert harness.builds[0]["model"] == _PROVIDER_DEFAULT
    await asyncio.sleep(0)
    forwarder = runner_native._AUTO_FORWARDER_TASKS[_SESSION_ID]
    assert not forwarder.done()
    harness.app_server.close.assert_not_awaited()


@pytest.mark.asyncio
async def test_closed_reset_client_keeps_successfully_launched_terminal(
    codex_launch_harness: _LaunchHarness,
) -> None:
    """A client closed during terminal startup cannot turn bookkeeping into launch failure."""
    harness = codex_launch_harness
    harness.seed_catalog([{"id": _PROVIDER_DEFAULT, "isDefault": True}])
    launch_terminal = harness.registry.launch_auxiliary_terminal.side_effect

    async def launch_and_close_client(**kwargs: Any) -> SessionResourceView:
        resource = await launch_terminal(**kwargs)
        await harness.server_client.aclose()
        return resource

    harness.registry.launch_auxiliary_terminal.side_effect = launch_and_close_client

    resource = await harness.launch()

    assert resource.id == "terminal_codex_main"
    assert harness.resets == []
    assert harness.notices == []
    assert harness.snapshot["model_override"] == _RETIRED_PICK
    assert harness.builds[0]["model"] == _PROVIDER_DEFAULT
    await asyncio.sleep(0)
    assert not runner_native._AUTO_FORWARDER_TASKS[_SESSION_ID].done()
    harness.app_server.close.assert_not_awaited()


@pytest.mark.asyncio
async def test_conditional_reset_still_propagates_cancellation(
    codex_launch_harness: _LaunchHarness,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Best-effort metadata handling must not swallow cancellation of its caller."""
    harness = codex_launch_harness
    monkeypatch.setattr(
        harness.server_client, "post", AsyncMock(side_effect=asyncio.CancelledError)
    )

    with pytest.raises(asyncio.CancelledError):
        await runner_native._clear_session_model_override(
            _SESSION_ID, harness.server_client, expected_model_override=_RETIRED_PICK
        )


@pytest.mark.asyncio
@pytest.mark.parametrize("stale", [False, True])
async def test_subscription_fallback_pins_only_fresh_account_default(
    stale: bool,
    codex_launch_harness: _LaunchHarness,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Native login pins only a fresh account default; an unconfirmed stale miss keeps the pick."""
    harness = codex_launch_harness

    def resolve_launch(
        *,
        model: str | None,
        spec: AgentSpec | None = None,
        terminal_launch_args: Sequence[str] = (),
    ) -> codex_app.NativeCodexLaunch:
        del spec, terminal_launch_args
        return codex_app.NativeCodexLaunch(
            config_overrides=['model_provider="openai"'], model=model, profile=None
        )

    monkeypatch.setattr(codex_app, "resolve_native_codex_launch", resolve_launch)
    harness.seed_catalog([{"id": "gpt-5.6-sol", "isDefault": True}], stale=stale)
    harness.probe.side_effect = RuntimeError("catalog temporarily unavailable")

    await harness.launch()

    assert harness.builds[0]["model"] == (_RETIRED_PICK if stale else "gpt-5.6-sol")
    assert harness.builds[0]["profile"] is None
    assert 'model_provider="openai"' in harness.builds[0]["extra_config_overrides"]
    assert harness.resets == ([] if stale else [{"expected_model_override": _RETIRED_PICK}])
    assert harness.notices == (
        [] if stale else [_unavailable_notice(_RETIRED_PICK, "gpt-5.6-sol")]
    )


@pytest.mark.asyncio
@pytest.mark.parametrize("preload_fails", [False, True])
async def test_resumed_fallback_resets_pick_only_if_preload_and_terminal_succeed(
    preload_fails: bool,
    codex_launch_harness: _LaunchHarness,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A failed known-thread preload must not discard the selection before launch."""
    harness = codex_launch_harness
    harness.snapshot["external_session_id"] = "019e96aa-0be2-7343-8d3b-6f914d60936c"
    harness.seed_catalog([{"id": _PROVIDER_DEFAULT, "isDefault": True}])
    preload = AsyncMock(side_effect=RuntimeError("preload unavailable") if preload_fails else None)
    monkeypatch.setattr(
        "omnigent.harnesses.codex_native.main._ensure_local_codex_resume_rollout", AsyncMock()
    )
    monkeypatch.setattr(codex_app, "preload_codex_thread_for_resume", preload)
    monkeypatch.setattr(runner_native, "_codex_forward_known_thread", AsyncMock())

    if preload_fails:
        with pytest.raises(RuntimeError, match="preload unavailable"):
            await harness.launch()
        harness.app_server.close.assert_awaited_once()
        harness.registry.launch_auxiliary_terminal.assert_not_awaited()
    else:
        await harness.launch()
        harness.registry.launch_auxiliary_terminal.assert_awaited_once()

    preload.assert_awaited_once()
    assert harness.builds[0]["model"] == _PROVIDER_DEFAULT
    assert harness.resets == (
        [] if preload_fails else [{"expected_model_override": _RETIRED_PICK}]
    )


_RESUMED_THREAD = "019e96aa-0be2-7343-8d3b-6f914d60936d"


async def _launch_from_init_envelope(
    harness: _LaunchHarness,
    *,
    pick: str | None,
    reported_model: str,
    external_session_id: str | None,
) -> None:
    """Launch with the runner init envelope, the snapshot production sends."""
    from omnigent.runner.session_init_protocol import (
        SESSION_INIT_PROTOCOL_VERSION,
        RunnerSessionInitEnvelope,
        RunnerSessionInitSnapshot,
    )

    await runner_native._auto_create_codex_terminal(
        _SESSION_ID,
        harness.registry,
        lambda _sid, _event: None,
        agent_spec=harness.agent_spec,
        server_client=harness.server_client,
        session_init=RunnerSessionInitEnvelope(
            protocol_version=SESSION_INIT_PROTOCOL_VERSION,
            server_version="test",
            session_id=_SESSION_ID,
            agent_id="agent",
            snapshot=RunnerSessionInitSnapshot(
                created_at=0,
                updated_at=0,
                workspace=None,
                terminal_launch_args=None,
                model_override=pick,
                reported_model=reported_model,
                external_session_id=external_session_id,
                reasoning_effort=None,
                labels={},
                harness_override=None,
                cost_control_mode_override=None,
            ),
        ),
    )


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("pick", "reported_model", "expected_model"),
    [
        (None, "gpt-6.1-sol", "gpt-6.1-sol"),
        (None, "system.ai.gpt-6-1-sol", "gpt-6.1-sol"),
        (None, "gpt-5.4-retired", "gpt-6-astra"),
        # An unavailable explicit pick keeps falling back to the catalog default.
        (_RETIRED_PICK, "gpt-6.1-sol", "gpt-6-astra"),
    ],
    ids=["listed", "gateway-spelling", "unlisted", "unavailable-pick"],
)
async def test_default_resume_keeps_the_reported_model(
    pick: str | None,
    reported_model: str,
    expected_model: str,
    codex_launch_harness: _LaunchHarness,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A Default resume runs on the model the session last reported, not the catalog default."""
    harness = codex_launch_harness
    harness.use_real_launch_building(monkeypatch)
    harness.snapshot["model_override"] = pick
    harness.seed_catalog([{"id": "gpt-6-astra", "isDefault": True}, {"id": "gpt-6.1-sol"}])
    monkeypatch.setattr(
        "omnigent.harnesses.codex_native.main._ensure_local_codex_resume_rollout", AsyncMock()
    )
    monkeypatch.setattr(codex_app, "preload_codex_thread_for_resume", AsyncMock())
    monkeypatch.setattr(runner_native, "_codex_forward_known_thread", AsyncMock())

    await _launch_from_init_envelope(
        harness, pick=pick, reported_model=reported_model, external_session_id=_RESUMED_THREAD
    )

    assert f"model={json.dumps(expected_model)}" in harness.servers[0].config_overrides
    assert harness.resets == ([{"expected_model_override": pick}] if pick else [])


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("reported_model", "listed_ids", "expected_model"),
    [
        # The reported id moves across the system.ai boundary to its unique namesake.
        (
            "system.ai.gpt-6-2-sol",
            ["main.default.gpt-6-2-sol"],
            "main.default.gpt-6-2-sol",
        ),
        ("main.default.gpt-6-2-sol", ["system.ai.gpt-6-2-sol"], "system.ai.gpt-6-2-sol"),
        # Two custom namespaces make the namesake ambiguous, so the catalog default runs.
        (
            "system.ai.gpt-6-2-sol",
            ["main.default.gpt-6-2-sol", "other.schema.gpt-6-2-sol"],
            "gpt-6-astra",
        ),
        ("system.ai.gpt-6-2-sol", ["system.ai.gpt-6-2-sol"], "system.ai.gpt-6-2-sol"),
    ],
    ids=["system-to-custom", "custom-to-system", "conflicting-custom", "same-model"],
)
async def test_default_resume_keeps_the_reported_model_across_the_catalog_boundary(
    reported_model: str,
    listed_ids: list[str],
    expected_model: str,
    codex_launch_harness: _LaunchHarness,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A Default resume keeps its reported model under the other catalog namespace."""
    harness = codex_launch_harness
    harness.use_real_launch_building(monkeypatch)
    harness.seed_catalog(
        [{"id": "gpt-6-astra", "isDefault": True}] + [{"id": i} for i in listed_ids]
    )
    monkeypatch.setattr(
        "omnigent.harnesses.codex_native.main._ensure_local_codex_resume_rollout", AsyncMock()
    )
    monkeypatch.setattr(codex_app, "preload_codex_thread_for_resume", AsyncMock())
    monkeypatch.setattr(runner_native, "_codex_forward_known_thread", AsyncMock())

    await _launch_from_init_envelope(
        harness, pick=None, reported_model=reported_model, external_session_id=_RESUMED_THREAD
    )

    assert f"model={json.dumps(expected_model)}" in harness.servers[0].config_overrides
    assert harness.resets == []


@pytest.mark.asyncio
async def test_default_resume_on_a_stale_list_launches_bare(
    codex_launch_harness: _LaunchHarness, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A stale list cannot vouch for the reported model, so the resume launches bare."""
    harness = codex_launch_harness
    harness.use_real_launch_building(monkeypatch)
    harness.seed_catalog(
        [{"id": "gpt-6-astra", "isDefault": True}, {"id": "gpt-6.1-sol"}], stale=True
    )
    monkeypatch.setattr(
        "omnigent.harnesses.codex_native.main._ensure_local_codex_resume_rollout", AsyncMock()
    )
    monkeypatch.setattr(codex_app, "preload_codex_thread_for_resume", AsyncMock())
    monkeypatch.setattr(runner_native, "_codex_forward_known_thread", AsyncMock())

    await _launch_from_init_envelope(
        harness, pick=None, reported_model="gpt-6.1-sol", external_session_id=_RESUMED_THREAD
    )

    assert not any(
        override.startswith("model=") for override in harness.servers[0].config_overrides
    )


@pytest.mark.asyncio
async def test_default_new_session_ignores_a_reported_model(
    codex_launch_harness: _LaunchHarness, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Only a resume relaunches on the reported model; a new thread keeps the catalog default."""
    harness = codex_launch_harness
    harness.use_real_launch_building(monkeypatch)
    harness.seed_catalog([{"id": "gpt-6-astra", "isDefault": True}, {"id": "gpt-6.1-sol"}])

    await _launch_from_init_envelope(
        harness, pick=None, reported_model="gpt-6.1-sol", external_session_id=None
    )

    assert 'model="gpt-6-astra"' in harness.servers[0].config_overrides


_FORK_PICK = "system.ai.gpt-6-1-sol"


def _seed_fork_source(harness: _LaunchHarness, *, source_model: str, carry_history: bool) -> None:
    """Make the launch a fork onto ``_FORK_PICK`` of a same-host source rollout."""
    source_thread = "019e96aa-0be2-7343-8d3b-6f914d60936b"
    harness.snapshot["model_override"] = _FORK_PICK
    harness.snapshot["labels"] = {
        "omnigent.fork.source_id": "conv_source",
        "omnigent.fork.source_external_session_id": source_thread,
        **({"omnigent.fork.carry_history": "1"} if carry_history else {}),
    }
    harness.seed_catalog([{"id": "gpt-6.1-sol", "isDefault": True}])
    source_home = codex_native_bridge.codex_home_for_bridge_dir(
        codex_native_bridge.bridge_dir_for_bridge_id("conv_source")
    )
    rollout_dir = source_home / "sessions" / "2026" / "10" / "15"
    rollout_dir.mkdir(parents=True)
    turn = {"turn_id": "turn_1", "cwd": "/repo", "model": source_model}
    (rollout_dir / f"rollout-2026-10-15T16-28-06-{source_thread}.jsonl").write_text(
        json.dumps({"type": "session_meta", "payload": {"id": source_thread, "cwd": "/repo"}})
        + "\n"
        + json.dumps({"type": "turn_context", "payload": turn})
        + "\n",
        encoding="utf-8",
    )


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("source_model", "carry_history", "rebuilt"),
    [
        ("system.ai.gpt-6-astra", True, True),
        ("gpt-6.1-sol", True, False),
        # Without the item rebuild, the clone is the only way to carry the history.
        ("system.ai.gpt-6-astra", False, False),
    ],
    ids=["source-on-other-model", "source-on-fork-model", "no-history-rebuild"],
)
async def test_fork_onto_another_model_rebuilds_history_instead_of_cloning(
    source_model: str,
    carry_history: bool,
    rebuilt: bool,
    codex_launch_harness: _LaunchHarness,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A fork whose model differs from the source's last turn is rebuilt from items."""
    harness = codex_launch_harness
    _seed_fork_source(harness, source_model=source_model, carry_history=carry_history)
    rebuild = AsyncMock(
        side_effect=lambda *_args, **kwargs: kwargs["codex_home"] / "rebuilt.jsonl"
    )
    monkeypatch.setattr(
        "omnigent.harnesses.codex_native.main._ensure_local_codex_resume_rollout", rebuild
    )
    preload = AsyncMock()
    monkeypatch.setattr(codex_app, "preload_codex_thread_for_resume", preload)
    monkeypatch.setattr(runner_native, "_codex_forward_known_thread", AsyncMock())

    await harness.launch()

    assert harness.builds[0]["model"] == _FORK_PICK
    assert rebuild.await_count == (1 if rebuilt else 0)
    clone_home = harness.builds[0]["codex_home"]
    assert bool(list(clone_home.glob("sessions/**/rollout-*.jsonl"))) is not rebuilt
    preload.assert_awaited_once()


@pytest.mark.asyncio
async def test_fork_onto_another_model_fails_when_its_history_cannot_be_rebuilt(
    codex_launch_harness: _LaunchHarness, monkeypatch: pytest.MonkeyPatch
) -> None:
    """The declined clone leaves only the rebuild, so a fresh launch would drop the history."""
    from omnigent.harnesses.codex_native.main import _CodexResumeHistoryUnavailableError

    harness = codex_launch_harness
    _seed_fork_source(harness, source_model="system.ai.gpt-6-astra", carry_history=True)
    monkeypatch.setattr(
        "omnigent.harnesses.codex_native.main._ensure_local_codex_resume_rollout",
        AsyncMock(side_effect=_CodexResumeHistoryUnavailableError("history returned 503")),
    )

    with pytest.raises(_CodexResumeHistoryUnavailableError, match="503"):
        await harness.launch()

    harness.registry.launch_auxiliary_terminal.assert_not_awaited()


@pytest.mark.asyncio
async def test_first_message_does_not_reintroduce_retired_prelaunch_override(
    codex_launch_harness: _LaunchHarness,
) -> None:
    """An ordinary queued message keeps the working fallback even with an old snapshot."""
    from omnigent._wrapper_labels import CODEX_NATIVE_WRAPPER_VALUE, WRAPPER_LABEL_KEY
    from omnigent.entities.conversation import Conversation
    from omnigent.runtime.harnesses._scaffold import MessageEvent
    from omnigent.server.routes._sessions.orchestration import _build_native_terminal_message_event
    from omnigent.server.schemas import SessionEventInput

    harness = codex_launch_harness
    stale_snapshot = Conversation(
        id=_SESSION_ID,
        created_at=0,
        updated_at=0,
        root_conversation_id=_SESSION_ID,
        agent_id="test-codex-agent",
        labels={WRAPPER_LABEL_KEY: CODEX_NATIVE_WRAPPER_VALUE},
        model_override=harness.snapshot["model_override"],
    )
    harness.seed_catalog([{"id": _PROVIDER_DEFAULT, "isDefault": True}])

    await harness.launch()
    message = _build_native_terminal_message_event(
        stale_snapshot,
        SessionEventInput(
            type="message",
            data={"role": "user", "content": [{"type": "input_text", "text": "continue"}]},
        ),
    )
    request = MessageEvent.model_validate(message).to_create_request()

    assert harness.builds[0]["model"] == _PROVIDER_DEFAULT
    assert harness.resets == [{"expected_model_override": _RETIRED_PICK}]
    assert "model_override" not in message
    assert request.model_override is None


@pytest.mark.asyncio
@pytest.mark.parametrize("pause_at", ["reprobe", "terminal"])
async def test_newer_pick_survives_reset_after_slow_fallback_launch(
    pause_at: str, codex_launch_harness: _LaunchHarness
) -> None:
    """Fallback only retires its original rejected pick, never a newer user selection."""
    harness = codex_launch_harness
    new_pick = "gpt-5.6-sol"
    rows = [{"id": _PROVIDER_DEFAULT, "isDefault": True}, {"id": new_pick}]
    harness.seed_catalog(rows, stale=pause_at == "reprobe")
    paused = asyncio.Event()
    release = asyncio.Event()

    async def delayed_probe(**_kwargs: Any) -> list[dict[str, Any]]:
        paused.set()
        await release.wait()
        return rows

    original_terminal_launch = harness.registry.launch_auxiliary_terminal.side_effect

    async def delayed_terminal(**kwargs: Any) -> SessionResourceView:
        paused.set()
        await release.wait()
        return await original_terminal_launch(**kwargs)

    if pause_at == "reprobe":
        harness.probe.side_effect = delayed_probe
    else:
        harness.registry.launch_auxiliary_terminal.side_effect = delayed_terminal
    launch = asyncio.create_task(harness.launch())
    try:
        await asyncio.wait_for(paused.wait(), timeout=2.0)
        assert not launch.done()
        harness.snapshot["model_override"] = new_pick
    finally:
        release.set()
        await launch

    assert harness.snapshot["model_override"] == new_pick
    assert harness.resets == [{"expected_model_override": _RETIRED_PICK}]
    assert harness.builds[0]["model"] == _PROVIDER_DEFAULT


@pytest.mark.asyncio
async def test_pick_launches_on_its_qualified_namesake(
    codex_launch_harness: _LaunchHarness, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A unique namesake launches with the listed model in the server's real config."""
    harness = codex_launch_harness
    pick = "system.ai.gpt-6-1-sol"
    namesake = "my_catalog.my_schema.gpt-6-1-sol"
    harness.use_real_launch_building(monkeypatch)
    harness.snapshot["model_override"] = pick
    harness.seed_catalog([{"id": namesake, "isDefault": True}])

    await harness.launch()

    expected = _REAL_RESOLVE_NATIVE_CODEX_LAUNCH(model=namesake, spec=harness.agent_spec)
    overrides = harness.servers[0].config_overrides
    assert expected.config_overrides, "the provider must contribute overrides"
    assert set(expected.config_overrides) <= set(overrides)
    assert f"model={json.dumps(namesake)}" in overrides
    assert all(pick not in override for override in overrides)
    assert harness.builds[0]["model"] == namesake
    assert harness.resets == []
    assert harness.notices == []
    harness.probe.assert_not_awaited()


@pytest.mark.asyncio
@pytest.mark.parametrize("refresh", ["namesake-listed", "error"])
async def test_stale_qualified_namesake_waits_for_fresh_catalog(
    refresh: str, codex_launch_harness: _LaunchHarness, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A fresh listing replaces a stale namesake; a failed refresh keeps the stale catalog."""
    harness = codex_launch_harness
    harness.use_real_launch_building(monkeypatch)
    pick = "system.ai.gpt-6-1-sol"
    stale_namesake = "my_catalog.my_schema.gpt-6-1-sol"
    fresh_namesake = "other_catalog.other_schema.gpt-6-1-sol"
    harness.snapshot["model_override"] = pick
    stale_rows = [{"id": stale_namesake, "isDefault": True}]
    fingerprint = harness.seed_catalog(stale_rows, stale=True)
    fresh_rows = [{"id": fresh_namesake, "isDefault": True}]
    if refresh == "error":
        harness.probe.side_effect = RuntimeError("catalog temporarily unavailable")
    else:
        harness.probe.return_value = fresh_rows

    await harness.launch()

    harness.probe.assert_awaited_once()
    expected_model = fresh_namesake if refresh == "namesake-listed" else pick
    assert harness.builds[0]["model"] == expected_model
    assert f"model={json.dumps(expected_model)}" in harness.servers[0].config_overrides
    assert harness.resets == []
    assert harness.notices == []
    stored = model_catalog_store.read_catalog("codex-native", fingerprint)
    assert stored == (stale_rows if refresh == "error" else fresh_rows)


@pytest.mark.asyncio
async def test_back_to_back_profile_launches_without_an_override_list_the_workspace_once(
    codex_launch_harness: _LaunchHarness,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Two profile launches with no override share one workspace listing across builds."""
    harness = codex_launch_harness
    assert isinstance(harness.agent_spec, AgentSpec)
    harness.agent_spec.executor.config["profile"] = "session-provider"
    harness.snapshot["model_override"] = None
    harness.use_real_launch_building(monkeypatch)
    # The profile's provider overrides are rejected by the remote-TUI argv builder,
    # which runs after the builder; the argv itself is not under test here.
    monkeypatch.setattr(
        codex_app,
        "build_codex_remote_args",
        lambda **_kwargs: ["--remote", "ws://runner.test"],
    )
    requests: list[httpx.Request] = []

    def answer(request: httpx.Request) -> httpx.Response:
        requests.append(request)
        service = {
            "name": "model-services/system.ai.gpt-6-2-sol",
            "supported_api_types": ["codex/v1/responses"],
        }
        return httpx.Response(200, json={"model_services": [service]})

    transport = httpx.MockTransport(answer)
    real_client = httpx.Client
    monkeypatch.setattr(
        httpx, "Client", lambda **kwargs: real_client(**{**kwargs, "transport": transport})
    )
    monkeypatch.setattr(
        "omnigent.models.databricks_model_discovery.discover_databricks_codex_models",
        _REAL_DISCOVER_CODEX_MODELS,
    )

    await harness.launch()
    registry = SessionResourceRegistry()
    registry.set_client_surface(_SESSION_ID, "desktop")
    terminal = SessionResourceView(
        id="terminal_codex_main", type="terminal", session_id=_SESSION_ID, name="Codex"
    )
    monkeypatch.setattr(registry, "launch_auxiliary_terminal", AsyncMock(return_value=terminal))
    harness.registry = registry
    await harness.launch()

    assert len(requests) == 1
    assert [build["servable_models"] for build in harness.builds] == [
        ("system.ai.gpt-6-2-sol",),
        ("system.ai.gpt-6-2-sol",),
    ]
    # The real builder pins the workspace's newest servable model on each launch.
    for server in harness.servers:
        assert 'model="system.ai.gpt-6-2-sol"' in server.config_overrides


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("served", "kept"),
    [
        pytest.param(
            ("system.ai.gpt-6-2-sol", "system.ai.gpt-5-5"), True, id="workspace-serves-pick"
        ),
        pytest.param(("system.ai.gpt-5-5",), False, id="workspace-dropped-pick"),
    ],
)
async def test_fresh_stored_profile_list_is_confirmed_once_before_retiring_a_pick(
    served: tuple[str, ...],
    kept: bool,
    codex_launch_harness: _LaunchHarness,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A fresh stored list that lacks the pick is re-listed once before the pick is retired."""
    harness = codex_launch_harness
    assert isinstance(harness.agent_spec, AgentSpec)
    harness.agent_spec.executor.config["profile"] = "session-provider"
    harness.use_real_launch_building(monkeypatch)
    monkeypatch.setattr(
        codex_app,
        "build_codex_remote_args",
        lambda **_kwargs: ["--remote", "ws://runner.test"],
    )
    pick = "system.ai.gpt-6-2-sol"
    harness.snapshot["model_override"] = pick
    model_catalog_store.write_catalog(
        "codex-native-databricks-profile",
        model_catalog_store.fingerprint_of("session-provider", "https://workspace.example.com"),
        [{"id": "system.ai.gpt-5-5", "model": "system.ai.gpt-5-5", "isDefault": True}],
    )
    requests: list[httpx.Request] = []

    def answer(request: httpx.Request) -> httpx.Response:
        requests.append(request)
        services = [
            {"name": f"model-services/{model}", "supported_api_types": ["codex/v1/responses"]}
            for model in served
        ]
        return httpx.Response(200, json={"model_services": services})

    transport = httpx.MockTransport(answer)
    real_client = httpx.Client
    monkeypatch.setattr(
        httpx, "Client", lambda **kwargs: real_client(**{**kwargs, "transport": transport})
    )
    monkeypatch.setattr(
        "omnigent.models.databricks_model_discovery.discover_databricks_codex_models",
        _REAL_DISCOVER_CODEX_MODELS,
    )

    await harness.launch()

    assert len(requests) == 1
    assert harness.builds[0]["model"] == (pick if kept else "system.ai.gpt-5-5")
    assert (
        f'model="{pick if kept else "system.ai.gpt-5-5"}"' in harness.servers[0].config_overrides
    )
    if kept:
        assert harness.resets == []
        assert harness.notices == []
        assert harness.snapshot["model_override"] == pick
    else:
        assert harness.resets == [{"expected_model_override": pick}]
    harness.probe.assert_not_awaited()


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("served", "expected_servable", "expected_stored"),
    [
        pytest.param(None, (), "kept", id="confirmation-failed-no-cache-pins-default"),
        pytest.param((), (), [], id="confirmation-empty-pins-default"),
    ],
)
async def test_unconfirmed_stored_list_hands_the_builder_no_ids(
    served: tuple[str, ...] | None,
    expected_servable: tuple[str, ...] | None,
    expected_stored: list[dict[str, object]] | str,
    codex_launch_harness: _LaunchHarness,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A pick the stored list lacks is confirmed live; a failed confirmation gives no ids."""
    harness = codex_launch_harness
    harness.routing["databricks_profile"] = True
    pick = "system.ai.gpt-6-2-sol"
    harness.snapshot["model_override"] = pick
    fingerprint = model_catalog_store.fingerprint_of(
        "session-provider", "https://workspace.example.com"
    )
    stored = [{"id": "system.ai.gpt-5-5", "model": "system.ai.gpt-5-5", "isDefault": True}]
    model_catalog_store.write_catalog("codex-native-databricks-profile", fingerprint, stored)
    requests: list[httpx.Request] = []

    def answer(request: httpx.Request) -> httpx.Response:
        requests.append(request)
        if served is None:
            return httpx.Response(500, json={"error_code": "INTERNAL_ERROR"})
        services = [
            {"name": f"model-services/{model}", "supported_api_types": ["codex/v1/responses"]}
            for model in served
        ]
        return httpx.Response(200, json={"model_services": services})

    transport = httpx.MockTransport(answer)
    real_client = httpx.Client
    monkeypatch.setattr(
        httpx, "Client", lambda **kwargs: real_client(**{**kwargs, "transport": transport})
    )
    monkeypatch.setattr(
        "omnigent.models.databricks_model_discovery.discover_databricks_codex_models",
        _REAL_DISCOVER_CODEX_MODELS,
    )

    await harness.launch()

    assert len(requests) == 1
    assert harness.builds[0]["servable_models"] == expected_servable
    expected = stored if expected_stored == "kept" else expected_stored
    assert (
        model_catalog_store.read_catalog("codex-native-databricks-profile", fingerprint)
        == expected
    )
    assert harness.resets == []


@pytest.mark.asyncio
async def test_unpinned_profile_launch_whose_listing_fails_lists_once(
    codex_launch_harness: _LaunchHarness,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A failed profile listing with no cached copy costs one listing; the builder gets no ids."""
    harness = codex_launch_harness
    assert isinstance(harness.agent_spec, AgentSpec)
    harness.agent_spec.executor.config["profile"] = "session-provider"
    harness.snapshot["model_override"] = None
    harness.use_real_launch_building(monkeypatch)
    monkeypatch.setattr(
        codex_app,
        "build_codex_remote_args",
        lambda **_kwargs: ["--remote", "ws://runner.test"],
    )
    requests: list[httpx.Request] = []

    def answer(request: httpx.Request) -> httpx.Response:
        requests.append(request)
        return httpx.Response(500, json={"error_code": "INTERNAL_ERROR"})

    transport = httpx.MockTransport(answer)
    real_client = httpx.Client
    monkeypatch.setattr(
        httpx, "Client", lambda **kwargs: real_client(**{**kwargs, "transport": transport})
    )
    monkeypatch.setattr(
        "omnigent.models.databricks_model_discovery.discover_databricks_codex_models",
        _REAL_DISCOVER_CODEX_MODELS,
    )

    # The test environment ships no bundled catalog, so the builder's default resolution
    # raises after the one listing; with a catalog it pins the bundled default.
    with pytest.raises(ModelResolutionError, match="no compatible model resolved"):
        await harness.launch()

    assert len(requests) == 1
    assert harness.builds[0]["servable_models"] == ()


@pytest.mark.asyncio
@pytest.mark.parametrize("stale", [True, False], ids=["stale-empty", "fresh-empty"])
async def test_stored_empty_profile_list_is_refreshed_only_when_stale(
    stale: bool,
    codex_launch_harness: _LaunchHarness,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A stale empty stored list is re-listed before an alias resolves; a fresh one stands."""
    harness = codex_launch_harness
    assert isinstance(harness.agent_spec, AgentSpec)
    harness.agent_spec.executor.config["profile"] = "session-provider"
    harness.use_real_launch_building(monkeypatch)
    monkeypatch.setattr(
        codex_app,
        "build_codex_remote_args",
        lambda **_kwargs: ["--remote", "ws://runner.test"],
    )
    pick = "databricks-gpt-6-2-sol"
    canonical = "system.ai.gpt-6-2-sol"
    harness.snapshot["model_override"] = pick
    fingerprint = model_catalog_store.fingerprint_of(
        "session-provider", "https://workspace.example.com"
    )
    model_catalog_store.write_catalog("codex-native-databricks-profile", fingerprint, [])
    if stale:
        old = time.time() - model_catalog_store.CATALOG_STALE_AFTER_S - 60
        path = model_catalog_store.catalog_path("codex-native-databricks-profile", fingerprint)
        os.utime(path, (old, old))
    requests: list[httpx.Request] = []

    def answer(request: httpx.Request) -> httpx.Response:
        requests.append(request)
        service = {
            "name": f"model-services/{canonical}",
            "supported_api_types": ["codex/v1/responses"],
        }
        return httpx.Response(200, json={"model_services": [service]})

    transport = httpx.MockTransport(answer)
    real_client = httpx.Client
    monkeypatch.setattr(
        httpx, "Client", lambda **kwargs: real_client(**{**kwargs, "transport": transport})
    )
    monkeypatch.setattr(
        "omnigent.models.databricks_model_discovery.discover_databricks_codex_models",
        _REAL_DISCOVER_CODEX_MODELS,
    )

    await harness.launch()

    if not stale:
        # A fresh empty list is authoritative: no listing, and the builder gets no ids.
        assert requests == []
        assert harness.builds[0]["servable_models"] == ()
        assert f'model="{canonical}"' not in harness.servers[0].config_overrides
        assert harness.resets == []
        return
    assert len(requests) == 1
    assert harness.builds[0]["servable_models"] == (canonical,)
    assert f'model="{canonical}"' in harness.servers[0].config_overrides
    assert harness.resets == []
    assert harness.notices == []
    assert harness.snapshot["model_override"] == pick
    stored = model_catalog_store.read_catalog("codex-native-databricks-profile", fingerprint)
    assert [row["id"] for row in stored or []] == [canonical]


@pytest.mark.asyncio
async def test_profile_repointed_before_build_pins_only_its_new_workspace_model(
    codex_launch_harness: _LaunchHarness,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A profile repointed after its listing lists the new workspace, not the old one's model."""
    harness = codex_launch_harness
    assert isinstance(harness.agent_spec, AgentSpec)
    harness.agent_spec.executor.config["profile"] = "session-provider"
    harness.snapshot["model_override"] = None
    harness.use_real_launch_building(monkeypatch)
    monkeypatch.setattr(
        codex_app,
        "build_codex_remote_args",
        lambda **_kwargs: ["--remote", "ws://runner.test"],
    )
    databrickscfg = Path(os.environ["DATABRICKS_CONFIG_FILE"])
    served_by_host = {
        "workspace.example.com": ("system.ai.gpt-6-2-sol",),
        "other.example.com": ("system.ai.gpt-5-5",),
    }
    requests: list[httpx.Request] = []

    def answer(request: httpx.Request) -> httpx.Response:
        requests.append(request)
        if request.url.host == "workspace.example.com":
            # The profile moves to the other workspace right after its first listing.
            databrickscfg.write_text("[session-provider]\nhost = https://other.example.com\n")
        services = [
            {"name": f"model-services/{model}", "supported_api_types": ["codex/v1/responses"]}
            for model in served_by_host[request.url.host]
        ]
        return httpx.Response(200, json={"model_services": services})

    transport = httpx.MockTransport(answer)
    real_client = httpx.Client
    monkeypatch.setattr(
        httpx, "Client", lambda **kwargs: real_client(**{**kwargs, "transport": transport})
    )
    monkeypatch.setattr(
        "omnigent.models.databricks_model_discovery.discover_databricks_codex_models",
        _REAL_DISCOVER_CODEX_MODELS,
    )

    await harness.launch()

    # The first workspace's listing names its model; the builder must list the new one.
    assert [request.url.host for request in requests] == [
        "workspace.example.com",
        "other.example.com",
    ]
    assert 'model="system.ai.gpt-5-5"' in harness.servers[0].config_overrides
    assert 'model="system.ai.gpt-6-2-sol"' not in harness.servers[0].config_overrides


@pytest.mark.asyncio
async def test_stale_profile_list_whose_refresh_failed_is_not_listed_again(
    codex_launch_harness: _LaunchHarness,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A stale stored list whose background refresh already failed is served without re-listing."""
    harness = codex_launch_harness
    assert isinstance(harness.agent_spec, AgentSpec)
    harness.agent_spec.executor.config["profile"] = "session-provider"
    harness.use_real_launch_building(monkeypatch)
    monkeypatch.setattr(
        codex_app,
        "build_codex_remote_args",
        lambda **_kwargs: ["--remote", "ws://runner.test"],
    )
    pick = "system.ai.gpt-6-2-sol"
    harness.snapshot["model_override"] = pick
    fingerprint = model_catalog_store.fingerprint_of(
        "session-provider", "https://workspace.example.com"
    )
    stored = [{"id": pick, "model": pick, "isDefault": True}]
    model_catalog_store.write_catalog("codex-native-databricks-profile", fingerprint, stored)
    old = time.time() - model_catalog_store.CATALOG_STALE_AFTER_S - 60
    path = model_catalog_store.catalog_path("codex-native-databricks-profile", fingerprint)
    os.utime(path, (old, old))
    requests: list[httpx.Request] = []

    def answer(request: httpx.Request) -> httpx.Response:
        requests.append(request)
        return httpx.Response(500, json={"error_code": "INTERNAL_ERROR"})

    transport = httpx.MockTransport(answer)
    real_client = httpx.Client
    monkeypatch.setattr(
        httpx, "Client", lambda **kwargs: real_client(**{**kwargs, "transport": transport})
    )
    monkeypatch.setattr(
        "omnigent.models.databricks_model_discovery.discover_databricks_codex_models",
        _REAL_DISCOVER_CODEX_MODELS,
    )
    # The stale-served list starts one background refresh. Let it fail before the launch
    # reaches the builder's ids, so the launch sees a refresh that already failed.
    startup_instructions = runner_native._native_startup_instructions

    async def after_refresh_settles(*args: Any, **kwargs: Any) -> Any:
        await poll_until_async(
            lambda: all(task.done() for task in model_catalog_store._inflight.values())
        )
        return await startup_instructions(*args, **kwargs)

    monkeypatch.setattr(runner_native, "_native_startup_instructions", after_refresh_settles)

    await harness.launch()

    assert len(requests) == 1
    assert harness.builds[0]["servable_models"] == (pick,)
    assert harness.resets == []
    assert harness.snapshot["model_override"] == pick
    assert (
        model_catalog_store.read_catalog("codex-native-databricks-profile", fingerprint) == stored
    )
