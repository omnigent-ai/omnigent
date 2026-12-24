"""Tests for pi-native model resolution from the agent spec.

``_pi_native_model_from_spec`` is the seam that turns a session's
``executor.model`` (set via a config.yaml ``model:`` key) into the model
threaded into ``resolve_pi_native_provider(model=...)`` — which renders it
into the runner-owned Pi ``models.json`` (and the appended ``--model``).

Unlike cursor-native, a gateway-routed id (``databricks-*``) is KEPT: the
runner-owned Pi process routes through the Databricks Unity Gateway, whose
``models.json`` selects the model by its gateway id.
"""

from __future__ import annotations

import json
import os
import shlex
import shutil
from dataclasses import replace
from pathlib import Path
from typing import Any

import httpx
import pytest

from omnigent.entities.session_resources import SessionResourceView
from omnigent.runner.native.orchestration import (
    ResolvedSpec,
    _auto_create_pi_terminal,
    _pi_native_model_from_spec,
)
from omnigent.runner.resource_registry import SessionResourceRegistry
from omnigent.spec.types import AgentSpec, ExecutorSpec
from tests._helpers.pi_native import seed_pi_own_login_catalog
from tests._helpers.polling import poll_until_async


def _spec(model: str | None) -> AgentSpec:
    """Build a minimal agent spec carrying *model* on its executor block."""
    return AgentSpec(spec_version=1, name="pi", executor=ExecutorSpec(model=model))


def test_pi_native_model_passthrough() -> None:
    """A pinned model id is returned verbatim."""
    assert _pi_native_model_from_spec(_spec("databricks-claude-opus-4-7")) == (
        "databricks-claude-opus-4-7"
    )


def test_pi_native_model_keeps_gateway_id() -> None:
    """Gateway-routed ids are usable here (Pi routes through the gateway)."""
    assert _pi_native_model_from_spec(_spec("databricks-claude-sonnet-4-6")) == (
        "databricks-claude-sonnet-4-6"
    )
    assert _pi_native_model_from_spec(_spec("openai/gpt-4o")) == "openai/gpt-4o"


def test_pi_native_model_no_pin_returns_none() -> None:
    """No model declared → None (Pi keeps the provider's default model)."""
    assert _pi_native_model_from_spec(_spec(None)) is None
    assert _pi_native_model_from_spec(_spec("")) is None


def test_pi_native_model_none_spec() -> None:
    """A missing spec yields no model override."""
    assert _pi_native_model_from_spec(None) is None


def test_pi_native_model_from_resolved_spec_wrapper() -> None:
    """The model is read through a ``ResolvedSpec`` wrapper too."""
    wrapped = ResolvedSpec(spec=_spec("databricks-claude-opus-4-7"), workdir=Path("/tmp"))
    assert _pi_native_model_from_spec(wrapped) == "databricks-claude-opus-4-7"


def _key_provider_config() -> dict[str, Any]:
    """A key-kind anthropic provider config (Pi's native surface)."""
    return {
        "providers": {
            "anthropic": {
                "kind": "key",
                "default": True,
                "anthropic": {
                    "base_url": "https://api.anthropic.com",
                    "api_key": "sk-test-literal",
                    "models": {"default": "claude-sonnet-4-6"},
                },
            }
        }
    }


@pytest.mark.asyncio
@pytest.mark.parametrize("auth_path", [None, "absolute", "relative"])
async def test_auto_create_pi_terminal_threads_spec_model_into_models_json(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    auth_path: str | None,
) -> None:
    """End-to-end: the spec's ``executor.model`` reaches the generated models.json.

    Drives ``_auto_create_pi_terminal`` with a spec pinning
    ``claude-opus-4-7`` and a key-kind provider whose family default is
    ``claude-sonnet-4-6``. The threaded override must win: the generated
    ``models.json`` selects ``claude-opus-4-7`` and the appended Pi
    ``--model`` arg reflects it. This is the runner-side seam the feature
    adds — without threading the spec model, the models.json would carry
    the family default instead.

    :param tmp_path: Temp dir backing the pi-native bridge root.
    :param monkeypatch: Pytest monkeypatch fixture.
    :returns: None.
    """
    import omnigent.harnesses.pi_native.bridge as pi_bridge
    import omnigent.harnesses.pi_native.credentials as creds
    from omnigent.runner.native.orchestration import _cancel_auto_forwarder_task

    cached_auth = auth_path is not None
    if cached_auth and (os.name != "posix" or shutil.which("node") is None):
        pytest.skip("the native Pi token cache requires POSIX and Node")

    session_id = "conv_pi_model_e2e"
    workspace = tmp_path / "workspace"
    workspace.mkdir()
    token_file = workspace / "token"
    token_file.write_text("cached-key")
    runner_dir = tmp_path / "runner"
    runner_dir.mkdir()
    (runner_dir / "token").write_text("wrong-runner-key")
    monkeypatch.chdir(runner_dir)
    # Redirect the bridge tree into tmp so the generated managed Pi config dir
    # (and its models.json) lands somewhere isolated and inspectable.
    monkeypatch.setattr(pi_bridge, "_BRIDGE_ROOT", tmp_path / "pi-native")
    monkeypatch.setenv("OMNIGENT_RUNNER_WORKSPACE", str(workspace))
    monkeypatch.setenv("RUNNER_SERVER_URL", "http://ap.example")
    monkeypatch.setattr("omnigent.runner._entry._make_auth_token_factory", lambda: None)
    # Resolve a Pi executable without requiring the real binary on PATH.
    monkeypatch.setattr(
        "omnigent.harnesses.pi_native.main.resolve_pi_executable", lambda: "/usr/bin/pi"
    )

    # ``resolve_pi_native_provider``'s default config_loader is bound at def
    # time, so inject the test config by patching the module symbol the runner
    # imports locally — recording the ``model`` kwarg it is called with.
    real_resolve = creds.resolve_pi_native_provider
    captured: dict[str, Any] = {}

    def _resolve_with_test_config(
        *, model: str | None = None, config_loader: Any = None, harness: str = "pi-native"
    ):
        captured["model"] = model
        provider = real_resolve(model=model, config_loader=_key_provider_config, harness=harness)
        assert provider is not None
        token_path = "token" if auth_path == "relative" else str(token_file)
        return (
            replace(
                provider,
                api_key=f"!cat {shlex.quote(token_path)}",
                auth_refresh_interval_ms=900_000,
            )
            if cached_auth
            else provider
        )

    monkeypatch.setattr(creds, "resolve_pi_native_provider", _resolve_with_test_config)

    class _SnapshotClient:
        """Fresh pi-native session snapshot (no launch args / external id)."""

        async def get(
            self, url: str, *, timeout: float, params: dict[str, str] | None = None
        ) -> httpx.Response:
            del url, timeout
            return httpx.Response(
                200,
                json={
                    "workspace": str(workspace),
                    "terminal_launch_args": None,
                    "external_session_id": None,
                },
                request=httpx.Request("GET", f"/v1/sessions/{session_id}"),
            )

    launched: dict[str, Any] = {}

    class _FakeResourceRegistry(SessionResourceRegistry):
        """Captures the launched terminal spec (args + env)."""

        terminal_registry = None

        async def launch_required_terminal(
            self,
            session_id: str,
            terminal_name: str,
            session_key: str,
            spec: Any,
            *,
            resource_role: str | None = None,
            parent_os_env: Any = None,
        ) -> SessionResourceView:
            del terminal_name, session_key, resource_role, parent_os_env
            launched["args"] = list(spec.args)
            launched["env"] = dict(spec.env)
            if cached_auth:
                auth_dir = Path(spec.env["OMNIGENT_PI_NATIVE_AUTH_DIR"])
                cache = next(auth_dir.glob("token-*.json"))
                cached = json.loads(cache.read_text())
                assert cached["token"] == "cached-key"
                token_file.write_text("refreshed-key")
                cached["expiresAt"] = 0
                cache.write_text(json.dumps(cached))
            return SessionResourceView(
                id="terminal_pi_main",
                type="terminal",
                session_id=session_id,
                name="pi",
            )

    spec = AgentSpec(
        spec_version=1,
        name="pi-model-e2e",
        executor=ExecutorSpec(
            type="omnigent",
            config={"harness": "pi-native"},
            model="claude-opus-4-7",
        ),
    )

    try:
        await _auto_create_pi_terminal(
            session_id,
            _FakeResourceRegistry(),  # type: ignore[arg-type]
            lambda _sid, _event: None,
            server_client=_SnapshotClient(),  # type: ignore[arg-type]
            agent_spec=spec,
        )
        if cached_auth:
            auth_dir = Path(launched["env"]["OMNIGENT_PI_NATIVE_AUTH_DIR"])
            cache = next(auth_dir.glob("token-*.json"))
            await poll_until_async(
                lambda: json.loads(cache.read_text())["token"] == "refreshed-key", timeout_s=5
            )
    finally:
        await _cancel_auto_forwarder_task(session_id)

    # The runner threaded the spec model into resolve_pi_native_provider.
    assert captured["model"] == "claude-opus-4-7"

    # The appended Pi args select the override, not the family default.
    args = launched["args"]
    assert "--model" in args
    assert args[args.index("--model") + 1] == "claude-opus-4-7"
    assert "--provider" in args

    # The managed config dir env was set and its models.json selects the override.
    agent_dir = Path(launched["env"]["PI_CODING_AGENT_DIR"])
    models = json.loads((agent_dir / "models.json").read_text(encoding="utf-8"))
    entry = models["providers"]["omnigent"]["models"][0]
    assert entry["id"] == "claude-opus-4-7"
    assert entry.get("reasoning") is True


@pytest.mark.asyncio
async def test_auto_create_pi_terminal_no_spec_model_uses_provider_default(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """With no spec model, the provider's family default is used (unchanged).

    Guards the ``None`` case: a spec without ``executor.model`` must leave
    Pi on the provider default (``claude-sonnet-4-6`` here), not break the
    launch.

    :param tmp_path: Temp dir backing the pi-native bridge root.
    :param monkeypatch: Pytest monkeypatch fixture.
    :returns: None.
    """
    import omnigent.harnesses.pi_native.bridge as pi_bridge
    import omnigent.harnesses.pi_native.credentials as creds

    session_id = "conv_pi_model_default"
    workspace = tmp_path / "workspace"
    workspace.mkdir()
    monkeypatch.setattr(pi_bridge, "_BRIDGE_ROOT", tmp_path / "pi-native")
    monkeypatch.setenv("OMNIGENT_RUNNER_WORKSPACE", str(workspace))
    monkeypatch.setenv("RUNNER_SERVER_URL", "http://ap.example")
    monkeypatch.setattr("omnigent.runner._entry._make_auth_token_factory", lambda: None)
    monkeypatch.setattr(
        "omnigent.harnesses.pi_native.main.resolve_pi_executable", lambda: "/usr/bin/pi"
    )

    real_resolve = creds.resolve_pi_native_provider
    captured: dict[str, Any] = {}

    def _resolve_with_test_config(
        *, model: str | None = None, config_loader: Any = None, harness: str = "pi-native"
    ):
        captured["model"] = model
        return real_resolve(model=model, config_loader=_key_provider_config, harness=harness)

    monkeypatch.setattr(creds, "resolve_pi_native_provider", _resolve_with_test_config)

    class _SnapshotClient:
        async def get(
            self, url: str, *, timeout: float, params: dict[str, str] | None = None
        ) -> httpx.Response:
            del url, timeout
            return httpx.Response(
                200,
                json={
                    "workspace": str(workspace),
                    "terminal_launch_args": None,
                    "external_session_id": None,
                },
                request=httpx.Request("GET", f"/v1/sessions/{session_id}"),
            )

    launched: dict[str, Any] = {}

    class _FakeResourceRegistry(SessionResourceRegistry):
        terminal_registry = None

        async def launch_required_terminal(
            self,
            session_id: str,
            terminal_name: str,
            session_key: str,
            spec: Any,
            *,
            resource_role: str | None = None,
            parent_os_env: Any = None,
        ) -> SessionResourceView:
            del terminal_name, session_key, resource_role, parent_os_env
            launched["args"] = list(spec.args)
            launched["env"] = dict(spec.env)
            return SessionResourceView(
                id="terminal_pi_main",
                type="terminal",
                session_id=session_id,
                name="pi",
            )

    spec = AgentSpec(
        spec_version=1,
        name="pi-default",
        executor=ExecutorSpec(type="omnigent", config={"harness": "pi-native"}),
    )

    await _auto_create_pi_terminal(
        session_id,
        _FakeResourceRegistry(),  # type: ignore[arg-type]
        lambda _sid, _event: None,
        server_client=_SnapshotClient(),  # type: ignore[arg-type]
        agent_spec=spec,
    )

    assert captured["model"] is None
    agent_dir = Path(launched["env"]["PI_CODING_AGENT_DIR"])
    models = json.loads((agent_dir / "models.json").read_text(encoding="utf-8"))
    entry = models["providers"]["omnigent"]["models"][0]
    assert entry["id"] == "claude-sonnet-4-6"
    assert entry.get("reasoning") is True


async def _launch_pi_with_tunnel_token(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, session_id: str
) -> dict[str, Any]:
    """Launch a Pi terminal with a tunnel binding token; return its extension config."""
    import omnigent.harnesses.pi_native.bridge as pi_bridge
    import omnigent.harnesses.pi_native.credentials as creds
    from omnigent.runner.identity import RUNNER_TUNNEL_BINDING_TOKEN_ENV_VAR

    workspace = tmp_path / "workspace"
    workspace.mkdir()
    monkeypatch.setattr(pi_bridge, "_BRIDGE_ROOT", tmp_path / "pi-native")
    monkeypatch.setenv("OMNIGENT_RUNNER_WORKSPACE", str(workspace))
    monkeypatch.setenv("RUNNER_SERVER_URL", "http://ap.example")
    # No Databricks bearer (guest-on-shared-host), but a tunnel binding token.
    monkeypatch.setattr("omnigent.runner._entry._make_auth_token_factory", lambda: None)
    monkeypatch.setenv(RUNNER_TUNNEL_BINDING_TOKEN_ENV_VAR, "tok-abc")
    monkeypatch.setattr(
        "omnigent.harnesses.pi_native.main.resolve_pi_executable", lambda: "/usr/bin/pi"
    )

    real_resolve = creds.resolve_pi_native_provider

    def _resolve_with_test_config(
        *, model: str | None = None, config_loader: Any = None, harness: str = "pi-native"
    ):
        return real_resolve(model=model, config_loader=_key_provider_config, harness=harness)

    monkeypatch.setattr(creds, "resolve_pi_native_provider", _resolve_with_test_config)

    class _SnapshotClient:
        async def get(
            self, url: str, *, timeout: float, params: dict[str, str] | None = None
        ) -> httpx.Response:
            del url, timeout
            return httpx.Response(
                200,
                json={
                    "workspace": str(workspace),
                    "terminal_launch_args": None,
                    "external_session_id": None,
                },
                request=httpx.Request("GET", f"/v1/sessions/{session_id}"),
            )

    class _FakeResourceRegistry(SessionResourceRegistry):
        terminal_registry = None

        async def launch_required_terminal(
            self,
            session_id: str,
            terminal_name: str,
            session_key: str,
            spec: Any,
            *,
            resource_role: str | None = None,
            parent_os_env: Any = None,
        ) -> SessionResourceView:
            del terminal_name, session_key, resource_role, parent_os_env, spec
            return SessionResourceView(
                id="terminal_pi_main",
                type="terminal",
                session_id=session_id,
                name="pi",
            )

    spec = AgentSpec(
        spec_version=1,
        name="pi-tunnel-token",
        executor=ExecutorSpec(type="omnigent", config={"harness": "pi-native"}),
    )

    await _auto_create_pi_terminal(
        session_id,
        _FakeResourceRegistry(),  # type: ignore[arg-type]
        lambda _sid, _event: None,
        server_client=_SnapshotClient(),  # type: ignore[arg-type]
        agent_spec=spec,
    )

    return json.loads(
        pi_bridge.config_path(pi_bridge.bridge_dir_for_session_id(session_id)).read_text(
            encoding="utf-8"
        )
    )


@pytest.mark.asyncio
async def test_auto_create_pi_terminal_bakes_tunnel_token_into_config(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Launch bakes the runner tunnel token into the extension config.

    On a guest-on-shared-host runner there is no Databricks bearer, so the
    extension authenticates its out-of-process posts with the tunnel binding
    token. It must land in ``config.json``'s ``authHeaders`` at launch — the
    per-turn refresh runs env-scrubbed and can only preserve it, never mint it.
    """
    from omnigent.runner.identity import RUNNER_TUNNEL_TOKEN_HEADER

    config = await _launch_pi_with_tunnel_token(tmp_path, monkeypatch, "conv_pi_tunnel_token")
    assert config["authHeaders"][RUNNER_TUNNEL_TOKEN_HEADER] == "tok-abc"


@pytest.mark.asyncio
async def test_auto_create_pi_terminal_registers_no_tools_when_browser_filter_fails(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A failed browser-tool filter leaves Pi with no Omnigent tools, not the unfiltered set."""
    import omnigent.tools.browser_agent_tools as browser_agent_tools

    async def _fail(*_args: Any, **_kwargs: Any) -> list[dict[str, Any]]:
        raise KeyError("schema")

    monkeypatch.setattr(browser_agent_tools, "filter_native_relay_browser_tools", _fail)
    config = await _launch_pi_with_tunnel_token(tmp_path, monkeypatch, "conv_pi_filter_fails")
    assert config["tools"] == []


@pytest.mark.asyncio
async def test_auto_create_pi_terminal_cold_resume_keeps_persisted_pi_login_pick(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Cold resume keeps a persisted Pi own-login pick on Pi's login: with an
    OpenRouter ``default: pi`` provider, ``--model openai-codex/gpt-5.6-sol`` passes
    through with no managed config dir instead of ``omnigent/...`` on the gateway."""
    import omnigent.harnesses.pi_native.bridge as pi_bridge
    import omnigent.harnesses.pi_native.credentials as creds

    def _openrouter_pi_default_config() -> dict[str, Any]:
        return {
            "providers": {
                "openrouter": {
                    "kind": "key",
                    "default": ["pi"],
                    "openai": {
                        "base_url": "https://openrouter.ai/api/v1",
                        "api_key": "sk-e2e-openrouter-fake",
                        "models": {"default": "openai/gpt-4o"},
                    },
                }
            }
        }

    session_id = "conv_pi_cold_resume_own_login"
    workspace = tmp_path / "workspace"
    workspace.mkdir()
    own_login_dir = tmp_path / "pi-own-login"
    seed_pi_own_login_catalog(own_login_dir, "openai-codex", ["gpt-5.6-sol"])
    monkeypatch.setenv(creds.PI_CODING_AGENT_DIR_ENV_VAR, str(own_login_dir))
    monkeypatch.setattr(pi_bridge, "_BRIDGE_ROOT", tmp_path / "pi-native")
    monkeypatch.setenv("OMNIGENT_RUNNER_WORKSPACE", str(workspace))
    monkeypatch.setenv("RUNNER_SERVER_URL", "http://ap.example")
    monkeypatch.setattr("omnigent.runner._entry._make_auth_token_factory", lambda: None)
    monkeypatch.setattr(
        "omnigent.harnesses.pi_native.main.resolve_pi_executable", lambda: "/usr/bin/pi"
    )

    real_resolve = creds.resolve_pi_native_provider

    def _resolve_with_test_config(
        *,
        model: str | None = None,
        config_loader: Any = None,
        auth: Any = None,
        harness: str = "pi-native",
    ):
        del config_loader, auth, harness
        return real_resolve(model=model, config_loader=_openrouter_pi_default_config)

    monkeypatch.setattr(creds, "resolve_pi_native_provider", _resolve_with_test_config)

    class _ColdResumeSnapshotClient:
        async def get(
            self, url: str, *, timeout: float, params: dict[str, str] | None = None
        ) -> httpx.Response:
            del url, timeout, params
            return httpx.Response(
                200,
                json={
                    "workspace": str(workspace),
                    "terminal_launch_args": None,
                    "external_session_id": None,
                    "model_override": "openai-codex/gpt-5.6-sol",
                },
                request=httpx.Request("GET", f"/v1/sessions/{session_id}"),
            )

    launched: dict[str, Any] = {}

    class _FakeResourceRegistry(SessionResourceRegistry):
        terminal_registry = None

        async def launch_required_terminal(
            self,
            session_id: str,
            terminal_name: str,
            session_key: str,
            spec: Any,
            *,
            resource_role: str | None = None,
            parent_os_env: Any = None,
        ) -> SessionResourceView:
            del terminal_name, session_key, resource_role, parent_os_env
            launched["args"] = list(spec.args)
            launched["env"] = dict(spec.env)
            return SessionResourceView(
                id="terminal_pi_main",
                type="terminal",
                session_id=session_id,
                name="pi",
            )

    spec = AgentSpec(
        spec_version=1,
        name="pi-cold-resume-own-login",
        executor=ExecutorSpec(type="omnigent", config={"harness": "pi-native"}, model=None),
    )

    await _auto_create_pi_terminal(
        session_id,
        _FakeResourceRegistry(),  # type: ignore[arg-type]
        lambda _sid, _event: None,
        server_client=_ColdResumeSnapshotClient(),  # type: ignore[arg-type]
        agent_spec=spec,
    )

    args = launched["args"]
    assert "--provider" not in args, args
    assert "--model" in args, args
    assert args[args.index("--model") + 1] == "openai-codex/gpt-5.6-sol", args
    # No managed config dir means Pi's ``/model`` picker keeps Pi's own catalog
    # rather than collapsing to a lone gateway entry.
    assert creds.PI_CODING_AGENT_DIR_ENV_VAR not in launched["env"], launched["env"]
