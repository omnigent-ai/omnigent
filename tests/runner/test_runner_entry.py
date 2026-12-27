"""Tests for the runner subprocess entry-point wiring."""

from __future__ import annotations

import asyncio
import hashlib
import importlib
import io
import json
import logging
import math
import os
import queue
import signal
import sys
import tarfile
import tempfile
import threading
import time
from collections.abc import Callable, Iterator
from concurrent.futures import ThreadPoolExecutor
from contextlib import contextmanager
from pathlib import Path
from typing import Any

import httpx
import pytest

from omnigent.errors import OmnigentError
from omnigent.inner.datamodel import (
    HostWritePathSpec,
    OSEnvSandboxSpec,
    OSEnvSpec,
    TerminalEnvSpec,
    WritePathSpec,
)
from omnigent.native import _native_forwarder_health as native_forwarder_health
from omnigent.policies.registry import (
    LOCAL_SINGLE_USER_HEADER,
    POLICY_MODULES_HEADER,
    load_registry,
)
from omnigent.runner import subagent_work
from omnigent.runner._entry import (
    _DEFAULT_RUNNER_IDLE_TIMEOUT_S,
    _DEFAULT_RUNNER_THREADPOOL_MAX_WORKERS,
    AgentSpecFetchError,
    RunnerAuthRateLimitedError,
    _agent_cache_dest,
    _AgentSpecCache,
    _apply_host_interactive_shells,
    _apply_host_sandbox_grants,
    _host_interactive_shells_from_env,
    _ignore_finish_work_signal_until_handled,
    _InitialAuthTokenFactory,
    _install_crash_logging,
    _install_signal_handlers,
    _load_runner_idle_timeout_s_from_config,
    _load_runner_sandbox_grants_from_config,
    _make_auth_token_factory,
    _make_managed_mint_factory,
    _ManagedMintTokenFactory,
    _mint_managed_owner_token,
    _parent_is_orphaned,
    _parent_process_is_alive,
    _resolve_agent_spec_from_server,
    _run_inactivity_monitor,
    _run_parent_death_killer,
    _runner_last_activity,
    _runner_parent_pid_from_env,
    _runner_threadpool_max_workers,
    _runner_tunnel_binding_token_from_env,
    _runner_workspace_from_env,
    _RunnerDatabricksAuth,
    _server_url_from_env,
    _SessionSpecWorkdirs,
    _work_still_active,
    main,
)
from omnigent.runner.app import create_runner_app
from omnigent.runner.identity import (
    RUNNER_AUTH_REJECTED_EXIT_CODE,
    RUNNER_INITIAL_AUTH_TOKEN_ENV_VAR,
    RUNNER_INTERACTIVE_SHELLS_ENV_VAR,
    RUNNER_TUNNEL_TOKEN_HEADER,
)
from omnigent.runner.native import ResolvedSpec
from omnigent.runner.transports.ws_tunnel.event_delivery import RunnerEventDispatcher
from omnigent.runner.transports.ws_tunnel.frames import (
    EventAckFrame,
    EventBatchFrame,
    decode_frame,
)
from omnigent.runner.transports.ws_tunnel.serve import (
    RUNNER_TUNNEL_NO_CREDENTIAL_PREFIX,
    RUNNER_TUNNEL_REJECTION_PREFIX,
    RunnerTunnelAuthRejectedError,
)
from omnigent.spec.tar_utils import ExtractionError
from omnigent.spec.types import AgentSpec
from omnigent.util import event_loop_watchdog as watchdog
from omnigent.util import http_retry
from tests._helpers.session import bundle_files
from tests.budgets import budget
from tests.runner.helpers import make_test_terminal_instance

# Force-load the MCP streamable-http client before any test monkeypatches
# httpx.AsyncClient: the MCP SDK evaluates `httpx.AsyncClient | None` eagerly at
# import, which TypeErrors if AsyncClient has been swapped for a stub. Loading it
# here (via import_module, so there is no bound-but-unused import) resolves and
# caches it with the real type.
importlib.import_module("mcp.client.streamable_http")


def test_host_interactive_shells_from_env_normalizes_inventory(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Runner wiring accepts only supported, ordered shell basenames."""
    monkeypatch.setenv(
        RUNNER_INTERACTIVE_SHELLS_ENV_VAR,
        '["zsh", "bash", "zsh", "not-a-shell"]',
    )
    assert _host_interactive_shells_from_env() == ["zsh", "bash"]


def test_apply_host_interactive_shells_only_replaces_native_wrappers(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Custom agent terminals remain authored while native fallbacks change."""
    from types import SimpleNamespace

    from omnigent.native.native_coding_agents import CLAUDE_NATIVE_AGENT_NAME

    monkeypatch.setenv(RUNNER_INTERACTIVE_SHELLS_ENV_VAR, '["zsh", "bash"]')
    native = SimpleNamespace(name=CLAUDE_NATIVE_AGENT_NAME, terminals={"bash": object()})
    custom_terminal = object()
    custom = SimpleNamespace(name="custom", terminals={"project": custom_terminal})

    _apply_host_interactive_shells(native)
    _apply_host_interactive_shells(custom)

    assert list(native.terminals) == ["zsh", "bash"]
    assert native.terminals["zsh"].command is not None
    assert native.terminals["zsh"].command.endswith("zsh")
    assert custom.terminals == {"project": custom_terminal}


def test_apply_host_sandbox_grants_extends_every_declared_sandbox(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    """Host grants reach the agent, its terminals, and nested agents, each path once."""
    monkeypatch.setenv("OMNIGENT_CONFIG_HOME", str(tmp_path))
    (tmp_path / "config.yaml").write_text(
        "runner:\n"
        "  sandbox_grants:\n"
        "    read_paths: [/srv/example/repo/.git]\n"
        "    write_paths: [/srv/example/cache, /srv/example/tmp]\n",
        encoding="utf-8",
    )
    shared = OSEnvSandboxSpec(
        read_paths=["docs"],
        write_paths=[WritePathSpec("/srv/example/cache", copy_on_write=True)],
    )
    nested = OSEnvSandboxSpec(type="none")
    spec = AgentSpec(
        spec_version=1,
        os_env=OSEnvSpec(sandbox=shared),
        terminals={
            "shell": TerminalEnvSpec(os_env=OSEnvSpec(sandbox=shared)),
            "inherited": TerminalEnvSpec(os_env="inherit"),
            "unsandboxed": TerminalEnvSpec(os_env=OSEnvSpec()),
        },
        sub_agents=[
            AgentSpec(
                spec_version=1,
                sub_agents=[
                    AgentSpec(
                        spec_version=1,
                        terminals={"shell": TerminalEnvSpec(os_env=OSEnvSpec(sandbox=nested))},
                    )
                ],
            )
        ],
    )

    _apply_host_sandbox_grants(spec)

    assert shared.read_paths == ["docs", "/srv/example/repo/.git"]
    assert shared.write_path_specs == [
        WritePathSpec("/srv/example/cache", copy_on_write=True),
        HostWritePathSpec("/srv/example/tmp"),
    ]
    assert shared.host_write_paths == ["/srv/example/tmp"]
    assert nested == OSEnvSandboxSpec(
        type="none",
        read_paths=["/srv/example/repo/.git"],
        write_paths=["/srv/example/cache", "/srv/example/tmp"],
        host_write_paths=["/srv/example/cache", "/srv/example/tmp"],
    )
    assert spec.terminals is not None
    assert spec.terminals["inherited"].os_env == "inherit"
    assert spec.terminals["unsandboxed"].os_env == OSEnvSpec()
    assert spec.sub_agents[0].os_env is None


@pytest.mark.parametrize(
    ("field", "expected"),
    [
        ("read_paths", {"read_paths": ["/srv/example/repo"]}),
        (
            "write_paths",
            {"write_paths": ["/srv/example/repo"], "host_write_paths": ["/srv/example/repo"]},
        ),
    ],
)
def test_apply_host_sandbox_grants_leaves_unlisted_grant_kind_unset(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path, field: str, expected: dict[str, list[str]]
) -> None:
    """A grant kind the host does not list keeps its authored ``None``."""
    monkeypatch.setenv("OMNIGENT_CONFIG_HOME", str(tmp_path))
    (tmp_path / "config.yaml").write_text(
        f"runner:\n  sandbox_grants:\n    {field}: [/srv/example/repo]\n",
        encoding="utf-8",
    )
    sandbox = OSEnvSandboxSpec()

    _apply_host_sandbox_grants(AgentSpec(spec_version=1, os_env=OSEnvSpec(sandbox=sandbox)))

    assert sandbox == OSEnvSandboxSpec(**expected)


class _TrackingTerminalRegistry:
    """TerminalRegistry stand-in that records shutdown calls."""

    def __init__(self, *, conversation_link_base_url: str | None = None) -> None:
        """
        Initialize the terminal registry test double.

        :param conversation_link_base_url: Omnigent server base URL passed
            through by the runner entry point, e.g.
            ``"http://runner.test"``.
        :returns: None.
        """
        self.conversation_link_base_url = conversation_link_base_url
        self.shutdown_called = False

    async def shutdown(self) -> None:
        self.shutdown_called = True


class _TrackingMcpManager:
    """RunnerMcpManager stand-in that records shutdown calls."""

    def __init__(self, stdio_cwd: Path | None = None) -> None:
        self.stdio_cwd = stdio_cwd
        self.shutdown_called = False

    async def shutdown(self) -> None:
        self.shutdown_called = True


class _TrackingAsyncClient:
    """httpx.AsyncClient stand-in that records close calls."""

    def __init__(self, *_args: Any, **_kwargs: Any) -> None:
        self.closed = False

    async def aclose(self) -> None:
        self.closed = True


class _TrackingSyncClient:
    """httpx.Client stand-in that records close calls."""

    def __init__(self, *_args: Any, **_kwargs: Any) -> None:
        self.closed = False

    def close(self) -> None:
        self.closed = True


def test_server_url_from_env_requires_explicit_runner_server_url(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Missing ``RUNNER_SERVER_URL`` fails loud instead of defaulting.

    :param monkeypatch: Pytest environment patch fixture.
    :returns: None.
    """
    monkeypatch.delenv("RUNNER_SERVER_URL", raising=False)

    with pytest.raises(RuntimeError, match="RUNNER_SERVER_URL is required"):
        _server_url_from_env()


def test_server_url_from_env_strips_configured_value(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Configured ``RUNNER_SERVER_URL`` is returned without whitespace.

    :param monkeypatch: Pytest environment patch fixture.
    :returns: None.
    """
    monkeypatch.setenv("RUNNER_SERVER_URL", " http://127.0.0.1:8123 ")

    assert _server_url_from_env() == "http://127.0.0.1:8123"


def test_make_auth_token_factory_returns_factory_when_databricks_creds_available(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """The factory is created when Databricks SDK credentials exist.

    The runner uses this factory to refresh tokens on each WebSocket
    reconnect and each httpx callback. Without it, tokens expire
    after 1 hour and long-running sessions break.

    :param monkeypatch: Pytest environment patch fixture.
    :returns: None.
    """
    from omnigent.inner.databricks_executor import _DatabricksBearerAuth

    class _Cfg:
        """Config double whose authenticate() yields a Bearer header."""

        def authenticate(self) -> dict[str, str]:
            return {"Authorization": "Bearer fresh-token"}

    # The factory resolves SDK auth via _resolve_databricks_auth (reused
    # once) and reads tokens through _DatabricksBearerAuth.current_token().
    monkeypatch.delenv("RUNNER_SERVER_URL", raising=False)  # skip OIDC branch
    monkeypatch.setattr(
        "omnigent.inner.databricks_executor._resolve_databricks_auth",
        lambda profile=None: (_DatabricksBearerAuth(_Cfg(), profile_name=None), "https://ex.test"),
    )

    factory = _make_auth_token_factory()

    # Factory must be created so the runner can refresh tokens.
    # If None, the runner has no way to mint fresh tokens on reconnect.
    assert factory is not None, (
        "_make_auth_token_factory returned None despite Databricks credentials being available."
    )
    assert factory() == "fresh-token"


def test_make_auth_token_factory_returns_none_without_databricks_creds(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Without Databricks credentials the factory is ``None``.

    Local unauthenticated servers don't need auth — the runner
    connects over loopback without a bearer token.

    :param monkeypatch: Pytest environment patch fixture.
    :returns: None.
    """
    from omnigent.inner.databricks_executor import DatabricksAuthError

    def _no_creds(profile: str | None = None) -> tuple[Any, str]:
        """Stand in for _resolve_databricks_auth with no credentials."""
        raise DatabricksAuthError("no Databricks credentials configured")

    # No stored OIDC token and SDK resolution fails → factory is None, so the
    # runner connects to a local unauthenticated server without a bearer.
    monkeypatch.delenv("RUNNER_SERVER_URL", raising=False)  # skip OIDC branch
    monkeypatch.setattr(
        "omnigent.inner.databricks_executor._resolve_databricks_auth",
        _no_creds,
    )

    assert _make_auth_token_factory() is None


def test_make_auth_token_factory_re_resolves_when_reused_sdk_auth_goes_stale(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """The factory replaces stale SDK auth before retrying a mint."""
    from omnigent.inner.databricks_executor import _DatabricksBearerAuth

    class _Cfg:
        def __init__(self, token: str) -> None:
            self.token = token
            self.stale = False

        def authenticate(self) -> dict[str, str]:
            if self.stale:
                raise FileNotFoundError("baked CLI binary path was deleted")
            return {"Authorization": f"Bearer {self.token}"}

    cfgs: list[_Cfg] = []

    def _resolve(profile: str | None = None) -> tuple[_DatabricksBearerAuth, str]:
        cfgs.append(_Cfg(f"cli-token-{len(cfgs) + 1}"))
        return _DatabricksBearerAuth(cfgs[-1], profile_name=None), "https://ex.test"

    monkeypatch.delenv("RUNNER_SERVER_URL", raising=False)  # skip OIDC branch
    monkeypatch.setattr(
        "omnigent.inner.databricks_executor._resolve_databricks_auth",
        _resolve,
    )

    factory = _make_auth_token_factory()
    assert factory is not None
    assert factory() == "cli-token-1"

    cfgs[0].stale = True

    assert factory() == "cli-token-2", (
        "the factory kept the stale SDK auth instead of re-resolving, so a "
        "live session stays fail-closed after a CLI upgrade"
    )
    assert len(cfgs) == 2


def test_make_auth_token_factory_uses_managed_mint_when_only_binding_token(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A managed sandbox runner (binding token, no user creds) gets a factory.

    With no stored OIDC token and no Databricks credentials, the factory
    would be ``None`` for a laptop runner — but a managed sandbox still
    holds its tunnel binding token, so the factory falls back to minting a
    short-lived owner JWT against it. This is what lets a managed runner's
    HTTP callbacks authenticate under OIDC/accounts auth.

    :param monkeypatch: Pytest environment patch fixture.
    :returns: None.
    """
    from omnigent.inner.databricks_executor import DatabricksAuthError

    def _no_sdk(profile: str | None = None) -> tuple[Any, str]:
        """Stand in for _resolve_databricks_auth with no credentials."""
        raise DatabricksAuthError("no Databricks credentials configured")

    monkeypatch.setenv("RUNNER_SERVER_URL", "https://omnigent.example.com")
    monkeypatch.setenv("OMNIGENT_RUNNER_TUNNEL_BINDING_TOKEN", "managed-binding-token")
    monkeypatch.setattr("omnigent.cli_auth.load_token", lambda _url, **_kw: None)
    monkeypatch.setattr("omnigent.inner.databricks_executor._resolve_databricks_auth", _no_sdk)
    monkeypatch.setattr(
        "omnigent.runner._entry._mint_managed_owner_token",
        lambda mint_url, server_url, binding_token, **_kw: ("managed-jwt", time.time() + 1800),
    )

    factory = _make_auth_token_factory()

    assert factory is not None
    assert factory() == "managed-jwt"


def test_make_auth_token_factory_prefers_host_delegation_over_user_credentials(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Host-launched runners mint a scoped bearer without resolving user auth."""
    resolve_calls: list[int] = []

    def _unexpected_sdk_auth(*args: Any, **kwargs: Any) -> tuple[Any, str]:
        del args, kwargs
        resolve_calls.append(1)
        raise AssertionError("delegated runners must not resolve host Databricks auth")

    monkeypatch.setenv("RUNNER_SERVER_URL", "https://omnigent.example.com")
    monkeypatch.setenv("OMNIGENT_RUNNER_TUNNEL_BINDING_TOKEN", "host-binding-token")
    monkeypatch.setenv("OMNIGENT_RUNNER_DELEGATED_AUTH", "1")
    monkeypatch.setattr(
        "omnigent.inner.databricks_executor._resolve_databricks_auth",
        _unexpected_sdk_auth,
    )
    monkeypatch.setattr(
        "omnigent.runner._entry._mint_managed_owner_token",
        lambda mint_url, server_url, binding_token, **_kw: ("delegated-jwt", time.time() + 1800),
    )

    factory = _make_auth_token_factory()

    assert factory is not None
    assert factory() == "delegated-jwt"
    assert resolve_calls == []


def test_initial_host_token_defers_local_auth_until_rejected(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A host bearer covers startup and resolves runner auth only on rejection."""
    resolve_calls: list[int] = []
    mint_calls: list[int] = []

    class _SdkAuth:
        """Refreshable runner-local auth stand-in."""

        def current_token(self) -> str:
            return "runner-refreshed-token"

    def _resolve(*args: Any, **kwargs: Any) -> tuple[_SdkAuth, str]:
        del args, kwargs
        resolve_calls.append(1)
        return _SdkAuth(), "https://workspace.cloud.databricks.com"

    def _unexpected_mint(*args: Any, **kwargs: Any) -> tuple[str, float]:
        del args, kwargs
        mint_calls.append(1)
        raise AssertionError("SDK auth available — fallback must prefer it over managed mint")

    # A host-launched runner: has an initial bearer and SDK auth, but no
    # managed-sandbox delegation — OMNIGENT_RUNNER_DELEGATED_AUTH is absent.
    monkeypatch.setenv("RUNNER_SERVER_URL", "https://app.databricksapps.com")
    monkeypatch.setenv(RUNNER_INITIAL_AUTH_TOKEN_ENV_VAR, "host-bootstrap-token")
    monkeypatch.setenv("OMNIGENT_RUNNER_TUNNEL_BINDING_TOKEN", "host-binding-token")
    monkeypatch.delenv("OMNIGENT_RUNNER_DELEGATED_AUTH", raising=False)
    monkeypatch.setattr("omnigent.cli_auth.load_token", lambda _url, **_kw: None)
    monkeypatch.setattr("omnigent.inner.databricks_executor._resolve_databricks_auth", _resolve)
    monkeypatch.setattr("omnigent.runner._entry._mint_managed_owner_token", _unexpected_mint)

    factory = _make_auth_token_factory()

    assert isinstance(factory, _InitialAuthTokenFactory)
    assert RUNNER_INITIAL_AUTH_TOKEN_ENV_VAR not in os.environ
    assert factory() == "host-bootstrap-token"
    assert factory() == "host-bootstrap-token"
    assert resolve_calls == []
    assert mint_calls == []

    request = httpx.Request("GET", "https://app.databricksapps.com/api/version")
    redirect = httpx.Response(302, headers={"Location": "/oidc/oauth2/v2.0/authorize"})
    captured = _drive_auth_flow(_RunnerDatabricksAuth(factory), request, redirect)

    assert captured == [
        "Bearer host-bootstrap-token",
        "Bearer runner-refreshed-token",
    ]
    assert resolve_calls == [1]
    assert mint_calls == []


def test_initial_token_factory_reports_a_fallback_sign_in_pending(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """The host bearer never waits on a sign-in; the fallback source behind it can."""

    class _PendingFallback:
        sign_in_pending = True

        def __call__(self) -> str | None:
            return None

    monkeypatch.setattr(
        "omnigent.runner._entry._make_auth_token_factory", lambda *_a, **_k: _PendingFallback()
    )
    factory = _InitialAuthTokenFactory("host-bootstrap-token", "https://app.databricksapps.com")

    assert factory() == "host-bootstrap-token"
    assert factory.sign_in_pending is False
    assert factory.invalidate() is True
    assert factory() is None
    assert factory.sign_in_pending is True


def test_initial_host_token_falls_back_to_managed_mint_when_no_sdk_auth(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """After the host bearer is rejected, a managed runner falls back to managed mint.

    When no SDK/OIDC credential is available (managed sandbox with no user
    credential), the fallback must reach the managed-mint path rather than
    returning None and bricking all HTTP callbacks.
    """
    mint_calls: list[int] = []

    def _no_sdk_auth(*args: Any, **kwargs: Any) -> tuple[None, None]:
        from omnigent.inner.databricks_executor import DatabricksAuthError

        raise DatabricksAuthError("no credential configured")

    def _mint(*args: Any, **kwargs: Any) -> tuple[str, float]:
        mint_calls.append(1)
        return "managed-minted-token", time.time() + 3600

    monkeypatch.setenv("RUNNER_SERVER_URL", "https://app.databricksapps.com")
    monkeypatch.setenv(RUNNER_INITIAL_AUTH_TOKEN_ENV_VAR, "host-bootstrap-token")
    monkeypatch.setenv("OMNIGENT_RUNNER_TUNNEL_BINDING_TOKEN", "host-binding-token")
    monkeypatch.setenv("OMNIGENT_RUNNER_DELEGATED_AUTH", "1")
    monkeypatch.setattr("omnigent.cli_auth.load_token", lambda _url: None)
    monkeypatch.setattr(
        "omnigent.inner.databricks_executor._resolve_databricks_auth", _no_sdk_auth
    )
    monkeypatch.setattr("omnigent.runner._entry._mint_managed_owner_token", _mint)

    factory = _make_auth_token_factory()

    assert isinstance(factory, _InitialAuthTokenFactory)
    assert factory() == "host-bootstrap-token"
    assert mint_calls == []

    request = httpx.Request("GET", "https://app.databricksapps.com/api/version")
    redirect = httpx.Response(302, headers={"Location": "/oidc/oauth2/v2.0/authorize"})
    captured = _drive_auth_flow(_RunnerDatabricksAuth(factory), request, redirect)

    # After the initial bearer is rejected, the fallback must mint via the
    # managed-mint path rather than returning None and bricking callbacks.
    assert captured == [
        "Bearer host-bootstrap-token",
        "Bearer managed-minted-token",
    ]
    assert len(mint_calls) >= 1


def test_delegated_factory_falls_back_when_apps_proxy_redirects_mint(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """An Apps OAuth redirect makes delegation fall back to refreshable auth."""
    mint_calls: list[int] = []

    class _SdkAuth:
        """Refreshable Databricks auth stand-in."""

        def current_token(self) -> str:
            return "workspace-token"

    def _apps_redirect(
        mint_url: str, server_url: str, binding_token: str, **_kw: object
    ) -> tuple[str, float]:
        """Model the Apps edge intercepting the mint request before Omnigent."""
        del server_url, binding_token
        mint_calls.append(1)
        request = httpx.Request("POST", mint_url)
        response = httpx.Response(
            302,
            headers={
                "Location": (
                    "https://workspace.cloud.databricks.com/oidc/oauth2/v2.0/authorize"
                    "?redirect_uri=https%3A%2F%2Fapp.databricksapps.com%2F.auth%2Fcallback"
                )
            },
            request=request,
        )
        raise httpx.HTTPStatusError("redirected to login", request=request, response=response)

    monkeypatch.setenv("RUNNER_SERVER_URL", "https://app.databricksapps.com")
    monkeypatch.setenv("OMNIGENT_RUNNER_TUNNEL_BINDING_TOKEN", "host-binding-token")
    monkeypatch.setenv("OMNIGENT_RUNNER_DELEGATED_AUTH", "1")
    monkeypatch.setattr("omnigent.cli_auth.load_token", lambda _url, **_kw: None)
    monkeypatch.setattr(
        "omnigent.inner.databricks_executor._resolve_databricks_auth",
        lambda *args, **kwargs: (_SdkAuth(), "https://workspace.cloud.databricks.com"),
    )
    monkeypatch.setattr("omnigent.runner._entry._mint_managed_owner_token", _apps_redirect)

    factory = _make_auth_token_factory()

    assert factory is not None
    assert factory() == "workspace-token"
    assert mint_calls == [1]


def _refuse_mint(calls: list[str | None]) -> Any:
    """Build a mint stand-in that records its proxy bearer and answers HTTP 400."""

    def _mint(
        mint_url: str, server_url: str, binding_token: str, *, proxy_bearer: str | None = None
    ) -> tuple[str, float]:
        del server_url, binding_token
        calls.append(proxy_bearer)
        request = httpx.Request("POST", mint_url)
        raise httpx.HTTPStatusError(
            "400", request=request, response=httpx.Response(400, request=request)
        )

    return _mint


def test_delegated_refusal_is_not_reprobed_by_the_managed_fallback(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A server that refused the delegated mint isn't asked again with the same token.

    No-auth and header-mode servers answer the mint with a definitive 400. The
    managed-sandbox fallback would resend the identical bare request.
    """
    from omnigent.inner.databricks_executor import DatabricksAuthError

    def _no_sdk(profile: str | None = None) -> tuple[Any, str]:
        raise DatabricksAuthError("no Databricks credentials configured")

    calls: list[str | None] = []
    monkeypatch.setenv("RUNNER_SERVER_URL", "http://localhost:6767")
    monkeypatch.setenv("OMNIGENT_RUNNER_TUNNEL_BINDING_TOKEN", "bind-tok")
    monkeypatch.setenv("OMNIGENT_RUNNER_DELEGATED_AUTH", "1")
    monkeypatch.setattr("omnigent.cli_auth.load_token", lambda _url, **_kw: None)
    monkeypatch.setattr("omnigent.cli_auth.refresh_stored_token", lambda _url: None)
    monkeypatch.setattr("omnigent.inner.databricks_executor._resolve_databricks_auth", _no_sdk)
    monkeypatch.setattr("omnigent.runner._entry._mint_managed_owner_token", _refuse_mint(calls))

    assert _make_auth_token_factory() is None
    assert calls == [None]


def test_managed_fallback_still_probes_after_a_proxy_bearer_attempt(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """The bare fallback is a different request when the delegated probe carried a bearer."""
    from omnigent.inner.databricks_executor import DatabricksAuthError

    def _no_sdk(profile: str | None = None) -> tuple[Any, str]:
        raise DatabricksAuthError("no Databricks credentials configured")

    calls: list[str | None] = []
    monkeypatch.setenv("RUNNER_SERVER_URL", "http://localhost:6767")
    monkeypatch.setenv("OMNIGENT_RUNNER_TUNNEL_BINDING_TOKEN", "bind-tok")
    monkeypatch.setenv("OMNIGENT_RUNNER_DELEGATED_AUTH", "1")
    monkeypatch.setattr("omnigent.cli_auth.load_token", lambda _url, **_kw: None)
    monkeypatch.setattr("omnigent.cli_auth.refresh_stored_token", lambda _url: None)
    monkeypatch.setattr("omnigent.inner.databricks_executor._resolve_databricks_auth", _no_sdk)
    monkeypatch.setattr("omnigent.runner._entry._mint_managed_owner_token", _refuse_mint(calls))

    factory = _make_auth_token_factory(_allow_initial_token=False, _proxy_bearer="host-bearer")

    assert factory is None
    assert calls == ["host-bearer", None]


@pytest.mark.parametrize(("auth_resolved", "expected_resolutions"), [(True, 0), (False, 1)])
def test_create_app_reuses_a_resolved_no_credential_result(
    monkeypatch: pytest.MonkeyPatch, auth_resolved: bool, expected_resolutions: int
) -> None:
    """Boot hands its finished resolution to create_app, which must not redo it.

    Re-resolving right after boot repeats the managed-mint probes and SDK
    discovery for the same answer.
    """
    import omnigent.runner._entry as entry_mod

    class _FakeProcessManager:
        instance_dir = Path("/tmp/omnigent-test/ap-test")

    resolutions: list[int] = []
    monkeypatch.setenv("RUNNER_SERVER_URL", "http://runner.test")
    monkeypatch.setattr(
        "omnigent.runtime.harnesses.process_manager.HarnessProcessManager", _FakeProcessManager
    )
    monkeypatch.setattr("omnigent.terminals.TerminalRegistry", _TrackingTerminalRegistry)
    monkeypatch.setattr(entry_mod.httpx, "AsyncClient", _TrackingAsyncClient)
    monkeypatch.setattr(entry_mod.httpx, "Client", _TrackingSyncClient)
    monkeypatch.setattr(
        entry_mod, "_make_auth_token_factory", lambda: resolutions.append(1) or None
    )
    monkeypatch.setattr("omnigent.runner.identity.get_stable_runner_id", lambda: "runner-test-id")

    entry_mod.create_app(auth_token_factory=None, auth_resolved=auth_resolved)

    assert len(resolutions) == expected_resolutions


@pytest.mark.asyncio
async def test_tunnel_boot_hands_its_auth_resolution_to_create_app(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Boot marks its credential resolution final, so create_app doesn't redo it."""
    import omnigent.runner._entry as entry_mod

    class _Stop(Exception):
        """Ends the boot sequence once create_app is reached."""

    seen: dict[str, object] = {}

    def _capture_create_app(**kwargs: object) -> None:
        seen.update(kwargs)
        raise _Stop

    monkeypatch.setattr(entry_mod, "_runner_auth_factory", None)
    monkeypatch.setattr(entry_mod, "_server_url_from_env", lambda: "http://runner.test")
    monkeypatch.setattr(entry_mod, "_make_auth_token_factory", lambda: None)
    monkeypatch.setattr(entry_mod, "_runner_tunnel_binding_token_from_env", lambda: None)
    monkeypatch.setattr(entry_mod, "_runner_parent_pid_from_env", lambda: None)
    monkeypatch.setattr("omnigent.runner.identity.get_stable_runner_id", lambda: "runner-test-id")
    monkeypatch.setattr(entry_mod, "create_app", _capture_create_app)

    with pytest.raises(_Stop):
        await entry_mod._run_tunnel_from_env()

    assert seen == {"auth_token_factory": None, "auth_resolved": True}


def test_make_auth_token_factory_none_without_creds_or_binding_token(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """No user creds AND no binding token → still ``None`` (unchanged posture).

    The managed-mint fallback must not fire for a non-managed runner: with
    no binding token there is nothing to mint against, so the factory is
    ``None`` exactly as before.

    :param monkeypatch: Pytest environment patch fixture.
    :returns: None.
    """
    from omnigent.inner.databricks_executor import DatabricksAuthError

    def _no_sdk(profile: str | None = None) -> tuple[Any, str]:
        """Stand in for _resolve_databricks_auth with no credentials."""
        raise DatabricksAuthError("no Databricks credentials configured")

    monkeypatch.setenv("RUNNER_SERVER_URL", "https://omnigent.example.com")
    monkeypatch.delenv("OMNIGENT_RUNNER_TUNNEL_BINDING_TOKEN", raising=False)
    monkeypatch.setattr("omnigent.cli_auth.load_token", lambda _url, **_kw: None)
    monkeypatch.setattr("omnigent.inner.databricks_executor._resolve_databricks_auth", _no_sdk)

    assert _make_auth_token_factory() is None


def test_managed_mint_factory_caches_token_until_refresh_skew(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """The factory caches a minted token and reuses it until near expiry.

    A managed session makes many HTTP callbacks; re-minting on every one
    would hammer the server. The token is minted once and reused until it
    nears expiry.

    :param monkeypatch: Pytest environment patch fixture.
    :returns: None.
    """
    calls: list[int] = []

    def _fake_mint(
        mint_url: str, server_url: str, binding_token: str, **_kw: object
    ) -> tuple[str, float]:
        """Return a distinct token per call, expiring well beyond the skew."""
        calls.append(1)
        return (f"jwt-{len(calls)}", time.time() + 1800)

    monkeypatch.setattr("omnigent.runner._entry._mint_managed_owner_token", _fake_mint)

    # The construction probe mints jwt-1 once; the factory installs.
    factory = _make_managed_mint_factory("https://s.example.com", "btok")
    assert factory is not None

    # Subsequent calls reuse the cached token — no new mint.
    assert factory() == "jwt-1"
    assert factory() == "jwt-1"
    assert len(calls) == 1


def test_managed_mint_factory_serves_cached_token_when_refresh_fails(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A transient mint failure serves the still-valid cached token.

    A blip talking to the mint endpoint must not break in-flight
    callbacks: while the cached token is still valid, keep serving it and
    let the on-401 retry re-mint later.

    :param monkeypatch: Pytest environment patch fixture.
    :returns: None.
    """
    calls: list[int] = []

    def _fake_mint(
        mint_url: str, server_url: str, binding_token: str, **_kw: object
    ) -> tuple[str, float]:
        """First call mints a near-expiry token; the refresh attempt fails."""
        calls.append(1)
        if len(calls) == 1:
            # Expiry within the refresh skew → the next call attempts a re-mint.
            return ("jwt-1", time.time() + 250)
        raise httpx.ConnectError("mint endpoint unreachable")

    monkeypatch.setattr("omnigent.runner._entry._mint_managed_owner_token", _fake_mint)

    # Construction probe mints jwt-1 (near expiry); the factory installs.
    factory = _make_managed_mint_factory("https://s.example.com", "btok")
    assert factory is not None
    assert len(calls) == 1

    # The token is within the refresh skew, so this call attempts a re-mint,
    # which fails — the still-valid cached token is served instead of erroring.
    assert factory() == "jwt-1"
    assert len(calls) == 2


@pytest.mark.parametrize("refusal_status", [400, 401, 403])
def test_managed_mint_factory_no_factory_when_server_definitively_refuses(
    monkeypatch: pytest.MonkeyPatch,
    refusal_status: int,
) -> None:
    """A probe-time mint refusal installs no factory → bare requests.

    HTTP 400 (no auth provider / header mode) and 404 (an older server
    without the endpoint) mean the server will never mint for this runner,
    so the runner must fall back to unauthenticated requests — correct on a
    no-auth server. A no-bearer 401/403 at the probe is dropped the same
    way, so later lookups rediscover credentials. No factory is installed.

    :param monkeypatch: Pytest environment patch fixture.
    :param refusal_status: The probe mint's HTTP status.
    :returns: None.
    """

    def _refuses(
        mint_url: str, server_url: str, binding_token: str, **_kw: object
    ) -> tuple[str, float]:
        """Reject the probe mint with the parametrized status."""
        request = httpx.Request("POST", mint_url)
        raise httpx.HTTPStatusError(
            "refused", request=request, response=httpx.Response(refusal_status, request=request)
        )

    monkeypatch.setattr("omnigent.runner._entry._mint_managed_owner_token", _refuses)

    assert _make_managed_mint_factory("https://s.example.com", "btok") is None


def test_managed_mint_factory_installs_for_retry_on_transient_boot_failure(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A transient probe failure still installs the factory (armed to retry).

    If the mint endpoint has a blip at the instant the runner boots (network
    error, timeout), the factory must still install so a later callback
    re-mints — otherwise the runner is left permanently unauthenticated until
    process restart.

    :param monkeypatch: Pytest environment patch fixture.
    :returns: None.
    """

    def _blip(
        mint_url: str, server_url: str, binding_token: str, **_kw: object
    ) -> tuple[str, float]:
        """A transient failure — the endpoint is momentarily unreachable."""
        raise httpx.ConnectError("mint endpoint unreachable at boot")

    monkeypatch.setattr("omnigent.runner._entry._mint_managed_owner_token", _blip)

    factory = _make_managed_mint_factory("https://s.example.com", "btok")
    assert factory is not None  # installed despite the boot blip
    assert factory() is None  # still can't mint, but it's armed to retry


def test_managed_mint_factory_recovers_after_transient_boot_failure(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """After a transient boot blip, the factory re-mints on the next call.

    Locks in the recovery guarantee: a one-time failure at construction does
    not disable auth — the very next callback mints successfully.

    :param monkeypatch: Pytest environment patch fixture.
    :returns: None.
    """
    calls: list[int] = []

    def _fake_mint(
        mint_url: str, server_url: str, binding_token: str, **_kw: object
    ) -> tuple[str, float]:
        """Fail the boot probe once, then mint successfully."""
        calls.append(1)
        if len(calls) == 1:
            raise httpx.ConnectError("boot blip")
        return ("jwt-recovered", time.time() + 1800)

    monkeypatch.setattr("omnigent.runner._entry._mint_managed_owner_token", _fake_mint)

    factory = _make_managed_mint_factory("https://s.example.com", "btok")
    assert factory is not None  # installed despite the boot-probe failure
    assert factory() == "jwt-recovered"  # first real callback re-mints
    assert len(calls) == 2  # probe (failed) + successful re-mint


@pytest.mark.parametrize("status_code", [400, 401, 403])
def test_managed_mint_factory_declines_at_request_time_and_auth_sends_bare(
    monkeypatch: pytest.MonkeyPatch,
    status_code: int,
) -> None:
    """A post-install definitive refusal latches ``declined`` → bare requests.

    The boot-race regression from CI: the runner starts before the server
    listens, so the construction probe hits a connection error (transient →
    factory installs), then every request-time mint is refused — HTTP 400
    from a no-auth server, or 401/403 when no proxy bearer or cached token
    was ever presented. Without the latch, the factory returns
    ``None`` forever and ``_RunnerDatabricksAuth`` fails closed — bricking
    every runner→server callback (``spec_resolver_failed``). With it, the
    first refusal flips the factory to declined and callbacks go out bare,
    exactly as if no factory had been installed.

    :param monkeypatch: Pytest environment patch fixture.
    :param status_code: The definitive refusal the mint endpoint answers with.
    :returns: None.
    """
    calls: list[int] = []

    def _boot_blip_then_refuse(
        mint_url: str, server_url: str, binding_token: str, **_kw: object
    ) -> tuple[str, float]:
        """Fail the boot probe with a connection error, then refuse every mint."""
        calls.append(1)
        if len(calls) == 1:
            raise httpx.ConnectError("server not listening yet")
        request = httpx.Request("POST", mint_url)
        raise httpx.HTTPStatusError(
            "refused", request=request, response=httpx.Response(status_code, request=request)
        )

    monkeypatch.setattr("omnigent.runner._entry._mint_managed_owner_token", _boot_blip_then_refuse)

    factory = _make_managed_mint_factory("https://s.example.com", "btok")
    assert factory is not None  # boot blip is transient → installed

    auth = _RunnerDatabricksAuth(factory)
    request = httpx.Request("GET", "http://server/v1/agents/ag_1/download")
    sent = next(auth.auth_flow(request))  # must NOT raise (fail closed)
    assert "Authorization" not in sent.headers  # bare request, like no factory

    # The latch short-circuits: later callbacks never re-hit the endpoint.
    request2 = httpx.Request("GET", "http://server/v1/responses/turn_1")
    sent2 = next(auth.auth_flow(request2))
    assert "Authorization" not in sent2.headers
    assert len(calls) == 2  # probe blip + the single definitive refusal


@pytest.mark.parametrize("status_code", [500, 502, 503, 504])
def test_managed_mint_factory_latches_declined_on_5xx_with_no_cache(
    monkeypatch: pytest.MonkeyPatch,
    status_code: int,
) -> None:
    """A 5xx before any successful mint latches ``declined`` → bare requests.

    An intermediary (e.g. a Databricks Apps relay answering 502 Bad Gateway)
    can respond for the mint endpoint so the request never reaches the
    server. With no cached token, treating that as transient means the
    factory returns ``None`` forever and ``auth_flow`` raises on every
    callback — bricking the session at spec resolve. The 5xx must latch
    ``declined`` so callbacks fall back to bare requests.

    :param monkeypatch: Pytest environment patch fixture.
    :param status_code: The 5xx status the intermediary answers with.
    :returns: None.
    """
    calls: list[int] = []

    def _bad_gateway(
        mint_url: str, server_url: str, binding_token: str, **_kw: object
    ) -> tuple[str, float]:
        """Answer every mint the way an intermediary's 5xx page does."""
        calls.append(1)
        request = httpx.Request("POST", mint_url)
        raise httpx.HTTPStatusError(
            "bad gateway",
            request=request,
            response=httpx.Response(status_code, request=request),
        )

    monkeypatch.setattr("omnigent.runner._entry._mint_managed_owner_token", _bad_gateway)

    factory = _ManagedMintTokenFactory(
        "https://s.example.com/v1/runners/r/token",
        "https://s.example.com",
        "btok",
    )
    assert factory() is None
    assert factory.declined is True
    assert factory.proxy_auth_failed is False

    auth = _RunnerDatabricksAuth(factory)
    request = httpx.Request("GET", "http://server/v1/sessions/conv_1/agent/contents")
    sent = next(auth.auth_flow(request))  # must NOT raise (fail closed)
    assert "Authorization" not in sent.headers

    # The latch short-circuits: later calls never re-hit the endpoint.
    assert factory() is None
    assert len(calls) == 1


@pytest.mark.parametrize("refusal_status", [502, 401, 403])
def test_declined_latch_recovers_when_bare_request_is_rejected(
    monkeypatch: pytest.MonkeyPatch,
    refusal_status: int,
) -> None:
    """A rejected bare request clears a recoverable decline and re-mints.

    A decline latched by an intermediary 5xx, or by a 401/403 sent with no
    proxy bearer (the server mints only once a session is bound to the
    runner), is a guess that the server doesn't need auth. When a bare
    callback then gets a re-auth signal (401/403/OIDC redirect), the guess
    was wrong. The auth flow must clear the latch, mint a fresh token, and
    retry the request authenticated, so the runner heals without a process
    restart.

    :param monkeypatch: Pytest environment patch fixture.
    :param refusal_status: The first mint's status, before the server mints.
    :returns: None.
    """
    calls: list[int] = []

    def _refuse_then_mint(
        mint_url: str, server_url: str, binding_token: str, **_kw: object
    ) -> tuple[str, float]:
        """Refuse the first mint, then mint fine."""
        calls.append(1)
        if len(calls) == 1:
            request = httpx.Request("POST", mint_url)
            raise httpx.HTTPStatusError(
                "refused",
                request=request,
                response=httpx.Response(refusal_status, request=request),
            )
        return ("jwt-recovered", time.time() + 1800)

    monkeypatch.setattr("omnigent.runner._entry._mint_managed_owner_token", _refuse_then_mint)

    factory = _ManagedMintTokenFactory(
        "https://s.example.com/v1/runners/r/token",
        "https://s.example.com",
        "btok",
    )
    assert factory() is None
    assert factory.declined is True
    assert factory.declined_without_proxy_bearer is (refusal_status != 502)

    auth = _RunnerDatabricksAuth(factory)
    request = httpx.Request("GET", "http://server/v1/sessions/conv_1/agent/contents")
    gen = auth.auth_flow(request)
    bare = next(gen)
    assert "Authorization" not in bare.headers

    # The authenticated server rejects the bare request → the flow clears
    # the latch, re-mints, and retries with the fresh bearer.
    retried = gen.send(httpx.Response(401))
    assert retried.headers.get("Authorization") == "Bearer jwt-recovered"
    assert factory.declined is False
    assert factory.declined_without_proxy_bearer is False
    with pytest.raises(StopIteration):
        gen.send(httpx.Response(200))


@pytest.mark.parametrize("refusal_status", [502, 401, 403])
def test_declined_latch_stays_bare_when_bare_request_succeeds(
    monkeypatch: pytest.MonkeyPatch,
    refusal_status: int,
) -> None:
    """A successful bare request keeps the decline latched (no-auth server).

    On a genuine no-auth/header-mode server, bare requests succeed; the
    auth flow must not clear the latch or re-hit the mint endpoint on
    every callback.

    :param monkeypatch: Pytest environment patch fixture.
    :param refusal_status: The status every mint is refused with.
    :returns: None.
    """
    calls: list[int] = []

    def _refuse(
        mint_url: str, server_url: str, binding_token: str, **_kw: object
    ) -> tuple[str, float]:
        """Refuse every mint."""
        calls.append(1)
        request = httpx.Request("POST", mint_url)
        raise httpx.HTTPStatusError(
            "refused",
            request=request,
            response=httpx.Response(refusal_status, request=request),
        )

    monkeypatch.setattr("omnigent.runner._entry._mint_managed_owner_token", _refuse)

    factory = _ManagedMintTokenFactory(
        "https://s.example.com/v1/runners/r/token",
        "https://s.example.com",
        "btok",
    )
    assert factory() is None
    assert factory.declined is True

    auth = _RunnerDatabricksAuth(factory)
    request = httpx.Request("GET", "http://server/v1/sessions/conv_1/agent/contents")
    gen = auth.auth_flow(request)
    bare = next(gen)
    assert "Authorization" not in bare.headers

    with pytest.raises(StopIteration):
        gen.send(httpx.Response(200))
    assert factory.declined is True
    assert len(calls) == 1  # the latch kept later calls off the endpoint


def test_managed_mint_factory_5xx_after_prior_mint_keeps_cached_token(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A 5xx after a successful mint is transient — serve the cache, no latch.

    Once the server has proven it mints for this runner, a mid-session 5xx
    (server restart, brief gateway hiccup) must not permanently flip the
    factory to bare requests: the still-valid cached token is served and
    the next refresh retries the mint.

    :param monkeypatch: Pytest environment patch fixture.
    :returns: None.
    """
    calls: list[int] = []

    def _mint_then_5xx(
        mint_url: str, server_url: str, binding_token: str, **_kw: object
    ) -> tuple[str, float]:
        """Mint a near-expiry token once, then answer 502 to refreshes."""
        calls.append(1)
        if len(calls) == 1:
            # Within the refresh skew → the next call attempts a re-mint.
            return ("jwt-1", time.time() + 250)
        request = httpx.Request("POST", mint_url)
        raise httpx.HTTPStatusError(
            "bad gateway",
            request=request,
            response=httpx.Response(502, request=request),
        )

    monkeypatch.setattr("omnigent.runner._entry._mint_managed_owner_token", _mint_then_5xx)

    factory = _make_managed_mint_factory("https://s.example.com", "btok")
    assert factory is not None
    assert isinstance(factory, _ManagedMintTokenFactory)

    # Refresh attempt gets the 502; the still-valid cached token is served.
    assert factory() == "jwt-1"
    assert factory.declined is False
    assert factory.proxy_auth_failed is False
    assert len(calls) == 2


def test_managed_mint_factory_probe_5xx_installs_declined_factory_that_recovers(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A construction-probe 5xx installs the factory with declined latched.

    Callbacks then go out bare (non-blocking), and once the intermediary
    stops answering for the server a rejected bare request can clear the
    latch and re-mint — dropping the factory at boot would lose that
    recovery path permanently.

    :param monkeypatch: Pytest environment patch fixture.
    :returns: None.
    """
    calls: list[int] = []

    def _5xx_then_mint(
        mint_url: str, server_url: str, binding_token: str, **_kw: object
    ) -> tuple[str, float]:
        """Answer the probe with 502, then mint successfully."""
        calls.append(1)
        request = httpx.Request("POST", mint_url)
        if len(calls) == 1:
            raise httpx.HTTPStatusError(
                "bad gateway",
                request=request,
                response=httpx.Response(502, request=request),
            )
        return "jwt-recovered", time.time() + 3600

    monkeypatch.setattr("omnigent.runner._entry._mint_managed_owner_token", _5xx_then_mint)

    factory = _make_managed_mint_factory("https://s.example.com", "btok")
    assert isinstance(factory, _ManagedMintTokenFactory)
    assert factory.declined is True
    assert factory.declined_by_server_error is True
    # Declined: calls return None without touching the network.
    assert factory() is None
    assert len(calls) == 1
    # A rejected bare request clears the latch; the next call re-mints.
    factory.reset_decline()
    assert factory() == "jwt-recovered"
    assert factory.declined is False


def test_managed_mint_factory_snapshot_pairs_token_with_declined(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """call_with_declined returns a consistent (token, declined) pair.

    auth_flow decides raise-vs-bare from this snapshot; taking both values
    under one lock acquisition means a concurrent decline-reset+mint can
    never make a callback observe no-token alongside a stale declined=False
    and raise spuriously.

    :param monkeypatch: Pytest environment patch fixture.
    :returns: None.
    """
    calls: list[int] = []

    def _5xx_then_mint(
        mint_url: str, server_url: str, binding_token: str, **_kw: object
    ) -> tuple[str, float]:
        """Answer the first mint with 502, then mint successfully."""
        calls.append(1)
        request = httpx.Request("POST", mint_url)
        if len(calls) == 1:
            raise httpx.HTTPStatusError(
                "bad gateway",
                request=request,
                response=httpx.Response(502, request=request),
            )
        return "jwt-snap", time.time() + 3600

    monkeypatch.setattr("omnigent.runner._entry._mint_managed_owner_token", _5xx_then_mint)

    factory = _ManagedMintTokenFactory(
        "https://s.example.com/v1/runners/r/token",
        "https://s.example.com",
        "btok",
    )
    # 5xx latches declined; the snapshot reports both halves consistently.
    assert factory.call_with_declined() == (None, True)
    factory.reset_decline()
    assert factory.call_with_declined() == ("jwt-snap", False)


class _SettableMonotonicTime:
    """Stand-in for the ``time`` module: a settable monotonic clock and real wall time."""

    def __init__(self) -> None:
        self.monotonic_s = 1000.0

    def monotonic(self) -> float:
        return self.monotonic_s

    def time(self) -> float:
        return time.time()


def _rate_limited_mint(mint_url: str, retry_after: str | None = None) -> httpx.HTTPStatusError:
    """Build the error a mint answered with 429 raises."""
    request = httpx.Request("POST", mint_url)
    headers = {"Retry-After": retry_after} if retry_after is not None else None
    return httpx.HTTPStatusError(
        "too many requests",
        request=request,
        response=httpx.Response(429, headers=headers, request=request),
    )


@pytest.mark.parametrize(
    ("retry_after", "minimum_wait_s"),
    [("3", 3.0), (None, 1.0), ("90", 90.0), ("3600", 120.0)],
    ids=["retry-after", "no-hint", "hint-over-backoff-cap", "hint-over-cap"],
)
def test_managed_mint_factory_waits_out_a_rate_limited_mint(
    monkeypatch: pytest.MonkeyPatch,
    retry_after: str | None,
    minimum_wait_s: float,
) -> None:
    """A 429 mint is retried no sooner than its Retry-After, or the first backoff.

    A rate limit is neither a refusal nor an auth failure, so nothing latches.
    Until the retry time the factory sends no mint, and callbacks fail fast
    with the time left instead of re-minting on every request. A hint longer
    than the backoff cap is honored, up to the Retry-After cap.

    :param monkeypatch: Pytest patch fixture for the mint and the clock.
    :param retry_after: The 429's ``Retry-After`` header, if any.
    :param minimum_wait_s: The least wait the factory may choose.
    :returns: None.
    """
    clock = _SettableMonotonicTime()
    monkeypatch.setattr("omnigent.runner._entry.time", clock)
    calls: list[int] = []

    def _limited_then_mint(
        mint_url: str, server_url: str, binding_token: str, **_kw: object
    ) -> tuple[str, float]:
        """Rate-limit the first mint, then mint."""
        calls.append(1)
        if len(calls) == 1:
            raise _rate_limited_mint(mint_url, retry_after)
        return "jwt-after-limit", time.time() + 1800

    monkeypatch.setattr("omnigent.runner._entry._mint_managed_owner_token", _limited_then_mint)
    factory = _ManagedMintTokenFactory(
        "https://s.example.com/v1/runners/r/token", "https://s.example.com", "btok"
    )

    assert factory() is None
    assert (factory.declined, factory.proxy_auth_failed) == (False, False)
    limited = factory.call_with_rate_limit()[2]
    assert limited is not None
    wait_s, limited_for_s = limited
    assert minimum_wait_s <= wait_s <= 2 * minimum_wait_s
    assert limited_for_s == 0.0

    clock.monotonic_s += wait_s - 0.25
    assert factory() is None
    request = httpx.Request("GET", "http://server/v1/sessions/conv_1/agent/contents")
    with pytest.raises(RunnerAuthRateLimitedError) as raised:
        next(_RunnerDatabricksAuth(factory).auth_flow(request))
    assert raised.value.retry_after_s == pytest.approx(0.25)
    assert raised.value.limited_for_s == pytest.approx(wait_s - 0.25)
    assert len(calls) == 1

    clock.monotonic_s += 0.25
    assert factory() == "jwt-after-limit"
    assert len(calls) == 2
    assert factory.call_with_rate_limit()[2] is None


@pytest.mark.parametrize("retry_after", [None, "1"], ids=["no-hint", "retry-after-1"])
def test_managed_mint_factory_rate_limit_backoff_resets_only_after_a_mint(
    monkeypatch: pytest.MonkeyPatch,
    retry_after: str | None,
) -> None:
    """Consecutive 429s double the wait up to its cap; a successful mint resets it.

    The run of 429s is measured from its first one, so callbacks can bound
    how long they wait for the mint. A short ``Retry-After`` on every 429 does
    not hold the wait at the hint: the larger of hint and backoff wins.

    :param monkeypatch: Pytest patch fixture for the mint, the clock and the
        callbacks' wait, which is lifted so it does not cut the backoff short.
    :param retry_after: The ``Retry-After`` each 429 carries, if any.
    :returns: None.
    """
    clock = _SettableMonotonicTime()
    monkeypatch.setattr("omnigent.runner._entry.time", clock)
    monkeypatch.setattr("omnigent.runner._entry._MINT_RATE_LIMIT_CALLBACK_WAIT_S", math.inf)
    expected_waits = [(1, 2), (2, 4), (4, 8), (8, 16), (16, 32), (32, 60), (60, 60), (60, 60)]
    outcomes = ["429"] * len(expected_waits) + ["mint", "429"]

    def _scripted_mint(
        mint_url: str, server_url: str, binding_token: str, **_kw: object
    ) -> tuple[str, float]:
        """Answer each mint with the next scripted outcome."""
        if outcomes.pop(0) == "429":
            raise _rate_limited_mint(mint_url, retry_after)
        return "jwt", time.time() + 1800

    monkeypatch.setattr("omnigent.runner._entry._mint_managed_owner_token", _scripted_mint)
    factory = _ManagedMintTokenFactory(
        "https://s.example.com/v1/runners/r/token", "https://s.example.com", "btok"
    )

    started = clock.monotonic_s
    for least_wait_s, most_wait_s in expected_waits:
        assert factory() is None
        limited = factory.call_with_rate_limit()[2]
        assert limited is not None
        wait_s, limited_for_s = limited
        assert least_wait_s <= wait_s <= most_wait_s
        assert limited_for_s == pytest.approx(clock.monotonic_s - started)
        clock.monotonic_s += wait_s
    assert factory() == "jwt"
    assert factory.call_with_rate_limit()[2] is None
    assert factory.invalidate()
    assert factory() is None
    limited = factory.call_with_rate_limit()[2]
    assert limited is not None and 1.0 <= limited[0] <= 2.0 and limited[1] == 0.0
    assert outcomes == []


class _NoJitter:
    """Stand-in for the ``random`` module that always picks the lowest jitter."""

    @staticmethod
    def uniform(low: float, high: float) -> float:
        return low


@pytest.mark.parametrize("retry_after", [None, "1"], ids=["no-hint", "retry-after-1"])
def test_managed_mint_factory_mints_again_before_callbacks_stop_waiting(
    monkeypatch: pytest.MonkeyPatch,
    retry_after: str | None,
) -> None:
    """A limit that lifts while callbacks wait gets a mint before their wait ends.

    The 40 s limit lifts while the next backoff (32 s from t=31 s) would hold the
    mint until after the callbacks' 45 s wait. That backoff is cut short once, so
    the mint goes out 2 s before the wait ends.

    :param monkeypatch: Pytest patch fixture for the mint, the clock and the jitter.
    :param retry_after: The ``Retry-After`` each 429 carries, if any.
    :returns: None.
    """
    clock = _SettableMonotonicTime()
    monkeypatch.setattr("omnigent.runner._entry.time", clock)
    monkeypatch.setattr(http_retry, "random", _NoJitter)
    started = clock.monotonic_s
    mint_times: list[float] = []

    def _limited_for_40s(
        mint_url: str, server_url: str, binding_token: str, **_kw: object
    ) -> tuple[str, float]:
        """Rate-limit every mint for the first 40 s, then mint."""
        mint_times.append(clock.monotonic_s - started)
        if clock.monotonic_s - started < 40.0:
            raise _rate_limited_mint(mint_url, retry_after)
        return "jwt", time.time() + 1800

    monkeypatch.setattr("omnigent.runner._entry._mint_managed_owner_token", _limited_for_40s)
    factory = _ManagedMintTokenFactory(
        "https://s.example.com/v1/runners/r/token", "https://s.example.com", "btok"
    )

    while (token := factory()) is None:
        limited = factory.call_with_rate_limit()[2]
        assert limited is not None
        clock.monotonic_s += limited[0]

    assert token == "jwt"
    assert mint_times == [0.0, 1.0, 3.0, 7.0, 15.0, 31.0, 43.0]


def test_managed_mint_factory_serves_cached_token_while_rate_limited(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A rate-limited refresh keeps serving the still-valid token, without re-minting.

    :param monkeypatch: Pytest patch fixture for the mint and the clock.
    :returns: None.
    """
    clock = _SettableMonotonicTime()
    monkeypatch.setattr("omnigent.runner._entry.time", clock)
    calls: list[int] = []

    def _mint_then_limited(
        mint_url: str, server_url: str, binding_token: str, **_kw: object
    ) -> tuple[str, float]:
        """Mint a token inside the refresh skew, then rate-limit the refresh."""
        calls.append(1)
        if len(calls) == 1:
            return "jwt-1", time.time() + 250
        raise _rate_limited_mint(mint_url, "30")

    monkeypatch.setattr("omnigent.runner._entry._mint_managed_owner_token", _mint_then_limited)
    factory = _ManagedMintTokenFactory(
        "https://s.example.com/v1/runners/r/token", "https://s.example.com", "btok"
    )

    assert factory() == "jwt-1"
    assert factory() == "jwt-1"
    assert factory.call_with_rate_limit()[2] is not None
    clock.monotonic_s += 10
    assert factory() == "jwt-1"
    assert len(calls) == 2


class _RateLimitedMintFactory:
    """Token factory whose mint stays rate limited for its first ``limited_calls`` snapshots."""

    declined = False

    def __init__(self, limited_calls: int) -> None:
        self.limited_calls = limited_calls
        self.calls = 0
        self.started = time.monotonic()

    def __call__(self) -> str | None:
        return "jwt"

    def call_with_rate_limit(self) -> tuple[str | None, bool, tuple[float, float] | None]:
        self.calls += 1
        if self.calls <= self.limited_calls:
            return None, False, (0.01, time.monotonic() - self.started)
        return "jwt", False, None


@pytest.mark.asyncio
@pytest.mark.parametrize("limited_calls", [2, 10**6], ids=["limit-lifts", "limit-outlasts-wait"])
async def test_runner_auth_waits_out_a_rate_limited_mint(
    monkeypatch: pytest.MonkeyPatch,
    limited_calls: int,
) -> None:
    """An async callback waits while the token mint is rate limited, for a bounded time.

    Nothing is sent while the mint is limited. The request goes out once a token
    is available; a limit outlasting the wait fails the request as before.

    :param monkeypatch: Pytest patch fixture for the wait bound and environment.
    :param limited_calls: How many token requests the mint stays limited for.
    :returns: None.
    """
    monkeypatch.setattr("omnigent.runner._entry._MINT_RATE_LIMIT_CALLBACK_WAIT_S", 0.2)
    monkeypatch.delenv("RUNNER_SERVER_URL", raising=False)
    sent: list[str | None] = []

    def _handler(request: httpx.Request) -> httpx.Response:
        sent.append(request.headers.get("Authorization"))
        return httpx.Response(200, json={"data": []})

    factory = _RateLimitedMintFactory(limited_calls)
    async with httpx.AsyncClient(
        transport=httpx.MockTransport(_handler),
        auth=_RunnerDatabricksAuth(factory),
        base_url="http://server.test",
    ) as client:
        if limited_calls > 2:
            started = time.monotonic()
            with pytest.raises(RunnerAuthRateLimitedError):
                await client.get("/v1/sessions/conv_test/items")
            assert time.monotonic() - started < 0.2 + 1.0
            assert sent == []
            return
        response = await client.get("/v1/sessions/conv_test/items")

    assert response.status_code == 200
    assert sent == ["Bearer jwt"]
    assert factory.calls == 3


@pytest.mark.asyncio
async def test_callbacks_wait_for_an_in_flight_mint_past_the_wait_bound(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A replacement mint that lands after the wait bound still serves waiting callbacks.

    That includes a callback that arrives while the mint runs. The mint client's own
    timeout bounds this wait, so a limit lifting near the end of the bound keeps the turn.

    :param monkeypatch: Pytest patch fixture for the wait bound, backoff, mint and environment.
    :returns: None.
    """
    wait_bound_s = 0.3
    monkeypatch.setattr("omnigent.runner._entry._MINT_RATE_LIMIT_CALLBACK_WAIT_S", wait_bound_s)
    monkeypatch.setattr("omnigent.runner._entry._MINT_RATE_LIMIT_INITIAL_BACKOFF_S", 0.05)
    monkeypatch.delenv("RUNNER_SERVER_URL", raising=False)
    minting = threading.Event()
    release = threading.Event()
    mints: list[int] = []

    def _limited_then_slow(
        mint_url: str, server_url: str, binding_token: str, **_kw: object
    ) -> tuple[str, float]:
        """Rate-limit the first mint; hold the replacement mint until released."""
        mints.append(1)
        if len(mints) == 1:
            raise _rate_limited_mint(mint_url)
        minting.set()
        release.wait(10)
        return "jwt", time.time() + 1800

    monkeypatch.setattr("omnigent.runner._entry._mint_managed_owner_token", _limited_then_slow)
    factory = _ManagedMintTokenFactory(
        "https://s.example.com/v1/runners/r/token", "https://s.example.com", "btok"
    )
    sent: list[str | None] = []

    def _handler(request: httpx.Request) -> httpx.Response:
        sent.append(request.headers.get("Authorization"))
        return httpx.Response(200)

    try:
        async with httpx.AsyncClient(
            transport=httpx.MockTransport(_handler),
            auth=_RunnerDatabricksAuth(factory),
            base_url="http://server.test",
        ) as client:
            first = asyncio.ensure_future(client.get("/v1/sessions/conv_a/items"))
            assert await asyncio.to_thread(minting.wait, 10)
            late = asyncio.ensure_future(client.get("/v1/sessions/conv_b/items"))
            finished, _ = await asyncio.wait({first, late}, timeout=3 * wait_bound_s)
            assert finished == set()
            release.set()
            responses = await asyncio.gather(first, late)
    finally:
        release.set()

    assert [response.status_code for response in responses] == [200, 200]
    assert sent == ["Bearer jwt", "Bearer jwt"]
    assert len(mints) == 2


class _MintedRightAfterSnapshotFactory:
    """Reports the cooldown in its snapshot; another callback's mint then lands at once."""

    declined = False

    def __init__(self) -> None:
        self.token: str | None = None

    def __call__(self) -> str | None:
        return self.token

    def call_with_rate_limit(self) -> tuple[str | None, bool, tuple[float, float] | None]:
        if self.token is None:
            self.token = "jwt"
            return None, False, (0.0, 1.0)
        return self.token, False, None


@pytest.mark.asyncio
async def test_runner_auth_decides_from_one_snapshot_when_a_mint_lands_concurrently(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A callback whose snapshot saw the cooldown retries and gets the token minted meanwhile.

    :param monkeypatch: Pytest patch fixture for the environment.
    :returns: None.
    """
    monkeypatch.delenv("RUNNER_SERVER_URL", raising=False)
    sent: list[str | None] = []

    def _handler(request: httpx.Request) -> httpx.Response:
        sent.append(request.headers.get("Authorization"))
        return httpx.Response(200)

    async with httpx.AsyncClient(
        transport=httpx.MockTransport(_handler),
        auth=_RunnerDatabricksAuth(_MintedRightAfterSnapshotFactory()),
        base_url="http://server.test",
    ) as client:
        response = await client.get("/v1/sessions/conv_test/items")

    assert response.status_code == 200
    assert sent == ["Bearer jwt"]


@pytest.mark.asyncio
async def test_concurrent_callbacks_share_one_mint_after_a_rate_limit(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Callbacks waiting on a rate-limited mint all complete once it lifts, on one mint.

    Each callback decides from one snapshot of the token, decline and rate limit,
    so a concurrent successful mint cannot leave a waiter with the no-token error.

    :param monkeypatch: Pytest patch fixture for the mint and environment.
    :returns: None.
    """
    monkeypatch.delenv("RUNNER_SERVER_URL", raising=False)
    mints: list[int] = []

    def _limited_once(
        mint_url: str, server_url: str, binding_token: str, **_kw: object
    ) -> tuple[str, float]:
        """Rate-limit the first mint for about a second, then mint."""
        mints.append(1)
        if len(mints) == 1:
            raise _rate_limited_mint(mint_url, "1")
        return "jwt", time.time() + 1800

    monkeypatch.setattr("omnigent.runner._entry._mint_managed_owner_token", _limited_once)
    factory = _ManagedMintTokenFactory(
        "https://s.example.com/v1/runners/r/token", "https://s.example.com", "btok"
    )

    def _echo_auth(request: httpx.Request) -> httpx.Response:
        return httpx.Response(200, json={"auth": request.headers.get("Authorization")})

    async with httpx.AsyncClient(
        transport=httpx.MockTransport(_echo_auth),
        auth=_RunnerDatabricksAuth(factory),
        base_url="http://server.test",
    ) as client:
        responses = await asyncio.gather(
            *(client.get(f"/v1/sessions/conv_{index}/items") for index in range(8))
        )

    assert [response.json()["auth"] for response in responses] == ["Bearer jwt"] * 8
    assert len(mints) == 2


def test_declined_latch_from_definitive_refusal_is_not_reset_on_rejection(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A genuine 400/404 decline stays latched when a bare request is rejected.

    Only a 5xx-latched decline (``declined_by_server_error``) is a guess
    worth retracting. A no-auth/header-mode server that answered 400/404
    definitively refused to mint; a later rejected bare request (e.g. an
    unrelated 403) must not make ``auth_flow`` re-probe the mint endpoint
    on every callback.

    :param monkeypatch: Pytest environment patch fixture.
    :returns: None.
    """
    calls: list[int] = []

    def _refuse(
        mint_url: str, server_url: str, binding_token: str, **_kw: object
    ) -> tuple[str, float]:
        """Answer every mint with the definitive 400 of a no-auth server."""
        calls.append(1)
        request = httpx.Request("POST", mint_url)
        raise httpx.HTTPStatusError(
            "no auth provider", request=request, response=httpx.Response(400, request=request)
        )

    monkeypatch.setattr("omnigent.runner._entry._mint_managed_owner_token", _refuse)

    factory = _ManagedMintTokenFactory(
        "https://s.example.com/v1/runners/r/token",
        "https://s.example.com",
        "btok",
    )
    assert factory() is None
    assert factory.declined is True
    assert factory.declined_by_server_error is False

    auth = _RunnerDatabricksAuth(factory)
    request = httpx.Request("GET", "http://server/v1/sessions/conv_1/agent/contents")
    gen = auth.auth_flow(request)
    bare = next(gen)
    assert "Authorization" not in bare.headers

    # A rejected bare request must NOT clear the definitive latch or re-mint.
    with pytest.raises(StopIteration):
        gen.send(httpx.Response(401))
    assert factory.declined is True
    assert len(calls) == 1


@pytest.mark.parametrize("rejection_status", [401, 403])
def test_managed_mint_factory_proxy_auth_failure_falls_through_to_sdk(
    monkeypatch: pytest.MonkeyPatch,
    rejection_status: int,
) -> None:
    """A 401/403 on the proxy bearer sets proxy_auth_failed → factory not installed."""
    calls: list[int] = []

    def _proxy_rejects(*args: Any, **kwargs: Any) -> tuple[str, float]:
        calls.append(1)
        request = httpx.Request("POST", "https://s.example.com/v1/runners/r/token")
        raise httpx.HTTPStatusError(
            str(rejection_status),
            request=request,
            response=httpx.Response(rejection_status, request=request),
        )

    monkeypatch.setenv("RUNNER_SERVER_URL", "https://s.example.com")
    monkeypatch.setenv("OMNIGENT_RUNNER_TUNNEL_BINDING_TOKEN", "bind-tok")
    monkeypatch.setenv("OMNIGENT_RUNNER_DELEGATED_AUTH", "1")
    monkeypatch.setattr("omnigent.runner._entry._mint_managed_owner_token", _proxy_rejects)

    factory = _ManagedMintTokenFactory(
        "https://s.example.com/v1/runners/r/token",
        "https://s.example.com",
        "bind-tok",
        proxy_bearer="expired-bearer",
    )
    result = factory()

    assert result is None
    assert factory.proxy_auth_failed is True
    assert factory.declined is False

    # _make_managed_mint_factory must not install the factory when the
    # construction probe gets a proxy auth failure.
    monkeypatch.setattr("omnigent.cli_auth.load_token", lambda _url: None)
    installed = _make_managed_mint_factory(
        "https://s.example.com", "bind-tok", proxy_bearer="expired-bearer"
    )
    assert installed is None


@pytest.mark.parametrize("rejection_status", [401, 403])
def test_initial_host_token_re_resolves_to_sdk_when_proxy_auth_fails(
    monkeypatch: pytest.MonkeyPatch,
    rejection_status: int,
) -> None:
    """When managed mint proxy_auth_fails, _InitialAuthTokenFactory falls back to SDK/OIDC."""

    class _SdkAuth:
        def current_token(self) -> str:
            return "sdk-token"

    def _resolve(*args: Any, **kwargs: Any) -> tuple[_SdkAuth, str]:
        return _SdkAuth(), "https://workspace.cloud.databricks.com"

    def _proxy_rejects(*args: Any, **kwargs: Any) -> tuple[str, float]:
        request = httpx.Request("POST", "https://app.databricksapps.com/v1/runners/r/token")
        raise httpx.HTTPStatusError(
            "rejected",
            request=request,
            response=httpx.Response(rejection_status, request=request),
        )

    monkeypatch.setenv("RUNNER_SERVER_URL", "https://app.databricksapps.com")
    monkeypatch.setenv("OMNIGENT_RUNNER_INITIAL_AUTH_TOKEN", "expired-host-bearer")
    monkeypatch.setenv("OMNIGENT_RUNNER_TUNNEL_BINDING_TOKEN", "bind-tok")
    monkeypatch.setenv("OMNIGENT_RUNNER_DELEGATED_AUTH", "1")
    monkeypatch.setattr("omnigent.cli_auth.load_token", lambda _url, **_kw: None)
    monkeypatch.setattr("omnigent.inner.databricks_executor._resolve_databricks_auth", _resolve)
    monkeypatch.setattr("omnigent.runner._entry._mint_managed_owner_token", _proxy_rejects)

    factory = _make_auth_token_factory()

    assert isinstance(factory, _InitialAuthTokenFactory)
    # Simulate the initial bearer expiring and being invalidated.
    factory.invalidate()

    # The fallback tries managed mint first (proxy bearer = expired-host-bearer).
    # That 401/403s → proxy_auth_failed → re-resolves to SDK/OIDC.
    token = factory()
    assert token == "sdk-token"


def test_managed_mint_403_after_prior_mint_latches_proxy_auth_failed_at_expiry(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A re-mint 403 latches ``proxy_auth_failed`` once the cache fully expires.

    The OMNI-2529 deadlock: an idle session crosses the owner JWT's 60-minute
    lifetime, so the re-mint presents the already-expired JWT as its own proxy
    bearer and the Apps edge answers 403. The old 401/403 branch only latched
    when no mint had *ever* succeeded, so this state set neither latch and
    ``auth_flow`` raised ``httpx.RequestError`` forever. Walks the full
    timeline: mint OK → 403 inside the refresh-skew window (cache still
    served, no latch) → 403 after full expiry (latch).

    :param monkeypatch: Pytest environment patch fixture.
    :returns: None.
    """
    calls: list[int] = []

    def _mint_ok_then_403(
        mint_url: str, server_url: str, binding_token: str, **_kw: object
    ) -> tuple[str, float]:
        """Mint once, then 403 every re-mint like an Apps edge on a dead bearer."""
        calls.append(1)
        if len(calls) == 1:
            return ("minted-jwt", time.time() + 3600)
        request = httpx.Request("POST", mint_url)
        raise httpx.HTTPStatusError(
            "Invalid Token", request=request, response=httpx.Response(403, request=request)
        )

    monkeypatch.setattr("omnigent.runner._entry._mint_managed_owner_token", _mint_ok_then_403)

    factory = _make_managed_mint_factory(
        "https://s.example.com", "btok", proxy_bearer="host-bearer"
    )
    assert factory is not None
    assert factory() == "minted-jwt"  # served from the probe's cache

    # 403 inside the refresh-skew window: the cached JWT is still valid, so it
    # keeps being served and nothing latches (the next attempt may succeed).
    factory._cached_expires_at = time.time() + 60.0
    assert factory() == "minted-jwt"
    assert factory.proxy_auth_failed is False
    assert factory.declined is False

    # 403 after full expiry: no still-valid cache remains, so the mint loop
    # cannot renew itself — proxy_auth_failed must latch so callers re-resolve
    # SDK/OIDC instead of failing closed on every callback.
    factory._cached_expires_at = time.time() - 1.0
    assert factory() is None
    assert factory.proxy_auth_failed is True
    assert factory.declined is False  # bare requests would be wrong here


def test_initial_host_token_re_resolves_to_sdk_when_remint_403s_after_expiry(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A post-install mint 403 at full expiry re-resolves SDK/OIDC in the same call.

    Extends the construction-time fallback above to the mid-session case: the
    managed mint worked (the runner ran on minted JWTs), then the session
    outlived the JWT and the re-mint 403s. The factory chain must hand the
    *current* request an SDK/OIDC token rather than returning ``None`` — one
    ``None`` here means a raised callback, and before the fix it was ``None``
    forever.

    :param monkeypatch: Pytest environment patch fixture.
    :returns: None.
    """

    class _SdkAuth:
        def current_token(self) -> str:
            return "sdk-token"

    def _resolve(*args: Any, **kwargs: Any) -> tuple[_SdkAuth, str]:
        return _SdkAuth(), "https://workspace.cloud.databricks.com"

    calls: list[int] = []

    def _mint_ok_then_403(*args: Any, **kwargs: Any) -> tuple[str, float]:
        calls.append(1)
        if len(calls) == 1:
            return ("minted-jwt", time.time() + 3600)
        request = httpx.Request("POST", "https://app.databricksapps.com/v1/runners/r/token")
        raise httpx.HTTPStatusError(
            "403", request=request, response=httpx.Response(403, request=request)
        )

    monkeypatch.setenv("RUNNER_SERVER_URL", "https://app.databricksapps.com")
    monkeypatch.setenv("OMNIGENT_RUNNER_INITIAL_AUTH_TOKEN", "host-bearer")
    monkeypatch.setenv("OMNIGENT_RUNNER_TUNNEL_BINDING_TOKEN", "bind-tok")
    monkeypatch.setenv("OMNIGENT_RUNNER_DELEGATED_AUTH", "1")
    monkeypatch.setattr("omnigent.cli_auth.load_token", lambda _url, **_kw: None)
    monkeypatch.setattr("omnigent.inner.databricks_executor._resolve_databricks_auth", _resolve)
    monkeypatch.setattr("omnigent.runner._entry._mint_managed_owner_token", _mint_ok_then_403)

    factory = _make_auth_token_factory()
    assert isinstance(factory, _InitialAuthTokenFactory)
    factory.invalidate()
    assert factory() == "minted-jwt"  # managed mint installed and serving

    mint_factory = factory._fallback_factory
    assert isinstance(mint_factory, _ManagedMintTokenFactory)
    # The session outlives the minted JWT, and the edge 403s the re-mint.
    mint_factory._cached_expires_at = time.time() - 1.0

    assert factory() == "sdk-token"


def test_initial_host_token_fallback_recovers_from_no_bearer_mint_decline(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A rejected host bearer's no-bearer mint fallback recovers, not fails closed.

    With no SDK/OIDC credential, the fallback mint's 401 (no session bound yet)
    sends the callback bare and re-mints once the bare request is rejected.
    Models the non-delegated launch path: an initial host bearer without
    ``OMNIGENT_RUNNER_DELEGATED_AUTH``.

    :param monkeypatch: Pytest environment patch fixture.
    :returns: None.
    """
    from omnigent.inner.databricks_executor import DatabricksAuthError

    def _no_databricks_creds(*args: object, **kwargs: object) -> tuple[object, str]:
        """Stand in for _resolve_databricks_auth with no Databricks config."""
        raise DatabricksAuthError("no Databricks config")

    calls: list[int] = []

    def _blip_then_401_then_mint(*args: Any, **kwargs: Any) -> tuple[str, float]:
        """Fail the boot probe, 401 the next mint, then mint fine."""
        calls.append(1)
        request = httpx.Request("POST", "https://s.example.com/v1/runners/r/token")
        if len(calls) == 1:
            raise httpx.ConnectError("server not listening yet")
        if len(calls) == 2:
            raise httpx.HTTPStatusError(
                "401", request=request, response=httpx.Response(401, request=request)
            )
        return ("jwt-bound", time.time() + 1800)

    monkeypatch.setenv("RUNNER_SERVER_URL", "https://s.example.com")
    monkeypatch.setenv("OMNIGENT_RUNNER_INITIAL_AUTH_TOKEN", "host-bearer")
    monkeypatch.setenv("OMNIGENT_RUNNER_TUNNEL_BINDING_TOKEN", "bind-tok")
    monkeypatch.delenv("OMNIGENT_RUNNER_DELEGATED_AUTH", raising=False)
    monkeypatch.setattr("omnigent.cli_auth.load_token", lambda _url, **_kw: None)
    monkeypatch.setattr("omnigent.cli_auth.refresh_stored_token", lambda _url: None)
    monkeypatch.setattr(
        "omnigent.inner.databricks_executor._resolve_databricks_auth", _no_databricks_creds
    )
    monkeypatch.setattr(
        "omnigent.runner._entry._mint_managed_owner_token", _blip_then_401_then_mint
    )

    factory = _make_auth_token_factory()
    assert isinstance(factory, _InitialAuthTokenFactory)
    factory.invalidate()

    auth = _RunnerDatabricksAuth(factory)
    gen = auth.auth_flow(httpx.Request("GET", "http://server/v1/sessions/conv_1/agent/contents"))
    bare = next(gen)  # must NOT raise (fail closed)
    assert "Authorization" not in bare.headers
    assert isinstance(factory._fallback_factory, _ManagedMintTokenFactory)

    retried = gen.send(httpx.Response(401))
    assert retried.headers.get("Authorization") == "Bearer jwt-bound"
    assert factory.declined is False


def test_mint_managed_owner_token_posts_binding_token_and_parses_response(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """The mint call targets the right URL with the binding-token header.

    Locks the runner->server contract: POST /v1/runners/{id}/token with
    the tunnel binding token in ``X-Omnigent-Runner-Tunnel-Token``,
    returning ``{"token", "expires_at"}``.

    :param monkeypatch: Pytest environment patch fixture.
    :returns: None.
    """
    captured: dict[str, str] = {}

    def _handler(request: httpx.Request) -> httpx.Response:
        """Capture the outgoing mint request and return a canned token."""
        captured["url"] = str(request.url)
        captured["method"] = request.method
        captured["binding_token"] = request.headers.get(RUNNER_TUNNEL_TOKEN_HEADER, "")
        return httpx.Response(200, json={"token": "owner-jwt", "expires_at": 1234567890})

    real_client = httpx.Client

    def _fake_client(**kwargs: Any) -> httpx.Client:
        """Build a real sync client backed by the capturing MockTransport."""
        return real_client(transport=httpx.MockTransport(_handler), **kwargs)

    monkeypatch.setattr("omnigent.runner._entry.httpx.Client", _fake_client)

    token, expires_at = _mint_managed_owner_token(
        "https://s.example.com/v1/runners/runner_token_abc/token",
        "https://s.example.com",
        "the-binding-token",
    )

    assert token == "owner-jwt"
    assert expires_at == 1234567890.0
    assert captured["method"] == "POST"
    assert captured["binding_token"] == "the-binding-token"
    assert captured["url"].endswith("/v1/runners/runner_token_abc/token")


def test_mint_managed_owner_token_includes_proxy_bearer_when_provided(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """proxy_bearer is forwarded as Authorization so an Apps proxy lets the request through."""
    captured: dict[str, str] = {}

    def _handler(request: httpx.Request) -> httpx.Response:
        captured["authorization"] = request.headers.get("authorization", "")
        captured["binding_token"] = request.headers.get(RUNNER_TUNNEL_TOKEN_HEADER, "")
        return httpx.Response(200, json={"token": "owner-jwt", "expires_at": 1234567890})

    real_client = httpx.Client

    def _fake_client(**kwargs: Any) -> httpx.Client:
        return real_client(transport=httpx.MockTransport(_handler), **kwargs)

    monkeypatch.setattr("omnigent.runner._entry.httpx.Client", _fake_client)

    _mint_managed_owner_token(
        "https://s.example.com/v1/runners/runner_token_abc/token",
        "https://s.example.com",
        "the-binding-token",
        proxy_bearer="host-initial-bearer",
    )

    assert captured["authorization"] == "Bearer host-initial-bearer"
    assert captured["binding_token"] == "the-binding-token"


def test_managed_mint_factory_promotes_minted_jwt_to_proxy_bearer(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """After the first mint, the factory uses the minted JWT as proxy bearer on re-mints."""
    mint_call_bearers: list[str | None] = []

    def _handler(request: httpx.Request) -> httpx.Response:
        mint_call_bearers.append(request.headers.get("authorization"))
        return httpx.Response(200, json={"token": "minted-jwt", "expires_at": time.time() + 1800})

    real_client = httpx.Client

    def _fake_client(**kwargs: Any) -> httpx.Client:
        return real_client(transport=httpx.MockTransport(_handler), **kwargs)

    monkeypatch.setattr("omnigent.runner._entry.httpx.Client", _fake_client)

    factory = _ManagedMintTokenFactory(
        "https://s.example.com/v1/runners/runner_token_abc/token",
        "https://s.example.com",
        "binding-token",
        proxy_bearer="seed-bearer",
    )

    # Force two mints by expiring the cache between calls.
    factory()
    factory._cached_expires_at = 0.0  # expire
    factory()

    assert mint_call_bearers[0] == "Bearer seed-bearer"
    assert mint_call_bearers[1] == "Bearer minted-jwt"


def test_runner_databricks_auth_injects_fresh_token_per_request() -> None:
    """``_RunnerDatabricksAuth`` calls the factory on every request.

    This is the mechanism that keeps the runner's httpx client
    authenticated after the initial OAuth token expires. If the
    factory is called only once (cached), HTTP callbacks to the
    Omnigent server break after 1 hour.

    :returns: None.
    """
    call_count = 0

    def _counting_factory() -> str:
        """Return incrementing tokens.

        :returns: Token string with call sequence number.
        """
        nonlocal call_count
        call_count += 1
        return f"tok-{call_count}"

    auth = _RunnerDatabricksAuth(_counting_factory)
    request = httpx.Request("GET", "http://server/v1/agents")

    # First request gets tok-1.
    gen = auth.auth_flow(request)
    sent = next(gen)
    assert sent.headers["Authorization"] == "Bearer tok-1"

    # Second request gets tok-2 — factory is called again, not cached.
    request2 = httpx.Request("GET", "http://server/v1/agents")
    gen2 = auth.auth_flow(request2)
    sent2 = next(gen2)
    assert sent2.headers["Authorization"] == "Bearer tok-2"

    # Factory was called twice — once per request.
    # If call_count == 1, the token was cached and HTTP callbacks
    # would break after expiry.
    assert call_count == 2, (
        f"Factory was called {call_count} time(s), expected 2. "
        f"If 1, the auth is caching the token instead of refreshing."
    )


def test_runner_databricks_auth_noop_without_factory() -> None:
    """No factory means no auth header — local unauthenticated servers.

    :returns: None.
    """
    auth = _RunnerDatabricksAuth(None)
    request = httpx.Request("GET", "http://localhost:8000/health")
    gen = auth.auth_flow(request)
    sent = next(gen)
    assert "Authorization" not in sent.headers


def _drive_auth_flow(
    auth: _RunnerDatabricksAuth,
    request: httpx.Request,
    response: httpx.Response,
) -> list[str]:
    """Drive ``auth_flow`` through one request → response → maybe-retry cycle.

    Returns the ``Authorization`` header captured *at yield time* for
    each yield, so the caller can distinguish initial vs retry tokens.
    Capturing at yield time matters: ``auth_flow`` mutates the same
    ``Request`` object's headers in place on retry, so reading the
    request after the retry would show only the latest token.

    :param auth: The auth object under test.
    :param request: The outgoing request.
    :param response: The response to feed back into the auth flow on
        the second yield, e.g. a 302 to ``/oidc/...``.
    :returns: List of bearer header values, length 1 (no retry) or 2
        (retry).
    """
    gen = auth.auth_flow(request)
    first_request = next(gen)
    captured: list[str] = [first_request.headers.get("Authorization", "")]
    try:
        retry_request = gen.send(response)
    except StopIteration:
        return captured
    captured.append(retry_request.headers.get("Authorization", ""))
    # Drain — auth_flow yields at most once after the response, then
    # exits without inspecting the second response.
    with pytest.raises(StopIteration):
        gen.send(httpx.Response(200))
    return captured


@pytest.mark.parametrize(
    "location",
    [
        # Real-world shape captured from the Omnigent HTTP path: the Apps
        # front door redirects directly to ``/oidc/...authorize``
        # with a ``redirect_uri`` of ``.../.auth/callback``.
        (
            "https://example.cloud.databricks.com/oidc/oauth2/v2.0/"
            "authorize?redirect_uri="
            "https%3A%2F%2Fapp.databricksapps.com%2F.auth%2Fcallback"
        ),
        # Path-only form (some Apps deployments).
        "/oidc/oauth2/v2.0/authorize",
        # Apps callback path, on the off chance it surfaces directly.
        "/.auth/callback?code=abc",
    ],
)
def test_runner_databricks_auth_remints_on_login_redirect(location: str) -> None:
    """A 302→login redirect re-mints the bearer and retries.

    This is the ``ness-tool-spin`` regression: the Databricks Apps
    front door bounces an expired bearer with a 302 to
    ``/oidc/...`` (or to a login HTML page whose ``next_url`` is
    the OIDC authorize endpoint) instead of returning 401, so a
    handler that only re-mints on 401 silently fails. Without the
    retry, ``ProxyMcpManager.call_tool`` raises and tool spinners
    in the UI never resolve.

    :param location: Redirect ``Location`` header value to test.
    :returns: None.
    """
    minted_tokens: list[str] = []

    def _factory() -> str:
        """Mint sequential tokens so the test can tell first vs retry apart.

        :returns: A unique token string per call.
        """
        token = f"tok-{len(minted_tokens) + 1}"
        minted_tokens.append(token)
        return token

    auth = _RunnerDatabricksAuth(_factory)
    request = httpx.Request("POST", "http://server/v1/sessions/conv_x/mcp")
    redirect = httpx.Response(302, headers={"Location": location})

    captured = _drive_auth_flow(auth, request, redirect)

    # First yield carries the original (now-stale) token; second yield
    # carries the freshly-minted token. Two yields means the retry
    # happened — without the fix this collapses to one yield and the
    # caller surfaces the 302 as a hard error.
    assert len(captured) == 2, (
        f"Expected one retry on login-redirect, got {len(captured)} yield(s). "
        f"If 1, the auth flow stopped after the redirect instead of "
        f"re-minting; this is the bug ProxyMcpManager hits as "
        f"\"MCP proxy call failed ... Redirect response '302 Found'\"."
    )
    assert captured[0] == "Bearer tok-1"
    assert captured[1] == "Bearer tok-2"
    # Two factory calls means a fresh token was minted for the retry,
    # not the cached stale one. If 1, the retry replayed the same
    # bearer and the Apps proxy would 302 again in production.
    assert minted_tokens == ["tok-1", "tok-2"]


@pytest.mark.parametrize(
    "location",
    [
        # Unrelated app-level redirect — must NOT trigger a re-mint.
        "/v1/agents/agent_abc",
        "https://other.example.com/some/path",
        # Empty Location (malformed redirect) — also not a login bounce.
        "",
    ],
)
def test_runner_databricks_auth_does_not_remint_on_unrelated_redirect(
    location: str,
) -> None:
    """A 3xx that isn't an Apps login bounce must NOT re-mint.

    Re-minting on every redirect would hide real application bugs and
    waste an OAuth token round-trip per follow. Only ``/oidc/`` and
    ``/.auth/`` redirects are treated as auth signals.

    :param location: Non-login redirect ``Location`` value.
    :returns: None.
    """
    factory_calls = 0

    def _factory() -> str:
        """Track how many tokens the auth flow minted.

        :returns: A constant token; the test asserts on call count.
        """
        nonlocal factory_calls
        factory_calls += 1
        return "tok"

    auth = _RunnerDatabricksAuth(_factory)
    request = httpx.Request("GET", "http://server/v1/agents/agent_abc")
    redirect = httpx.Response(302, headers={"Location": location} if location else {})

    captured = _drive_auth_flow(auth, request, redirect)

    # Only the initial request was sent — no retry. If 2, the auth
    # flow is treating non-login redirects as re-auth signals,
    # which would cause spurious token churn.
    assert len(captured) == 1
    # Factory was invoked exactly once for the initial request.
    # If 2, a retry was attempted despite the redirect not being
    # an Apps login bounce.
    assert factory_calls == 1


def test_runner_databricks_auth_remints_on_401() -> None:
    """The classic 401 path still re-mints (regression guard).

    The login-redirect fix added a parallel branch alongside the 401
    check; this test pins that the 401 path didn't regress.

    :returns: None.
    """
    minted_tokens: list[str] = []

    def _factory() -> str:
        """Return sequential tokens so first vs retry are distinguishable.

        :returns: Token string with a 1-indexed sequence number.
        """
        token = f"tok-{len(minted_tokens) + 1}"
        minted_tokens.append(token)
        return token

    auth = _RunnerDatabricksAuth(_factory)
    request = httpx.Request("GET", "http://server/v1/agents")
    unauthorized = httpx.Response(401)

    captured = _drive_auth_flow(auth, request, unauthorized)

    assert len(captured) == 2
    assert captured[1] == "Bearer tok-2"


@pytest.mark.asyncio
async def test_runner_databricks_auth_end_to_end_through_mock_transport() -> None:
    """End-to-end: a 302→/oidc/ becomes a 200 after the bearer refresh.

    This is the integration-shaped variant of the unit tests above.
    It exercises the actual ``httpx.AsyncClient`` send pipeline (auth
    flow → transport → auth flow → transport) so a regression in how
    the Auth class plugs into httpx is caught here, not just in
    isolation. Mirrors the production flow:

    1. Runner posts to ``/v1/sessions/{id}/mcp`` with stale bearer.
    2. Omnigent front door bounces with ``302 → /oidc/...authorize``.
    3. Runner re-mints, retries with fresh bearer, server returns 200.

    Without the login-redirect branch in ``auth_flow``, step 3 never
    happens and the call surfaces as a hard 302 to ``ProxyMcpManager``.

    :returns: None.
    """
    minted_tokens: list[str] = []
    seen_authz: list[str] = []

    def _factory() -> str:
        """Mint sequential tokens so the server can tell stale from fresh.

        :returns: Token string ``tok-1``, ``tok-2``, ...
        """
        token = f"tok-{len(minted_tokens) + 1}"
        minted_tokens.append(token)
        return token

    def _handler(request: httpx.Request) -> httpx.Response:
        """Reject the first bearer with a 302→OIDC; accept the second.

        :param request: Incoming httpx request from the client.
        :returns: 302 on the first call, 200 on the second.
        """
        seen_authz.append(request.headers.get("authorization", ""))
        if len(seen_authz) == 1:
            return httpx.Response(
                302,
                headers={
                    "Location": (
                        "https://workspace.example.com/oidc/oauth2/v2.0/authorize?state=abc"
                    ),
                },
            )
        return httpx.Response(200, json={"jsonrpc": "2.0", "id": 1, "result": {}})

    transport = httpx.MockTransport(_handler)
    async with httpx.AsyncClient(
        base_url="http://ap.example.com",
        auth=_RunnerDatabricksAuth(_factory),
        transport=transport,
    ) as client:
        resp = await client.post(
            "/v1/sessions/conv_abc/mcp",
            json={"jsonrpc": "2.0", "id": 1, "method": "tools/list"},
        )

    # 200 means the retry happened, the fresh bearer was accepted, and
    # the caller (ProxyMcpManager in production) sees a normal success.
    # If this assertion fails with status_code == 302, the auth flow
    # is not re-minting on the login-redirect path — the original bug.
    assert resp.status_code == 200
    # The server saw two distinct bearers: the stale one, then the
    # fresh one. Equal tokens here would mean the retry replayed the
    # cached value instead of asking the factory for a new one.
    assert seen_authz == ["Bearer tok-1", "Bearer tok-2"]
    assert minted_tokens == ["tok-1", "tok-2"]


def test_runner_tunnel_binding_token_from_env_returns_none_without_token(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Unauthenticated local servers do not get a tunnel binding token.

    :param monkeypatch: Pytest environment patch fixture.
    :returns: None.
    """
    monkeypatch.delenv("OMNIGENT_RUNNER_TUNNEL_BINDING_TOKEN", raising=False)

    assert _runner_tunnel_binding_token_from_env() is None


def test_runner_tunnel_binding_token_from_env_rejects_empty_token(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Configured empty tunnel binding tokens fail loud.

    :param monkeypatch: Pytest environment patch fixture.
    :returns: None.
    """
    monkeypatch.setenv("OMNIGENT_RUNNER_TUNNEL_BINDING_TOKEN", "  ")

    with pytest.raises(RuntimeError, match="must not be empty"):
        _runner_tunnel_binding_token_from_env()


def test_runner_tunnel_binding_token_from_env_strips_value(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Authenticated remote runners forward the binding token.

    :param monkeypatch: Pytest environment patch fixture.
    :returns: None.
    """
    monkeypatch.setenv("OMNIGENT_RUNNER_TUNNEL_BINDING_TOKEN", " bind-token ")

    assert _runner_tunnel_binding_token_from_env() == "bind-token"


def test_runner_parent_pid_from_env_returns_none_without_pid(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Manual runners can omit parent-pid watchdog wiring.

    :param monkeypatch: Pytest environment patch fixture.
    :returns: None.
    """
    monkeypatch.delenv("OMNIGENT_RUNNER_PARENT_PID", raising=False)

    assert _runner_parent_pid_from_env() is None


@pytest.mark.parametrize("value", ["  ", "not-a-pid", "0", "-1"])
def test_runner_parent_pid_from_env_rejects_invalid_pid(
    monkeypatch: pytest.MonkeyPatch,
    value: str,
) -> None:
    """Invalid parent-pid values fail before the runner starts.

    :param monkeypatch: Pytest environment patch fixture.
    :param value: Invalid environment value under test.
    :returns: None.
    """
    monkeypatch.setenv("OMNIGENT_RUNNER_PARENT_PID", value)

    with pytest.raises(RuntimeError, match="OMNIGENT_RUNNER_PARENT_PID"):
        _runner_parent_pid_from_env()


def test_runner_parent_pid_from_env_strips_value(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Configured parent pids are parsed from the environment.

    :param monkeypatch: Pytest environment patch fixture.
    :returns: None.
    """
    monkeypatch.setenv("OMNIGENT_RUNNER_PARENT_PID", " 12345 ")

    assert _runner_parent_pid_from_env() == 12345


def test_load_runner_idle_timeout_defaults_when_config_missing(
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
) -> None:
    """Missing runner config uses the default one-hour idle timeout.

    :param monkeypatch: Pytest environment patch fixture.
    :param tmp_path: Isolated config home.
    :returns: None.
    """
    monkeypatch.setenv("OMNIGENT_CONFIG_HOME", str(tmp_path))

    assert _load_runner_idle_timeout_s_from_config() == float(_DEFAULT_RUNNER_IDLE_TIMEOUT_S)


def test_load_runner_idle_timeout_reads_nested_runner_config(
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
) -> None:
    """``runner.idle_timeout_s`` configures the runner idle watchdog.

    :param monkeypatch: Pytest environment patch fixture.
    :param tmp_path: Isolated config home.
    :returns: None.
    """
    monkeypatch.setenv("OMNIGENT_CONFIG_HOME", str(tmp_path))
    (tmp_path / "config.yaml").write_text(
        "runner:\n  idle_timeout_s: 12.5\n",
        encoding="utf-8",
    )

    assert _load_runner_idle_timeout_s_from_config() == 12.5


@pytest.mark.parametrize("timeout_s", [86400, 0])
def test_create_app_native_pane_idle_windows_follow_runner_config(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path, timeout_s: int
) -> None:
    """Top-level native terminals survive the runner's idle window; sub-agent ones last an hour."""
    import omnigent.runner._entry as entry_mod

    class _FakeProcessManager:
        instance_dir = tmp_path

    monkeypatch.setenv("RUNNER_SERVER_URL", "http://runner.test")
    monkeypatch.setenv("OMNIGENT_CONFIG_HOME", str(tmp_path))
    monkeypatch.setenv("OMNIGENT_RUNNER_HOST_OWNS_GLOBAL_CLEANUP", "1")
    monkeypatch.delenv("OMNIGENT_NATIVE_PANE_IDLE_TIMEOUT_S", raising=False)
    (tmp_path / "config.yaml").write_text(f"runner:\n  idle_timeout_s: {timeout_s}\n")
    monkeypatch.setattr(tempfile, "tempdir", str(tmp_path))
    monkeypatch.setattr(
        "omnigent.runtime.harnesses.process_manager.HarnessProcessManager", _FakeProcessManager
    )
    monkeypatch.setattr(entry_mod.httpx, "AsyncClient", _TrackingAsyncClient)
    monkeypatch.setattr("omnigent.runner.identity.get_stable_runner_id", lambda: "runner-test-id")

    app = entry_mod.create_app(auth_resolved=True)
    reaper = app.state.native_pane_reaper
    assert reaper is not None
    assert reaper._idle_timeout_s == timeout_s
    if not timeout_s:
        assert reaper._sub_agent_idle_timeout_s == 0
        return
    resource_registry = app.state.session_resource_registry
    for conv in ("conv_idle", "conv_child"):
        resource_registry.terminal_registry._by_conversation[conv] = {
            ("codex", "main"): make_test_terminal_instance("codex", "main", tmp_path / conv)
        }
    monkeypatch.setattr(resource_registry, "terminal_resource_role", lambda *_args: "codex-native")
    subagent_work.register_child_session(
        "conv_child",
        parent_session_id="conv_parent",
        title="worker:child",
        tool="worker",
        session_name="child",
    )
    try:
        panes = reaper._list_native_panes()

        def reapable_at(now: float) -> set[str]:
            return {pane.conversation_id for pane in reaper._classify(now, panes, set())}

        assert reapable_at(0.0) == set()
        assert reapable_at(3599.0) == set()
        assert reapable_at(3600.0) == {"conv_child"}
        assert reapable_at(float(timeout_s)) == {"conv_idle", "conv_child"}
    finally:
        subagent_work.unregister_child_session("conv_child")


def test_load_runner_idle_timeout_zero_disables_watchdog(
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
) -> None:
    """``runner.idle_timeout_s: 0`` disables self-shutdown.

    :param monkeypatch: Pytest environment patch fixture.
    :param tmp_path: Isolated config home.
    :returns: None.
    """
    monkeypatch.setenv("OMNIGENT_CONFIG_HOME", str(tmp_path))
    (tmp_path / "config.yaml").write_text(
        "runner:\n  idle_timeout_s: 0\n",
        encoding="utf-8",
    )

    assert _load_runner_idle_timeout_s_from_config() == 0.0


@pytest.mark.parametrize(
    "config_text",
    [
        pytest.param("runner: disabled\n", id="runner-not-mapping"),
        pytest.param("runner:\n  idle_timeout_s: -1\n", id="negative"),
        pytest.param("runner:\n  idle_timeout_s: true\n", id="boolean"),
        pytest.param("runner:\n  idle_timeout_s: soon\n", id="string"),
    ],
)
def test_load_runner_idle_timeout_rejects_invalid_values(
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
    config_text: str,
) -> None:
    """Invalid idle-timeout config fails loud during runner startup.

    :param monkeypatch: Pytest environment patch fixture.
    :param tmp_path: Isolated config home.
    :param config_text: Invalid config body under test.
    :returns: None.
    """
    monkeypatch.setenv("OMNIGENT_CONFIG_HOME", str(tmp_path))
    (tmp_path / "config.yaml").write_text(config_text, encoding="utf-8")

    with pytest.raises(RuntimeError, match="runner"):
        _load_runner_idle_timeout_s_from_config()


def test_runner_threadpool_defaults_when_config_missing(
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
) -> None:
    """Missing runner config uses the default threadpool size.

    :param monkeypatch: Pytest environment patch fixture.
    :param tmp_path: Isolated config home.
    :returns: None.
    """
    monkeypatch.delenv("OMNIGENT_RUNNER_THREADPOOL_MAX_WORKERS", raising=False)
    monkeypatch.setenv("OMNIGENT_CONFIG_HOME", str(tmp_path))

    assert _runner_threadpool_max_workers() == _DEFAULT_RUNNER_THREADPOOL_MAX_WORKERS


def test_runner_threadpool_reads_nested_runner_config(
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
) -> None:
    """``runner.threadpool_max_workers`` configures the default executor size.

    :param monkeypatch: Pytest environment patch fixture.
    :param tmp_path: Isolated config home.
    :returns: None.
    """
    monkeypatch.delenv("OMNIGENT_RUNNER_THREADPOOL_MAX_WORKERS", raising=False)
    monkeypatch.setenv("OMNIGENT_CONFIG_HOME", str(tmp_path))
    (tmp_path / "config.yaml").write_text(
        "runner:\n  threadpool_max_workers: 4\n",
        encoding="utf-8",
    )

    assert _runner_threadpool_max_workers() == 4


def test_runner_threadpool_env_overrides_config(
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
) -> None:
    """The env override wins over the config file value.

    :param monkeypatch: Pytest environment patch fixture.
    :param tmp_path: Isolated config home.
    :returns: None.
    """
    monkeypatch.setenv("OMNIGENT_CONFIG_HOME", str(tmp_path))
    (tmp_path / "config.yaml").write_text(
        "runner:\n  threadpool_max_workers: 4\n",
        encoding="utf-8",
    )
    monkeypatch.setenv("OMNIGENT_RUNNER_THREADPOOL_MAX_WORKERS", "16")

    assert _runner_threadpool_max_workers() == 16


@pytest.mark.parametrize(
    "config_text",
    [
        pytest.param("runner: disabled\n", id="runner-not-mapping"),
        pytest.param("runner:\n  threadpool_max_workers: 0\n", id="zero"),
        pytest.param("runner:\n  threadpool_max_workers: -1\n", id="negative"),
        pytest.param("runner:\n  threadpool_max_workers: true\n", id="boolean"),
        pytest.param("runner:\n  threadpool_max_workers: many\n", id="string"),
    ],
)
def test_runner_threadpool_rejects_invalid_config(
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
    config_text: str,
) -> None:
    """Invalid threadpool config fails loud during runner startup.

    :param monkeypatch: Pytest environment patch fixture.
    :param tmp_path: Isolated config home.
    :param config_text: Invalid config body under test.
    :returns: None.
    """
    monkeypatch.delenv("OMNIGENT_RUNNER_THREADPOOL_MAX_WORKERS", raising=False)
    monkeypatch.setenv("OMNIGENT_CONFIG_HOME", str(tmp_path))
    (tmp_path / "config.yaml").write_text(config_text, encoding="utf-8")

    with pytest.raises(RuntimeError, match="runner"):
        _runner_threadpool_max_workers()


@pytest.mark.parametrize(
    "raw_env",
    [
        pytest.param("0", id="zero"),
        pytest.param("-3", id="negative"),
        pytest.param("lots", id="non-integer"),
    ],
)
def test_runner_threadpool_rejects_invalid_env(
    monkeypatch: pytest.MonkeyPatch,
    raw_env: str,
) -> None:
    """Invalid ``OMNIGENT_RUNNER_THREADPOOL_MAX_WORKERS`` fails loud.

    :param monkeypatch: Pytest environment patch fixture.
    :param raw_env: Invalid env value under test.
    :returns: None.
    """
    monkeypatch.setenv("OMNIGENT_RUNNER_THREADPOOL_MAX_WORKERS", raw_env)

    with pytest.raises(RuntimeError, match="THREADPOOL_MAX_WORKERS"):
        _runner_threadpool_max_workers()


@pytest.mark.parametrize(
    "config_text",
    [
        pytest.param(None, id="no-config"),
        pytest.param("runner:\n  idle_timeout_s: 5\n", id="no-sandbox-grants"),
        pytest.param("runner:\n  sandbox_grants:\n", id="empty-sandbox-grants"),
    ],
)
def test_load_runner_sandbox_grants_defaults_to_no_grants(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path, config_text: str | None
) -> None:
    """Hosts without ``runner.sandbox_grants`` grant nothing extra."""
    monkeypatch.setenv("OMNIGENT_CONFIG_HOME", str(tmp_path))
    if config_text is not None:
        (tmp_path / "config.yaml").write_text(config_text, encoding="utf-8")

    assert _load_runner_sandbox_grants_from_config() == ([], [])


def test_load_runner_sandbox_grants_reads_absolute_paths(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    """Configured grants keep their order and drop repeated entries."""
    monkeypatch.setenv("OMNIGENT_CONFIG_HOME", str(tmp_path))
    (tmp_path / "config.yaml").write_text(
        "runner:\n"
        "  sandbox_grants:\n"
        "    read_paths: [/srv/example/repo/.git, /srv/example/config, /srv/example/repo/.git]\n"
        "    write_paths: [/srv/example/cache]\n",
        encoding="utf-8",
    )

    assert _load_runner_sandbox_grants_from_config() == (
        ["/srv/example/repo/.git", "/srv/example/config"],
        ["/srv/example/cache"],
    )


@pytest.mark.parametrize(
    ("grants_yaml", "message"),
    [
        pytest.param(" [/srv/example]", "runner.sandbox_grants must be a mapping", id="list"),
        pytest.param(
            "\n    write_files: [/srv/example/file]",
            "runner.sandbox_grants.write_files is not supported",
            id="unknown-key",
        ),
        pytest.param(
            "\n    read_paths: /srv/example",
            "runner.sandbox_grants.read_paths must be a list",
            id="not-a-list",
        ),
        pytest.param(
            "\n    read_paths: [relative/dir]",
            "runner.sandbox_grants.read_paths entries must be absolute paths",
            id="relative",
        ),
        pytest.param(
            "\n    write_paths: ['~/cache']",
            "runner.sandbox_grants.write_paths entries must be absolute paths",
            id="home",
        ),
        pytest.param(
            "\n    read_paths: ['']",
            "runner.sandbox_grants.read_paths entries must be absolute paths",
            id="empty",
        ),
        pytest.param(
            "\n    read_paths: [42]",
            "runner.sandbox_grants.read_paths entries must be absolute paths",
            id="non-string",
        ),
        pytest.param(
            "\n    write_paths: [{path: /srv/example/cache, copy_on_write: true}]",
            "runner.sandbox_grants.write_paths entries must be absolute paths",
            id="copy-on-write",
        ),
    ],
)
def test_load_runner_sandbox_grants_rejects_invalid_values(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path, grants_yaml: str, message: str
) -> None:
    """Invalid host sandbox grants fail loud and name the offending field."""
    monkeypatch.setenv("OMNIGENT_CONFIG_HOME", str(tmp_path))
    (tmp_path / "config.yaml").write_text(
        f"runner:\n  sandbox_grants:{grants_yaml}\n", encoding="utf-8"
    )

    with pytest.raises(RuntimeError, match=message):
        _load_runner_sandbox_grants_from_config()


@pytest.mark.parametrize(
    "path",
    [
        pytest.param(r"\srv\example\cache", id="no-drive"),
        pytest.param(r"\cache\..\data", id="no-drive-parent"),
        pytest.param(r"C:cache", id="drive-relative"),
    ],
)
def test_load_runner_sandbox_grants_rejects_windows_paths_without_drive_root(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path, path: str
) -> None:
    """On Windows a grant must start at a drive root or UNC share, not just a backslash."""
    monkeypatch.setattr("omnigent.runner._entry.IS_WINDOWS", True)
    monkeypatch.setenv("OMNIGENT_CONFIG_HOME", str(tmp_path))
    (tmp_path / "config.yaml").write_text(
        f"runner:\n  sandbox_grants:\n    write_paths: ['{path}']\n", encoding="utf-8"
    )

    with pytest.raises(RuntimeError, match="write_paths entries must be absolute paths"):
        _load_runner_sandbox_grants_from_config()


def test_load_runner_sandbox_grants_reads_windows_drive_and_unc_paths(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    """Fully qualified Windows drive and UNC paths are valid host grants."""
    monkeypatch.setattr("omnigent.runner._entry.IS_WINDOWS", True)
    monkeypatch.setenv("OMNIGENT_CONFIG_HOME", str(tmp_path))
    (tmp_path / "config.yaml").write_text(
        "runner:\n"
        "  sandbox_grants:\n"
        "    read_paths: ['C:\\srv\\example\\repo\\.git']\n"
        "    write_paths: ['\\\\example-host\\share\\cache']\n",
        encoding="utf-8",
    )

    assert _load_runner_sandbox_grants_from_config() == (
        [r"C:\srv\example\repo\.git"],
        [r"\\example-host\share\cache"],
    )


@pytest.mark.asyncio
async def test_inactivity_monitor_requests_shutdown_when_idle() -> None:
    """Expired idle timeout requests graceful runner shutdown.

    :returns: None.
    """
    loop = asyncio.get_running_loop()
    shutdowns: list[str] = []

    await asyncio.wait_for(
        _run_inactivity_monitor(
            idle_timeout_s=0.01,
            get_last_activity=lambda: loop.time() - 1.0,
            has_active_work=lambda: False,
            request_shutdown=lambda: shutdowns.append("shutdown"),
            poll_interval_s=0.001,
        ),
        timeout=0.1,
    )

    assert shutdowns == ["shutdown"]


@pytest.mark.asyncio
async def test_inactivity_monitor_waits_for_active_work_to_finish() -> None:
    """Expired idle timeout does not stop a running agent turn.

    :returns: None.
    """
    loop = asyncio.get_running_loop()
    active = True
    shutdowns: list[str] = []

    task = asyncio.create_task(
        _run_inactivity_monitor(
            idle_timeout_s=0.01,
            get_last_activity=lambda: loop.time() - 1.0,
            has_active_work=lambda: active,
            request_shutdown=lambda: shutdowns.append("shutdown"),
            poll_interval_s=0.005,
        )
    )
    with pytest.raises(asyncio.TimeoutError):
        await asyncio.wait_for(asyncio.shield(task), timeout=0.03)
    assert shutdowns == []
    assert not task.done()

    active = False
    await asyncio.wait_for(task, timeout=0.1)
    assert shutdowns == ["shutdown"]


@pytest.mark.asyncio
async def test_inactivity_monitor_honors_activity_reset() -> None:
    """Recent activity delays shutdown until the new idle window expires.

    :returns: None.
    """
    loop = asyncio.get_running_loop()
    last_activity = loop.time()
    shutdowns: list[str] = []

    task = asyncio.create_task(
        _run_inactivity_monitor(
            idle_timeout_s=0.06,
            get_last_activity=lambda: last_activity,
            has_active_work=lambda: False,
            request_shutdown=lambda: shutdowns.append("shutdown"),
            poll_interval_s=0.005,
        )
    )
    with pytest.raises(asyncio.TimeoutError):
        await asyncio.wait_for(asyncio.shield(task), timeout=0.03)
    last_activity = loop.time()
    with pytest.raises(asyncio.TimeoutError):
        await asyncio.wait_for(asyncio.shield(task), timeout=0.04)
    assert shutdowns == []
    assert not task.done()

    await asyncio.wait_for(task, timeout=0.1)
    assert shutdowns == ["shutdown"]


def test_runner_last_activity_picks_the_newest_clock() -> None:
    """The combined reader returns the latest non-``None`` activity stamp.

    :returns: None.
    """
    assert _runner_last_activity(10.0, None, None) == 10.0
    assert _runner_last_activity(10.0, 12.5, None) == 12.5
    assert _runner_last_activity(10.0, None, 30.0) == 30.0
    assert _runner_last_activity(40.0, 12.5, 30.0) == 40.0


@pytest.mark.asyncio
async def test_inactivity_monitor_counts_forwarder_posts_as_activity() -> None:
    """A native forwarder still posting holds off the idle shutdown.

    Mirrors the mirrored-sub-agent scenario: the tunnel sees no server→runner
    traffic, but the in-process forwarder keeps POSTing the child's items.
    While posts land inside the idle window the monitor waits; one full idle
    window after the last post it shuts the runner down.

    :returns: None.
    """
    loop = asyncio.get_running_loop()
    dispatcher = RunnerEventDispatcher()
    tunnel_activity = loop.time()
    native_forwarder_health.clear()
    shutdowns: list[str] = []

    def _last_activity() -> float:
        return _runner_last_activity(
            tunnel_activity,
            dispatcher.last_dispatch_at,
            native_forwarder_health.last_post_at(),
        )

    task = asyncio.create_task(
        _run_inactivity_monitor(
            idle_timeout_s=0.08,
            get_last_activity=_last_activity,
            has_active_work=lambda: False,
            request_shutdown=lambda: shutdowns.append("shutdown"),
            poll_interval_s=0.005,
        )
    )
    try:
        # Forwarder posts every ~20ms keep the runner alive past several windows.
        for _ in range(8):
            native_forwarder_health.note_post_success()
            await asyncio.sleep(0.02)
        assert shutdowns == []
        assert not task.done()
        # Once the child stops streaming, the next idle window exits the runner.
        await asyncio.wait_for(task, timeout=1.0)
    finally:
        native_forwarder_health.clear()
        if not task.done():
            task.cancel()
            await asyncio.gather(task, return_exceptions=True)
    assert shutdowns == ["shutdown"]


@pytest.mark.asyncio
async def test_inactivity_monitor_counts_dispatched_events_as_activity() -> None:
    """A tunnel-acknowledged event batch also refreshes the activity clock.

    :returns: None.
    """
    loop = asyncio.get_running_loop()
    dispatcher = RunnerEventDispatcher()
    tunnel_activity = loop.time() - 100.0
    shutdowns: list[str] = []

    async def send(text: str) -> None:
        frame = decode_frame(text)
        assert isinstance(frame, EventBatchFrame)
        dispatcher.acknowledge(EventAckFrame(frame.id, len(frame.events)))

    dispatcher.ready(send)
    ack = await dispatcher.submit(
        "session-a",
        [
            {
                "type": "external_conversation_item",
                "data": {"source_id": "record-1", "item_type": "message", "item_data": {}},
            }
        ],
    )
    assert ack.applied == 1

    task = asyncio.create_task(
        _run_inactivity_monitor(
            idle_timeout_s=0.05,
            get_last_activity=lambda: _runner_last_activity(
                tunnel_activity, dispatcher.last_dispatch_at, None
            ),
            has_active_work=lambda: False,
            request_shutdown=lambda: shutdowns.append("shutdown"),
            poll_interval_s=0.005,
        )
    )
    with pytest.raises(asyncio.TimeoutError):
        await asyncio.wait_for(asyncio.shield(task), timeout=0.03)
    assert shutdowns == []
    await asyncio.wait_for(task, timeout=1.0)
    assert shutdowns == ["shutdown"]


def test_parent_process_is_alive_detects_current_process() -> None:
    """The liveness helper recognizes the current process id.

    :returns: None.
    """
    assert _parent_process_is_alive(os.getpid())


def test_parent_is_orphaned_false_for_live_parent() -> None:
    """Not orphaned while our real parent is alive and unchanged.

    :returns: None.
    """
    assert _parent_is_orphaned(os.getppid()) is False


def test_parent_is_orphaned_true_when_reparented() -> None:
    """Reparenting reads as orphaned even when the old pid is reused.

    ``os.kill(old_pid, 0)`` can succeed against an unrelated process that
    recycled the dead parent's pid, so the liveness probe alone would
    never trip. A ``getppid()`` that no longer matches the launcher is the
    reliable, PID-reuse-immune orphan signal.

    :returns: None.
    """
    # A pid that is definitely not our real parent (simulates having been
    # reparented away from the launcher after it died).
    assert _parent_is_orphaned(os.getppid() + 100000) is True


def test_run_parent_death_killer_requests_shutdown_then_hard_exits() -> None:
    """On parent death the killer asks for graceful shutdown, then hard-exits.

    Runs with an already-orphaned parent pid, an injected exit function,
    and a tiny grace so the real ``os._exit`` never fires and the test
    stays fast. Order matters: graceful shutdown is requested before the
    hard-exit backstop so a healthy event loop can win the race.

    :returns: None.
    """
    events: list[str] = []
    exit_calls: list[int] = []

    _run_parent_death_killer(
        os.getppid() + 100000,  # already "orphaned"
        lambda: events.append("shutdown"),
        poll_interval_s=0.01,
        grace_s=0.01,
        exit_fn=lambda code: (events.append("exit"), exit_calls.append(code)),
    )

    assert events == ["shutdown", "exit"]
    assert exit_calls == [0]


def test_run_parent_death_killer_stands_down_when_adopted() -> None:
    """An adopted runner survives the launcher's exit instead of dying.

    Even with an already-orphaned parent pid (the launcher has gone),
    a set ``adopted`` event makes the killer return WITHOUT requesting
    shutdown or hard-exiting. This is the runner side of the adopt flow: on
    a tmux detach the CLI adopts the runner so it keeps serving the web
    UI rather than being torn down with the local terminal.

    :returns: None.
    """
    import threading

    events: list[str] = []
    adopted = threading.Event()
    adopted.set()

    _run_parent_death_killer(
        os.getppid() + 100000,  # already "orphaned": launcher gone
        lambda: events.append("shutdown"),
        adopted=adopted,
        poll_interval_s=0.01,
        grace_s=0.01,
        exit_fn=lambda code: events.append("exit"),
    )

    assert events == [], (
        f"an adopted runner must not tear down, but observed {events}; the "
        "web UI would lose a still-live agent on a clean detach"
    )


def test_run_parent_death_killer_logs_reason_before_hard_exit(
    caplog: pytest.LogCaptureFixture,
) -> None:
    """The hard-exit backstop records why it is killing the runner.

    ``os._exit`` skips the exit-reason logging in the tunnel loop's
    ``finally`` block, so the killer must log the reason itself before
    hard-exiting — otherwise the parent-death path leaves no explanation
    in the runner log. Uses an already-orphaned pid, tiny grace, and an
    injected exit function so the real ``os._exit`` never fires.

    :param caplog: Pytest log capture fixture.
    :returns: None.
    """
    exit_calls: list[int] = []

    with caplog.at_level(logging.WARNING, logger="omnigent.runner._entry"):
        _run_parent_death_killer(
            os.getppid() + 100000,  # already "orphaned"
            lambda: None,
            poll_interval_s=0.01,
            grace_s=0.01,
            exit_fn=exit_calls.append,
        )

    assert exit_calls == [0]
    assert any(
        "runner exiting" in record.message and "parent process died" in record.message
        for record in caplog.records
    ), f"expected a parent-death exit log line, got {[r.message for r in caplog.records]}"


def _finish_work_killer(
    has_active_work: Callable[[], bool],
    *,
    finish_work_set: bool = True,
    finish_work_max_s: float = 5.0,
    signal_wait_s: float = 2.0,
) -> list[str]:
    """Run an already-orphaned killer with the finish-work path wired; return events."""
    import threading

    events: list[str] = []
    finish_work = threading.Event()
    if finish_work_set:
        finish_work.set()
    _run_parent_death_killer(
        os.getppid() + 100000,  # already "orphaned"
        lambda: events.append("stop"),
        finish_work=finish_work,
        has_active_work=has_active_work,
        request_idle_shutdown=lambda: events.append("idle_close"),
        poll_interval_s=0.01,
        grace_s=0.01,
        idle_grace_s=0.01,
        signal_wait_s=signal_wait_s,
        finish_work_max_s=finish_work_max_s,
        exit_fn=lambda code: events.append("exit"),
    )
    return events


def test_run_parent_death_killer_finishes_in_flight_work_after_hangup() -> None:
    """A hung-up host's runner closes as idle only after its turn finishes."""
    probes: list[str] = []

    def has_active_work() -> bool:
        probes.append("probe")
        if len(probes) == 2:
            raise RuntimeError("dictionary changed size during iteration")
        return len(probes) < 5

    events = _finish_work_killer(has_active_work)

    assert len(probes) == 5, "shutdown must wait until the work reports idle"
    assert events == ["idle_close", "exit"]


def test_run_parent_death_killer_without_hangup_stops_despite_active_work() -> None:
    """A plain parent death (``host stop``) waits out only the short finish-work
    grace window, then stops a busy runner instead of finishing its turn.

    The window lets a lagging hangup signal become visible; a plain death never
    sets it, so the runner stops once the window elapses.
    """
    started = time.monotonic()
    events = _finish_work_killer(lambda: True, finish_work_set=False, signal_wait_s=0.2)
    elapsed = time.monotonic() - started

    assert events == ["stop", "exit"]
    assert elapsed >= 0.2, "a busy non-hangup orphan must wait out the finish-work grace window"
    assert elapsed < 3.0, "it must stop at the grace window, not enter the finishing deadline"


def test_run_parent_death_killer_bounds_finishing_work(
    caplog: pytest.LogCaptureFixture,
) -> None:
    """Work that never finishes is stopped once the bound passes."""
    started = time.monotonic()
    with caplog.at_level(logging.WARNING, logger="omnigent.runner._entry"):
        events = _finish_work_killer(lambda: True, finish_work_max_s=0.05)
    elapsed = time.monotonic() - started

    assert events == ["stop", "exit"]
    assert any("did not finish" in record.message for record in caplog.records)
    assert elapsed < 2.0, "finishing work must stop at its bound, not run unbounded"


def test_run_parent_death_killer_idle_runner_exits_immediately_after_hangup() -> None:
    """An idle runner exits on a hangup exactly as on any parent death."""
    started = time.monotonic()
    events = _finish_work_killer(lambda: False)
    elapsed = time.monotonic() - started

    assert events == ["stop", "exit"]
    assert elapsed < 1.0, "an idle runner must skip the grace and finishing waits"


def test_run_parent_death_killer_waits_for_a_late_finish_work_signal() -> None:
    """A finish-work signal landing just after parent death still saves the turn.

    The signal is delivered through the event loop, which can lag the
    parent-death probe; the killer must not tear down a busy runner before a
    just-delivered hangup request becomes visible.
    """
    import threading

    events: list[str] = []
    finish_work = threading.Event()
    probes: list[str] = []

    def has_active_work() -> bool:
        probes.append("probe")
        return len(probes) < 4

    # The signal becomes visible only after the killer has already observed
    # the orphaned parent and begun waiting for it.
    threading.Timer(0.05, finish_work.set).start()

    _run_parent_death_killer(
        os.getppid() + 100000,  # already "orphaned"
        lambda: events.append("stop"),
        finish_work=finish_work,
        has_active_work=has_active_work,
        request_idle_shutdown=lambda: events.append("idle_close"),
        poll_interval_s=0.01,
        grace_s=0.5,
        signal_wait_s=0.5,
        idle_grace_s=0.01,
        finish_work_max_s=5.0,
        exit_fn=lambda code: events.append("exit"),
    )

    assert events == ["idle_close", "exit"], (
        "a finish-work signal arriving after parent death must still finish the turn"
    )


def test_work_still_active_treats_any_exception_as_active() -> None:
    """A probe failure of any type counts as active so the watchdog never dies."""

    def boom() -> bool:
        raise ValueError("state mutated during probe")

    assert _work_still_active(boom) is True


def test_ignore_finish_work_signal_until_handled_masks_the_default_kill() -> None:
    """A boot-time finish-work signal is ignored so it cannot kill the runner."""
    from omnigent.runner.identity import RUNNER_FINISH_WORK_SIGNAL

    if RUNNER_FINISH_WORK_SIGNAL is None:
        pytest.skip("no finish-work signal on this platform")
    previous = signal.getsignal(RUNNER_FINISH_WORK_SIGNAL)
    try:
        _ignore_finish_work_signal_until_handled()
        assert signal.getsignal(RUNNER_FINISH_WORK_SIGNAL) is signal.SIG_IGN
    finally:
        signal.signal(RUNNER_FINISH_WORK_SIGNAL, previous)


def test_install_crash_logging_records_uncaught_exception(
    caplog: pytest.LogCaptureFixture,
) -> None:
    """An uncaught exception is logged with its type before the process dies.

    This is the "runner randomly died" case: without the hook the only
    trace is a bare traceback on stderr. The installed ``sys.excepthook``
    must record the exception (with traceback) to the runner log and then
    defer to the previously-installed hook so default behavior is intact.

    :param caplog: Pytest log capture fixture.
    :returns: None.
    """
    original_hook = sys.excepthook
    forwarded: list[str] = []
    try:
        sys.excepthook = lambda *args: forwarded.append(args[0].__name__)
        _install_crash_logging()
        installed = sys.excepthook

        with caplog.at_level(logging.CRITICAL, logger="omnigent.runner._entry"):
            try:
                raise ValueError("boom")
            except ValueError:
                installed(*sys.exc_info())
    finally:
        sys.excepthook = original_hook

    assert forwarded == ["ValueError"], "the prior excepthook must still run"
    crash_records = [r for r in caplog.records if "uncaught" in r.message]
    assert crash_records, "expected the crash hook to log the uncaught exception"
    record = crash_records[0]
    assert "ValueError" in record.message
    assert record.exc_info is not None, "traceback must be attached for diagnosis"


@pytest.mark.asyncio
@pytest.mark.skipif(
    not hasattr(signal, "SIGTERM") or sys.platform == "win32",
    reason="POSIX signal delivery required",
)
async def test_install_signal_handlers_records_signal_reason() -> None:
    """A shutdown signal both sets the stop event and records its name.

    The recorded reason is what the exit-log line reports, so it must
    carry the specific signal (e.g. ``SIGTERM``) that stopped the runner
    rather than a generic "shutdown requested". Delivers a real SIGTERM to
    this process and waits for the loop handler to fire.

    :returns: None.
    """
    from omnigent.runner._entry import _install_signal_handlers

    stop_event = asyncio.Event()
    reasons: list[str] = []
    _install_signal_handlers(stop_event, record_reason=reasons.append)
    try:
        os.kill(os.getpid(), signal.SIGTERM)
        await asyncio.wait_for(stop_event.wait(), timeout=2.0)
    finally:
        loop = asyncio.get_running_loop()
        for sig in (signal.SIGINT, signal.SIGTERM):
            loop.remove_signal_handler(sig)

    assert reasons == ["received SIGTERM"]


@pytest.mark.asyncio
@pytest.mark.skipif(
    not hasattr(signal, "SIGUSR2") or sys.platform == "win32",
    reason="POSIX signal delivery required",
)
async def test_install_signal_handlers_finish_work_signal_sets_event() -> None:
    """The host's hangup signal flags in-flight work to finish, without stopping."""
    import threading

    from omnigent.runner.identity import RUNNER_FINISH_WORK_SIGNAL

    assert RUNNER_FINISH_WORK_SIGNAL is not None
    stop_event = asyncio.Event()
    finish_work = threading.Event()
    _install_signal_handlers(stop_event, finish_work_event=finish_work)
    loop = asyncio.get_running_loop()
    try:
        os.kill(os.getpid(), RUNNER_FINISH_WORK_SIGNAL)
        deadline = time.monotonic() + 2.0
        while not finish_work.is_set() and time.monotonic() < deadline:
            await asyncio.sleep(0.01)
    finally:
        for sig in (signal.SIGINT, signal.SIGTERM, RUNNER_FINISH_WORK_SIGNAL):
            loop.remove_signal_handler(sig)

    assert finish_work.is_set()
    assert not stop_event.is_set()


@pytest.mark.asyncio
@pytest.mark.skipif(
    not hasattr(signal, "SIGUSR2") or sys.platform == "win32",
    reason="POSIX signal delivery required",
)
async def test_install_signal_handlers_degraded_finish_work_replaces_sig_ign(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A degraded loop installs a plain finish-work handler, never leaving SIG_IGN.

    SIG_IGN survives exec, so a persisted boot-time ignore would silently leak
    into agent subprocesses. When loop registration fails, a plain handler must
    take its place: it resets to the default on exec and still records the
    hangup for the parent-death backstop.
    """
    import threading

    from omnigent.runner.identity import RUNNER_FINISH_WORK_SIGNAL

    assert RUNNER_FINISH_WORK_SIGNAL is not None
    loop = asyncio.get_running_loop()

    def _broken_add_signal_handler(sig: int, *args: Any) -> None:
        raise RuntimeError("the fd 6 must be in non-blocking mode")

    monkeypatch.setattr(loop, "add_signal_handler", _broken_add_signal_handler)
    # Boot ignores the signal; the degraded install must swap SIG_IGN out.
    previous = signal.getsignal(RUNNER_FINISH_WORK_SIGNAL)
    signal.signal(RUNNER_FINISH_WORK_SIGNAL, signal.SIG_IGN)
    finish_work = threading.Event()
    try:
        _install_signal_handlers(asyncio.Event(), finish_work_event=finish_work)
        handler = signal.getsignal(RUNNER_FINISH_WORK_SIGNAL)
        assert handler is not signal.SIG_IGN
        assert callable(handler)
        os.kill(os.getpid(), RUNNER_FINISH_WORK_SIGNAL)
        deadline = time.monotonic() + 2.0
        while not finish_work.is_set() and time.monotonic() < deadline:
            await asyncio.sleep(0.01)
        assert finish_work.is_set()
    finally:
        signal.signal(RUNNER_FINISH_WORK_SIGNAL, previous)


@pytest.mark.asyncio
@pytest.mark.skipif(
    not hasattr(signal, "SIGUSR2") or sys.platform == "win32",
    reason="POSIX signal delivery required",
)
async def test_install_signal_handlers_replaces_sig_ign_when_loop_lacks_signals(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A loop that cannot register signals still swaps the boot-time SIG_IGN out.

    ``add_signal_handler`` raises ``NotImplementedError`` on loops without signal
    support. That is suppressed without marking the install degraded, so the
    inherited SIG_IGN must still be replaced or it would survive exec and stop
    the runner from ever observing a hangup.
    """
    import threading

    from omnigent.runner.identity import RUNNER_FINISH_WORK_SIGNAL

    assert RUNNER_FINISH_WORK_SIGNAL is not None
    loop = asyncio.get_running_loop()

    def _unsupported_add_signal_handler(sig: int, *args: Any) -> None:
        raise NotImplementedError("signals are not supported on this loop")

    monkeypatch.setattr(loop, "add_signal_handler", _unsupported_add_signal_handler)
    previous = signal.getsignal(RUNNER_FINISH_WORK_SIGNAL)
    signal.signal(RUNNER_FINISH_WORK_SIGNAL, signal.SIG_IGN)
    finish_work = threading.Event()
    try:
        _install_signal_handlers(asyncio.Event(), finish_work_event=finish_work)
        handler = signal.getsignal(RUNNER_FINISH_WORK_SIGNAL)
        assert handler is not signal.SIG_IGN
        assert callable(handler)
        os.kill(os.getpid(), RUNNER_FINISH_WORK_SIGNAL)
        deadline = time.monotonic() + 2.0
        while not finish_work.is_set() and time.monotonic() < deadline:
            await asyncio.sleep(0.01)
        assert finish_work.is_set()
    finally:
        signal.signal(RUNNER_FINISH_WORK_SIGNAL, previous)


@pytest.mark.asyncio
@pytest.mark.skipif(
    not hasattr(signal, "SIGHUP") or sys.platform == "win32",
    reason="POSIX signal dispositions",
)
async def test_install_signal_handlers_leaves_sighup_alone() -> None:
    """SIGHUP keeps its disposition, so a standalone or adopted runner still dies by it.

    Host-managed runners live in their own session and learn about a hangup
    through the host's finish-work signal instead.
    """
    import threading

    from omnigent.runner.identity import RUNNER_FINISH_WORK_SIGNAL

    before = signal.getsignal(signal.SIGHUP)
    finish_work = threading.Event()
    loop = asyncio.get_running_loop()
    _install_signal_handlers(asyncio.Event(), finish_work_event=finish_work)
    try:
        assert signal.getsignal(signal.SIGHUP) is before
        assert not finish_work.is_set()
    finally:
        for sig in (signal.SIGINT, signal.SIGTERM, RUNNER_FINISH_WORK_SIGNAL):
            if sig is not None:
                loop.remove_signal_handler(sig)


@pytest.mark.asyncio
@pytest.mark.skipif(
    not hasattr(signal, "SIGTERM") or sys.platform == "win32",
    reason="POSIX signal delivery required",
)
async def test_install_signal_handlers_marks_shutting_down() -> None:
    """A shutdown signal marks the runner shutting-down state before teardown.

    ``_publish_terminal_exit`` reads this state to tell an intentional stop
    (SIGTERM/SIGINT, whose teardown races the terminal watcher) from a real
    terminal crash — it must be set as soon as the signal is handled, not
    after any teardown. Delivers a real SIGTERM to this process.

    :returns: None.
    """
    from omnigent.runner._entry import _install_signal_handlers

    stop_event = asyncio.Event()
    marked: list[bool] = []
    _install_signal_handlers(
        stop_event,
        mark_shutting_down=lambda: marked.append(True),
    )
    try:
        os.kill(os.getpid(), signal.SIGTERM)
        await asyncio.wait_for(stop_event.wait(), timeout=2.0)
    finally:
        loop = asyncio.get_running_loop()
        for sig in (signal.SIGINT, signal.SIGTERM):
            loop.remove_signal_handler(sig)

    assert marked == [True]


def test_install_crash_logging_is_idempotent() -> None:
    """Installing the crash hook twice does not stack wrappers.

    ``main`` runs once per process, but tests call it repeatedly; a
    non-idempotent install would chain a new wrapper each time and log the
    same crash N times. The second install must be a no-op.

    :returns: None.
    """
    original_hook = sys.excepthook
    try:
        _install_crash_logging()
        first = sys.excepthook
        _install_crash_logging()
        assert sys.excepthook is first, "second install must not re-wrap"
    finally:
        sys.excepthook = original_hook


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("host_owns_global_cleanup", "expected_sweep_orphans"),
    [(True, False), (False, True)],
)
async def test_runner_shutdown_closes_terminal_registry(
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
    host_owns_global_cleanup: bool,
    expected_sweep_orphans: bool,
) -> None:
    """The --server local runner shuts down terminal-owned resources.

    ``examples/databricks_coding_agent.yaml`` exposes terminal tools,
    and in ``omnigent run --server`` mode those terminals are owned
    by the local tunnel runner. This test drives the runner app
    startup/shutdown hooks directly and verifies shutdown includes the
    TerminalRegistry, not just harness subprocesses and MCPs.
    """
    import omnigent.runner._entry as entry_mod

    process_managers: list[_FakeProcessManager] = []
    terminal_registries: list[_TrackingTerminalRegistry] = []
    mcp_managers: list[_TrackingMcpManager] = []
    async_clients: list[_TrackingAsyncClient] = []
    sync_clients: list[_TrackingSyncClient] = []
    terminal_sweeps: list[int] = []
    bridge_sweeps: list[int] = []
    opencode_reconciles: list[int] = []
    watching = False
    watchdog_roles: list[str] = []
    stall_records: queue.Queue[logging.LogRecord] = queue.Queue()

    class Capture(logging.Handler):
        def emit(self, record: logging.LogRecord) -> None:
            stall_records.put(record)

    @contextmanager
    def monitor(**kwargs: Any):
        nonlocal watching
        watchdog_roles.append(kwargs["process_role"])
        watching = True
        try:
            with watchdog.monitor_event_loop(
                **kwargs,
                stall_threshold_s=budget(0.2),
                sample_interval_s=budget(0.02),
            ):
                yield
        finally:
            watching = False

    class _FakeProcessManager:
        def __init__(self) -> None:
            self.started = False
            self.shutdown_called = False
            self.instance_dir = Path("/tmp/omnigent-test/ap-test")
            process_managers.append(self)

        async def start(self, *, sweep_orphans: bool = True) -> None:
            assert not watching
            assert sweep_orphans is expected_sweep_orphans
            self.started = True

        async def shutdown(self) -> None:
            assert not watching
            self.shutdown_called = True

    def _terminal_registry_factory(
        *,
        conversation_link_base_url: str | None = None,
    ) -> _TrackingTerminalRegistry:
        registry = _TrackingTerminalRegistry(
            conversation_link_base_url=conversation_link_base_url,
        )
        terminal_registries.append(registry)
        return registry

    def _mcp_manager_factory(stdio_cwd: Path | None = None) -> _TrackingMcpManager:
        manager = _TrackingMcpManager(stdio_cwd=stdio_cwd)
        mcp_managers.append(manager)
        return manager

    real_async_client = httpx.AsyncClient

    def _async_client_factory(*args: Any, **kwargs: Any) -> Any:
        if "base_url" not in kwargs:
            # The routing transport's inner network client, which is not the runner's client.
            return real_async_client(*args, **kwargs)
        client = _TrackingAsyncClient()
        async_clients.append(client)
        return client

    def _sync_client_factory(*args: Any, **kwargs: Any) -> _TrackingSyncClient:
        del args, kwargs
        client = _TrackingSyncClient()
        sync_clients.append(client)
        return client

    monkeypatch.setenv("RUNNER_SERVER_URL", "http://runner.test")
    if host_owns_global_cleanup:
        monkeypatch.setenv("OMNIGENT_RUNNER_HOST_OWNS_GLOBAL_CLEANUP", "1")
    else:
        monkeypatch.delenv("OMNIGENT_RUNNER_HOST_OWNS_GLOBAL_CLEANUP", raising=False)
    monkeypatch.setattr(
        "omnigent.inner.terminal.reap_orphaned_terminals",
        lambda: terminal_sweeps.append(1) or 0,
    )
    monkeypatch.setattr(
        "omnigent.native.native_bridge_common.reap_orphaned_native_bridge_dirs",
        lambda: bridge_sweeps.append(1) or 0,
    )
    monkeypatch.setattr(
        "omnigent.harnesses.opencode_native.process_registry."
        "reconcile_opencode_native_process_registry",
        lambda: opencode_reconciles.append(1),
    )
    monkeypatch.setattr(
        "omnigent.runtime.harnesses.process_manager.HarnessProcessManager",
        _FakeProcessManager,
    )
    monkeypatch.setattr(
        "omnigent.terminals.TerminalRegistry",
        _terminal_registry_factory,
    )
    monkeypatch.setattr(entry_mod.httpx, "AsyncClient", _async_client_factory)
    monkeypatch.setattr(entry_mod.httpx, "Client", _sync_client_factory)
    monkeypatch.setattr(entry_mod, "_make_auth_token_factory", lambda: None)
    monkeypatch.setattr(
        "omnigent.runner.identity.get_stable_runner_id",
        lambda: "runner-test-id",
    )
    monkeypatch.setattr(entry_mod, "monitor_event_loop", monitor, raising=False)

    app = entry_mod.create_app()
    # starlette 1.x removed Router.startup/shutdown; drive the lifespan instead.
    handler = Capture()
    watchdog._logger.addHandler(handler)
    try:
        async with app.router.lifespan_context(app):
            # Block only this test loop until the independent watchdog captures it.
            record = stall_records.get(timeout=budget(2))
            assert watching
            assert record.event_name == "runner_event_loop_stalled"
            assert "test_runner_shutdown_closes_terminal_registry" in record.captured_stack_trace
    finally:
        watchdog._logger.removeHandler(handler)
        handler.close()

    assert watchdog_roles == ["runner"]
    assert not watching
    assert process_managers and process_managers[0].started
    assert process_managers[0].shutdown_called
    assert terminal_sweeps == ([] if host_owns_global_cleanup else [1])
    assert bridge_sweeps == ([] if host_owns_global_cleanup else [1])
    assert opencode_reconciles == ([] if host_owns_global_cleanup else [1])
    assert terminal_registries and terminal_registries[0].shutdown_called
    assert terminal_registries[0].conversation_link_base_url == "http://runner.test"
    # In Omnigent mode (P1) the entry point passes mcp_manager=None; MCP calls are
    # routed per-session through ProxyMcpManager (runner/proxy_mcp_manager.py)
    # instead of a shared RunnerMcpManager. No RunnerMcpManager is created on
    # startup, so mcp_managers is empty — that is the correct post-P1 behavior.
    assert not mcp_managers, (
        "RunnerMcpManager should not be created by create_app() in Omnigent mode; "
        "MCP calls are proxied per-session through ProxyMcpManager"
    )
    assert async_clients and async_clients[0].closed
    # No sync httpx.Client is wired into the runner after the DBOS
    # removal — the legacy idle-sync client used by background
    # polling was deleted with that path. If a future change
    # reintroduces a sync client, the factory above will catch it
    # and the equivalent assertion can return.


def test_runner_workspace_from_env_returns_none_without_value(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Runner workspace is optional process wiring.

    :param monkeypatch: Pytest environment patch fixture.
    :returns: None.
    """
    monkeypatch.delenv("OMNIGENT_RUNNER_WORKSPACE", raising=False)

    assert _runner_workspace_from_env() is None


def test_runner_workspace_from_env_rejects_empty_value(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Configured empty runner workspaces fail loud.

    :param monkeypatch: Pytest environment patch fixture.
    :returns: None.
    """
    monkeypatch.setenv("OMNIGENT_RUNNER_WORKSPACE", "  ")

    with pytest.raises(RuntimeError, match="must not be empty"):
        _runner_workspace_from_env()


def test_runner_workspace_from_env_resolves_value(
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
) -> None:
    """Configured runner workspace is normalized to an absolute path.

    :param monkeypatch: Pytest environment patch fixture.
    :param tmp_path: Temporary workspace path.
    :returns: None.
    """
    workspace = tmp_path / "project"
    monkeypatch.setenv("OMNIGENT_RUNNER_WORKSPACE", f" {workspace} ")

    assert _runner_workspace_from_env() == workspace.resolve()


@pytest.mark.asyncio
async def test_resolve_agent_spec_from_server_returns_none_for_404(
    tmp_path: Path,
) -> None:
    """A missing agent is the only non-200 status mapped to ``None``.

    :param tmp_path: Temporary spec cache root.
    :returns: None.
    """
    requested_paths: list[str] = []

    def _handler(request: httpx.Request) -> httpx.Response:
        """
        Return a 404 response and record the requested path.

        :param request: Incoming mocked HTTP request.
        :returns: A 404 response.
        """
        requested_paths.append(request.url.path)
        return httpx.Response(404)

    async with httpx.AsyncClient(
        transport=httpx.MockTransport(_handler),
        base_url="http://server.test",
    ) as client:
        spec = await _resolve_agent_spec_from_server(
            client, _AgentSpecCache(tmp_path), "ag_missing", session_id="conv_test"
        )

    assert spec is None
    assert requested_paths == ["/v1/sessions/conv_test/agent/contents"]
    # 404 should not create a cache directory because no bundle
    # was present to extract.
    assert list(tmp_path.iterdir()) == []


def _spec_bundle(name: str) -> bytes:
    """Build a minimal agent bundle tarball named ``name``."""
    config = f"spec_version: 1\nname: {name}\nexecutor:\n  config:\n    harness: claude-sdk\n"
    buf = io.BytesIO()
    with tarfile.open(fileobj=buf, mode="w:gz") as tf:
        info = tarfile.TarInfo(name="config.yaml")
        info.size = len(config)
        tf.addfile(info, io.BytesIO(config.encode()))
    return buf.getvalue()


@pytest.mark.parametrize(
    ("header", "allowed"),
    [(None, True), ("false", True), ("true", False), (" TRUE ", False), ("unexpected", False)],
)
async def test_resolve_agent_spec_requires_an_unredacted_bundle(
    tmp_path: Path, header: str | None, allowed: bool
) -> None:
    headers = {} if header is None else {"X-Agent-Bundle-Redacted": header}
    async with httpx.AsyncClient(
        transport=httpx.MockTransport(
            lambda _: httpx.Response(200, content=_spec_bundle("runner-agent"), headers=headers)
        ),
        base_url="http://server.test",
    ) as client:
        cache = _AgentSpecCache(tmp_path / "cache")
        if allowed:
            resolved = await _resolve_agent_spec_from_server(client, cache, "agent", "session")
            assert resolved is not None and resolved.spec.name == "runner-agent"
        else:
            with pytest.raises(RuntimeError, match="redacted agent bundle"):
                await _resolve_agent_spec_from_server(client, cache, "agent", "session")
            assert not (tmp_path / "cache").exists()


@pytest.mark.parametrize("cached", [False, True])
async def test_resolve_agent_spec_keeps_loop_responsive_during_bundle_load(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, cached: bool
) -> None:
    from omnigent import spec as spec_module

    cache = _AgentSpecCache(tmp_path)
    bundle = _spec_bundle("cached-agent")
    load_entered = threading.Event()
    heartbeat_served = threading.Event()
    original_load = spec_module.load

    def blocked_load(*args: Any, **kwargs: Any) -> Any:
        load_entered.set()
        assert heartbeat_served.wait(5), "bundle loading blocked the runner event loop"
        return original_load(*args, **kwargs)

    async def heartbeat() -> None:
        assert await asyncio.to_thread(load_entered.wait, 5)
        heartbeat_served.set()

    async with httpx.AsyncClient(
        transport=httpx.MockTransport(lambda _: httpx.Response(200, content=bundle)),
        base_url="http://server.test",
    ) as client:
        if cached:
            await _resolve_agent_spec_from_server(client, cache, "ag_cached", "conv_test")
        monkeypatch.setattr(spec_module, "load", blocked_load)
        pulse = asyncio.create_task(heartbeat())
        try:
            resolved = await _resolve_agent_spec_from_server(
                client, cache, "ag_cached", "conv_test"
            )
        finally:
            heartbeat_served.set()
            await pulse

    assert resolved is not None and resolved.spec.name == "cached-agent"


@pytest.mark.asyncio
async def test_resolve_agent_spec_from_server_extracts_each_fetch_separately(
    tmp_path: Path,
) -> None:
    """Each fetch extracts into its own directory, including repeated identical bundles.

    :param tmp_path: Temporary spec cache root.
    :returns: None.
    """

    cache = _AgentSpecCache(tmp_path)
    original = _spec_bundle("cached-agent")
    served = [original, original, _spec_bundle("re-added")]
    requested_paths: list[str] = []

    def _handler(request: httpx.Request) -> httpx.Response:
        requested_paths.append(request.url.path)
        return httpx.Response(200, content=served.pop(0), headers={"X-Agent-Version": "1"})

    async with httpx.AsyncClient(
        transport=httpx.MockTransport(_handler),
        base_url="http://server.test",
    ) as client:
        resolved = [
            await _resolve_agent_spec_from_server(
                client, cache, "ag_cached", session_id="conv_test"
            )
            for _ in range(3)
        ]

    assert [spec.name for spec in resolved if spec is not None] == [
        "cached-agent",
        "cached-agent",
        "re-added",
    ]
    assert requested_paths == ["/v1/sessions/conv_test/agent/contents"] * 3
    assert resolved[0] is not None and resolved[1] is not None
    assert resolved[0].workdir != resolved[1].workdir
    assert sorted(path.name.startswith("ag_cached-v1-") for path in tmp_path.iterdir()) == [
        True,
        True,
        True,
    ]


async def test_resolve_agent_spec_from_server_applies_host_sandbox_grants(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Grants from the host's config reach the sandbox of a server-fetched bundle."""
    config_home = tmp_path / "config-home"
    config_home.mkdir()
    monkeypatch.setenv("OMNIGENT_CONFIG_HOME", str(config_home))
    (config_home / "config.yaml").write_text(
        "runner:\n  sandbox_grants:\n    read_paths: [/srv/example/repo/.git]\n",
        encoding="utf-8",
    )
    bundle = bundle_files(
        {
            "config.yaml": (
                b"spec_version: 1\nname: sandboxed-agent\n"
                b"executor:\n  config:\n    harness: claude-sdk\n"
                b"os_env:\n  type: caller_process\n"
                b"  sandbox:\n    type: none\n    read_paths: [docs]\n"
            )
        }
    )

    async with httpx.AsyncClient(
        transport=httpx.MockTransport(lambda _: httpx.Response(200, content=bundle)),
        base_url="http://server.test",
    ) as client:
        resolved = await _resolve_agent_spec_from_server(
            client, _AgentSpecCache(tmp_path / "cache"), "ag_sandboxed", session_id="conv_test"
        )

    assert resolved is not None and resolved.spec.os_env is not None
    assert resolved.spec.os_env.sandbox is not None
    assert resolved.spec.os_env.sandbox.read_paths == ["docs", "/srv/example/repo/.git"]


@pytest.mark.parametrize(
    "cached_config",
    [None, b"name: truncated-agent\n", b"spec_version: [\n", b"\xff"],
    ids=["missing", "missing-version", "invalid-yaml", "invalid-encoding"],
)
async def test_resolve_agent_spec_ignores_damaged_prior_extraction(
    tmp_path: Path, cached_config: bytes | None
) -> None:
    cache = _AgentSpecCache(tmp_path)
    bundle = bundle_files(
        {
            "config.yaml": (
                b"spec_version: 1\nname: cached-agent\n"
                b"executor:\n  config:\n    harness: claude-sdk\n"
            )
        }
    )
    async with httpx.AsyncClient(
        transport=httpx.MockTransport(lambda _: httpx.Response(200, content=bundle)),
        base_url="http://server.test",
    ) as client:
        original = await _resolve_agent_spec_from_server(
            client, cache, "ag_cached", session_id="conv_test"
        )
        assert original is not None
        config_path = original.workdir / "config.yaml"
        if cached_config is None:
            config_path.unlink()
        else:
            config_path.write_bytes(cached_config)
        (original.workdir / "partial.txt").write_text("left behind by an interrupted extraction")

        repaired = await _resolve_agent_spec_from_server(
            client, cache, "ag_cached", session_id="conv_test"
        )

    assert repaired is not None
    assert repaired.spec.name == "cached-agent"
    assert repaired.workdir != original.workdir
    assert (repaired.workdir / "config.yaml").is_file()
    assert not (repaired.workdir / "partial.txt").exists()
    assert (original.workdir / "partial.txt").exists()


async def test_resolve_agent_spec_keeps_cache_when_downloaded_bundle_is_invalid(
    tmp_path: Path,
) -> None:
    config = b"name: truncated-agent\n"
    bundle = bundle_files({"config.yaml": config})
    digest = hashlib.sha256(bundle).hexdigest()[:16]
    cached = _agent_cache_dest(tmp_path, "ag_cached", f"0-{digest}")
    cached.mkdir()
    (cached / "config.yaml").write_bytes(config)
    (cached / "in-use.txt").write_text("retain until a replacement validates")

    async with httpx.AsyncClient(
        transport=httpx.MockTransport(lambda _: httpx.Response(200, content=bundle)),
        base_url="http://server.test",
    ) as client:
        with pytest.raises(OmnigentError, match="missing required field: spec_version"):
            await _resolve_agent_spec_from_server(
                client, _AgentSpecCache(tmp_path), "ag_cached", session_id="conv_test"
            )

    assert (cached / "config.yaml").read_bytes() == config
    assert (cached / "in-use.txt").read_text() == "retain until a replacement validates"
    assert list(tmp_path.iterdir()) == [cached]


async def test_resolve_agent_spec_does_not_publish_interrupted_extraction(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    cache = _AgentSpecCache(tmp_path)
    bundle = bundle_files(
        {
            "config.yaml": (
                b"spec_version: 1\nname: cached-agent\n"
                b"executor:\n  config:\n    harness: claude-sdk\n"
            )
        }
    )

    def interrupted_extract(_source: object, dest: Path, **_kwargs: object) -> None:
        (dest / "partial.txt").write_text("incomplete bundle")
        raise OSError("interrupted extraction")

    async with httpx.AsyncClient(
        transport=httpx.MockTransport(lambda _: httpx.Response(200, content=bundle)),
        base_url="http://server.test",
    ) as client:
        with monkeypatch.context() as patch:
            patch.setattr("omnigent.spec.extract_safe", interrupted_extract)
            with pytest.raises(OSError, match="interrupted extraction"):
                await _resolve_agent_spec_from_server(
                    client, cache, "ag_cached", session_id="conv_test"
                )
        assert list(tmp_path.iterdir()) == []

        repaired = await _resolve_agent_spec_from_server(
            client, cache, "ag_cached", session_id="conv_test"
        )

    assert repaired is not None
    assert repaired.spec.name == "cached-agent"
    assert list(tmp_path.iterdir()) == [repaired.workdir]
    assert not (repaired.workdir / "partial.txt").exists()


@pytest.mark.parametrize("repair", [False, True])
@pytest.mark.parametrize("first_outcome", ["completed", "cancelled", "cancelled_error"])
async def test_resolve_agent_spec_serializes_concurrent_cache_publication(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, repair: bool, first_outcome: str
) -> None:
    from omnigent import spec as spec_module

    cache = _AgentSpecCache(tmp_path)
    bundle = _spec_bundle("cached-agent")
    extracting = threading.Event()
    release_extraction = threading.Event()
    contending = threading.Event()
    original_extract = spec_module.extract_safe
    original_admission = cache._admission
    extractions = 0

    class ObservedAdmission:
        async def acquire(self) -> None:
            if original_admission.locked():
                contending.set()
            await original_admission.acquire()

        def release(self) -> None:
            original_admission.release()

    def blocked_extract(source: Any, dest: Path) -> None:
        nonlocal extractions
        extractions += 1
        extracting.set()
        assert release_extraction.wait(5), "test did not release bundle extraction"
        if extractions == 1 and first_outcome == "cancelled_error":
            raise OSError("interrupted extraction")
        original_extract(source, dest)

    async with httpx.AsyncClient(
        transport=httpx.MockTransport(lambda _: httpx.Response(200, content=bundle)),
        base_url="http://server.test",
    ) as client:
        original = None
        if repair:
            original = await _resolve_agent_spec_from_server(client, cache, "ag_cached", "conv")
            assert original is not None
            (original.workdir / "config.yaml").unlink()
        monkeypatch.setattr(spec_module, "extract_safe", blocked_extract)
        monkeypatch.setattr(cache, "_admission", ObservedAdmission())
        first = asyncio.create_task(
            _resolve_agent_spec_from_server(client, cache, "ag_cached", "conv_first")
        )
        second = None
        try:
            assert await asyncio.to_thread(extracting.wait, 5)
            if first_outcome != "completed":
                first.cancel()
                with pytest.raises(asyncio.CancelledError):
                    await first
            second = asyncio.create_task(
                _resolve_agent_spec_from_server(client, cache, "ag_cached", "conv_second")
            )
            assert await asyncio.to_thread(contending.wait, 5)
            assert extractions == 1
        finally:
            release_extraction.set()
            resolved = await asyncio.gather(
                first, *([second] if second is not None else []), return_exceptions=True
            )

    assert len(resolved) == 2
    first_spec, second_spec = resolved
    assert second_spec is not None and not isinstance(second_spec, BaseException)
    assert (second_spec.workdir / "config.yaml").is_file()
    assert second_spec.spec.name == "cached-agent"
    # Each resolution extracts separately; a cancelled or failed extraction leaves nothing.
    if first_outcome == "completed":
        assert first_spec is not None and not isinstance(first_spec, BaseException)
        assert first_spec.workdir != second_spec.workdir
        assert first_spec.workdir.is_dir()
    else:
        assert isinstance(first_spec, asyncio.CancelledError)
    retained = set(tmp_path.iterdir())
    assert second_spec.workdir in retained
    assert retained == (
        {second_spec.workdir}
        | ({first_spec.workdir} if first_outcome == "completed" else set())
        | ({original.workdir} if repair else set())
    )
    assert extractions == 2


async def test_pending_spec_loads_leave_executor_capacity_for_runner_controls(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    from omnigent import spec as spec_module

    loop = asyncio.get_running_loop()
    loop.set_default_executor(ThreadPoolExecutor(max_workers=2))
    cache = _AgentSpecCache(tmp_path)
    bundle = _spec_bundle("cached-agent")
    extracting = asyncio.Event()
    release_extraction = threading.Event()
    all_requested = asyncio.Event()
    original_extract = spec_module.extract_safe
    requests = 0

    def blocked_extract(source: Any, dest: Path) -> None:
        loop.call_soon_threadsafe(extracting.set)
        assert release_extraction.wait(5), "test did not release bundle extraction"
        original_extract(source, dest)

    def serve_bundle(_: httpx.Request) -> httpx.Response:
        nonlocal requests
        requests += 1
        if requests == 4:
            all_requested.set()
        return httpx.Response(200, content=bundle)

    monkeypatch.setattr(spec_module, "extract_safe", blocked_extract)
    async with httpx.AsyncClient(
        transport=httpx.MockTransport(serve_bundle), base_url="http://server.test"
    ) as client:
        pending = [
            asyncio.create_task(
                _resolve_agent_spec_from_server(client, cache, "ag_cached", "conv")
            )
            for _ in range(4)
        ]
        try:
            await asyncio.wait_for(all_requested.wait(), 5)
            await asyncio.wait_for(extracting.wait(), 5)
            assert await asyncio.wait_for(asyncio.to_thread(lambda: True), 2)
            assert not release_extraction.is_set()
        finally:
            release_extraction.set()
            resolved = await asyncio.gather(*pending)

    assert all(spec is not None and spec.spec.name == "cached-agent" for spec in resolved)


@pytest.mark.parametrize("extraction_fails", [False, True])
async def test_cancelled_spec_worker_cannot_recreate_closed_cache(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, extraction_fails: bool
) -> None:
    from omnigent import spec as spec_module

    root = tmp_path / "cache"
    cache = _AgentSpecCache(root)
    bundle = _spec_bundle("cached-agent")
    extracting = threading.Event()
    release_extraction = threading.Event()
    original_extract = spec_module.extract_safe

    def blocked_extract(source: Any, dest: Path) -> None:
        extracting.set()
        assert release_extraction.wait(5), "test did not release bundle extraction"
        if extraction_fails:
            raise OSError("interrupted extraction")
        original_extract(source, dest)

    monkeypatch.setattr(spec_module, "extract_safe", blocked_extract)
    async with httpx.AsyncClient(
        transport=httpx.MockTransport(lambda _: httpx.Response(200, content=bundle)),
        base_url="http://server.test",
    ) as client:
        resolving = asyncio.create_task(
            _resolve_agent_spec_from_server(client, cache, "ag_cached", "conv")
        )
        try:
            assert await asyncio.to_thread(extracting.wait, 5)
            resolving.cancel()
            with pytest.raises(asyncio.CancelledError):
                await resolving
            closing = asyncio.create_task(asyncio.to_thread(cache.close))
        finally:
            release_extraction.set()
            await asyncio.gather(resolving, return_exceptions=True)
        await closing
        assert not root.exists()
        with pytest.raises(RuntimeError, match="cache is closed"):
            await _resolve_agent_spec_from_server(client, cache, "ag_cached", "conv")
        assert not root.exists()

    # Closing is idempotent even if extraction failed after its awaiter was cancelled.
    await asyncio.to_thread(cache.close)


@pytest.mark.asyncio
async def test_resolve_agent_spec_from_server_retries_a_throttled_fetch(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A rate-limited fetch waits the limit out, then loads the spec.

    :param tmp_path: Temporary spec cache root.
    :param monkeypatch: Pytest patch fixture for the retry sleep and its jitter.
    :returns: None.
    """
    responses = [
        httpx.Response(429, headers={"Retry-After": "30"}),
        httpx.Response(429, headers={"Retry-After": "1"}),
        httpx.Response(429, headers={"Retry-After": "1"}),
        httpx.Response(200, content=_spec_bundle("throttled-agent")),
    ]
    sleeps: list[float] = []

    async def _fake_sleep(delay: float) -> None:
        sleeps.append(delay)

    monkeypatch.setattr(http_retry.random, "random", lambda: 0.0)
    monkeypatch.setattr(http_retry, "_sleep", _fake_sleep)
    async with httpx.AsyncClient(
        transport=httpx.MockTransport(lambda _request: responses.pop(0)),
        base_url="http://server.test",
    ) as client:
        spec = await _resolve_agent_spec_from_server(
            client, _AgentSpecCache(tmp_path), "ag_throttled", session_id="conv_test"
        )

    assert spec is not None and spec.name == "throttled-agent"
    # The 30 s hint is waited in full, and a repeated 1 s hint still lets the backoff grow.
    assert sleeps == [30.0, 1.0, 2.0]


@pytest.mark.asyncio
async def test_resolve_agent_spec_from_server_raises_when_throttling_persists(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A fetch still rate limited when its minute of waiting runs out fails, naming the 429.

    :param tmp_path: Temporary spec cache root.
    :param monkeypatch: Pytest patch fixture for the retry clock, sleep and jitter.
    :returns: None.
    """
    attempts = 0
    now = [0.0]
    sleeps: list[float] = []

    def _handler(_request: httpx.Request) -> httpx.Response:
        nonlocal attempts
        attempts += 1
        return httpx.Response(429, headers={"Retry-After": "1"})

    async def _fake_sleep(delay: float) -> None:
        sleeps.append(delay)
        now[0] += delay

    monkeypatch.setattr(http_retry.random, "random", lambda: 0.0)
    monkeypatch.setattr(http_retry, "_clock", lambda: now[0])
    monkeypatch.setattr(http_retry, "_sleep", _fake_sleep)
    async with httpx.AsyncClient(
        transport=httpx.MockTransport(_handler),
        base_url="http://server.test",
    ) as client:
        with pytest.raises(AgentSpecFetchError, match="HTTP 429"):
            await _resolve_agent_spec_from_server(
                client, _AgentSpecCache(tmp_path), "ag_throttled", session_id="conv_test"
            )

    # The backoff grows past the 1 s hint. The next 30 s step, from 32 s in, would end
    # past the minute, so it is cut to 28 s for a last fetch as the minute ends.
    assert sleeps == [1.0, 1.0, 2.0, 4.0, 8.0, 16.0, 28.0]
    assert attempts == 8


@pytest.mark.asyncio
@pytest.mark.parametrize("status_code", [401, 403, 500, 502, None])
async def test_resolve_agent_spec_from_server_raises_for_non_404_errors(
    tmp_path: Path,
    status_code: int | None,
) -> None:
    """Auth and server failures are not reported as missing agents.

    :param tmp_path: Temporary spec cache root.
    :param status_code: Non-404 HTTP status returned by the AP
        server.
    :returns: None.
    """

    def _handler(request: httpx.Request) -> httpx.Response:
        """
        Return the parametrized server failure.

        :param request: Incoming mocked HTTP request.
        :returns: A response with ``status_code``.
        """
        assert request.url.path == "/v1/sessions/conv_test/agent/contents"
        if status_code is None:
            raise httpx.ConnectError("connection unavailable", request=request)
        return httpx.Response(status_code)

    async with httpx.AsyncClient(
        transport=httpx.MockTransport(_handler),
        base_url="http://server.test",
    ) as client:
        with pytest.raises(RuntimeError) as exc_info:
            await _resolve_agent_spec_from_server(
                client, _AgentSpecCache(tmp_path), "ag_test", session_id="conv_test"
            )

    message = str(exc_info.value)
    assert isinstance(exc_info.value, AgentSpecFetchError) is (
        status_code is None or status_code >= 500
    )
    if status_code is None:
        assert isinstance(exc_info.value.__cause__, httpx.ConnectError)
    else:
        assert f"HTTP {status_code}" in message
    assert "/v1/sessions/conv_test/agent/contents" in message


@pytest.mark.parametrize(
    "prefix",
    [RUNNER_TUNNEL_REJECTION_PREFIX, RUNNER_TUNNEL_NO_CREDENTIAL_PREFIX],
    ids=["rejected-by-server", "no-credential"],
)
@pytest.mark.parametrize(
    ("error_type", "exit_code"),
    [(RuntimeError, 1), (RunnerTunnelAuthRejectedError, RUNNER_AUTH_REJECTED_EXIT_CODE)],
)
def test_main_reports_tunnel_rejection_without_traceback(
    prefix: str,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
    error_type: type[RuntimeError],
    exit_code: int,
) -> None:
    """Fatal tunnel auth failures are rendered as concise CLI errors.

    A refused credential exits with its own code so the host can report it.

    :param prefix: Fatal-class message prefix emitted by ``serve_tunnel``.
    :param monkeypatch: Pytest monkeypatch fixture.
    :param capsys: Pytest stdout/stderr capture fixture.
    :param error_type: Fatal rejection type ``serve_tunnel`` raises.
    :param exit_code: Expected process exit code.
    :returns: None.
    """

    async def _raise_tunnel_failure() -> None:
        """Raise the RuntimeError shape emitted by ``serve_tunnel``.

        :returns: None.
        :raises RuntimeError: Always, matching a fatal tunnel auth failure.
        """
        raise error_type(f"{prefix}(HTTP 401); check remote server authentication")

    monkeypatch.setattr(
        "omnigent.runner._entry._run_tunnel_from_env",
        _raise_tunnel_failure,
    )

    with pytest.raises(SystemExit) as exc_info:
        main()

    assert exc_info.value.code == exit_code
    stderr = capsys.readouterr().err
    # The CLI should expose the actionable message without dumping the
    # asyncio/serve_tunnel traceback onto stderr.
    assert stderr == f"error: {prefix}(HTTP 401); check remote server authentication\n"
    assert "Traceback" not in stderr


@pytest.mark.skipif(sys.platform == "win32", reason="runner lifetime evidence uses flock")
@pytest.mark.parametrize(
    "state",
    [
        "retained",
        "creation_failures",
        "factory_off",
        "preexisting",
        "replaced",
        "fifo",
        "symlink",
        "released_live_identity",
        "copied_live_identity",
        "unreadable_live_identity",
    ],
)
def test_main_retains_lifetime_lock_until_process_exit(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, state: str
) -> None:
    import subprocess
    from textwrap import indent

    import psutil

    from omnigent.host.connect import _build_runner_env
    from omnigent.runner.identity import RUNNER_STOP_EVIDENCE_ENV_VAR
    from omnigent.runner.lifetime_lock import (
        runner_lifetime_lock_path,
        runner_lifetime_lock_proves_exit,
    )
    from tests._helpers.runner_lifetime import runner_lifetime_process

    monkeypatch.setenv("RUNNER_SERVER_URL", "")
    monkeypatch.setenv("OMNIGENT_RUNNER_LAUNCH_HARNESS", "")
    monkeypatch.setenv("OMNIGENT_CONFIG_HOME", str(tmp_path / "config"))
    monkeypatch.setenv("OMNIGENT_DATA_DIR", str(tmp_path / "data"))
    log_directory = tmp_path / "logs"
    log_directory.mkdir()
    runner_id = "a" * 32
    lock_path = runner_lifetime_lock_path(log_directory, runner_id)
    (log_directory / f"runner-{runner_id}.locking").touch()
    assert not runner_lifetime_lock_proves_exit(log_directory, runner_id)
    with pytest.raises(ValueError, match="invalid runner id"):
        runner_lifetime_lock_path(log_directory, "../outside")
    bootstrap = (
        "from omnigent.runner._entry import main\n"
        "try:\n"
        "    main()\n"
        "except RuntimeError as error:\n"
        "    if str(error) != "
        "'RUNNER_SERVER_URL is required for the runner WebSocket tunnel':\n"
        "        raise\n"
        "else:\n"
        "    raise AssertionError('missing server URL must stop startup')\n"
    )
    lock_failure = state == "creation_failures"
    if state == "preexisting":
        lock_path.touch()
    if state in {"released_live_identity", "unreadable_live_identity"}:
        bootstrap = (
            "import os\n"
            "from omnigent.runner.lifetime_lock import acquire_runner_lifetime_lock\n"
            "descriptor = acquire_runner_lifetime_lock()\n"
            "assert descriptor is not None\n"
            "os.close(descriptor)\n"
        )
    environment = _build_runner_env(
        {RUNNER_STOP_EVIDENCE_ENV_VAR: "1"},
        server_url="",
        runner_id=runner_id,
        binding_token="token",
        workspace=str(tmp_path),
        parent_pid=os.getpid(),
        session_env={RUNNER_STOP_EVIDENCE_ENV_VAR: "1"},
        stop_evidence=state != "factory_off",
    )
    assert (RUNNER_STOP_EVIDENCE_ENV_VAR in environment) is (state != "factory_off")
    if lock_failure:
        if os.geteuid() == 0:
            pytest.skip("root can write to directories without write permission")
        bootstrap = (
            "import io, logging, os\n"
            "from pathlib import Path\n"
            "from omnigent.runner.lifetime_lock import acquire_runner_lifetime_lock\n"
            "marker = Path(os.environ['OMNIGENT_RUNNER_CONNECT_MARKER'])\n"
            "temporary = marker.with_suffix(f'.{os.getpid()}.locking')\n"
            "warnings = io.StringIO()\n"
            "handler = logging.StreamHandler(warnings)\n"
            "logging.getLogger('omnigent.runner.lifetime_lock').addHandler(handler)\n"
            "for failure in ('temporary_exists', 'unwritable_directory'):\n"
            "    try:\n"
            "        if failure == 'temporary_exists':\n"
            "            temporary.touch()\n"
            "        else:\n"
            "            marker.parent.chmod(0o500)\n"
            "        warnings.seek(0)\n"
            "        warnings.truncate()\n"
            "        assert acquire_runner_lifetime_lock() is None\n"
            "        assert warnings.getvalue().count('Runner lifetime lock unavailable') == 1\n"
            + indent(bootstrap, "        ")
            + "        assert warnings.getvalue().count('Runner lifetime lock unavailable') == 2\n"
            "    finally:\n"
            "        marker.parent.chmod(0o700)\n"
            "        temporary.unlink(missing_ok=True)\n"
        )
    with runner_lifetime_process(
        log_directory,
        runner_id,
        bootstrap=bootstrap,
        env={RUNNER_STOP_EVIDENCE_ENV_VAR: environment.get(RUNNER_STOP_EVIDENCE_ENV_VAR)},
    ) as process:
        assert lock_path.exists() is (not lock_failure and state != "factory_off")
        if state in {"replaced", "fifo", "symlink"}:
            lock_path.unlink()
            if state == "replaced":
                lock_path.touch()
            elif state == "fifo":
                os.mkfifo(lock_path)
                subprocess.run(
                    [
                        sys.executable,
                        "-c",
                        "from pathlib import Path; "
                        "from omnigent.runner.lifetime_lock import "
                        "runner_lifetime_lock_proves_exit; "
                        f"assert not runner_lifetime_lock_proves_exit("
                        f"Path({str(log_directory)!r}), {runner_id!r})",
                    ],
                    check=True,
                    timeout=2,
                )
            else:
                target = log_directory / "other.lock"
                target.write_text("1 0\n")
                lock_path.symlink_to(target)
        if state in {
            "preexisting",
            "released_live_identity",
            "copied_live_identity",
            "unreadable_live_identity",
        }:
            from omnigent.inner._proc import process_create_time

            pid, create_time = lock_path.read_text().split()
            assert int(pid) == process.pid
            assert float(create_time) == process_create_time(process.pid)
        if state == "copied_live_identity":
            identity = lock_path.read_bytes()
            original_inode = lock_path.stat().st_ino
            lock_path.unlink()
            lock_path.write_bytes(identity)
            assert lock_path.stat().st_ino != original_inode
        with monkeypatch.context() as process_probe:
            if state == "unreadable_live_identity":

                def unreadable_process(pid: int) -> psutil.Process:
                    assert pid == process.pid
                    raise psutil.AccessDenied(pid)

                process_probe.setattr(psutil, "Process", unreadable_process)
            assert not runner_lifetime_lock_proves_exit(log_directory, runner_id)
        process.kill()
        process.wait(timeout=5)
    if lock_failure or state == "factory_off":
        assert not runner_lifetime_lock_proves_exit(log_directory, runner_id)
        assert not lock_path.exists()
        return
    if state in {"replaced", "fifo", "symlink"}:
        assert not runner_lifetime_lock_proves_exit(log_directory, runner_id)
        return
    assert runner_lifetime_lock_proves_exit(log_directory, runner_id)
    assert runner_lifetime_lock_proves_exit(log_directory, runner_id)
    assert lock_path.exists()
    if state == "released_live_identity":
        identity = lock_path.read_bytes()
        for invalid in (
            b"",
            b"invalid",
            b"1 nan",
            b"1 inf",
            b"-1 0",
            b"1 -1",
            b"1 0 " + b" " * 256,
            b"\xff",
        ):
            lock_path.write_bytes(invalid)
            assert not runner_lifetime_lock_proves_exit(log_directory, runner_id)
        lock_path.write_bytes(identity)
        alias_path = log_directory / "alias.lock"
        os.link(lock_path, alias_path)
        assert not runner_lifetime_lock_proves_exit(log_directory, runner_id)
        alias_path.unlink()
        assert runner_lifetime_lock_proves_exit(log_directory, runner_id)
    lock_path.unlink()
    assert not runner_lifetime_lock_proves_exit(log_directory, runner_id)
    assert not lock_path.exists()


def test_main_configures_runner_process_logging(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """
    Runner process logs are configured through the shared process logger.

    :param monkeypatch: Pytest monkeypatch fixture.
    :returns: None.
    """
    captured: dict[str, Any] = {}

    def _capture_process_logging(destination: str, **kwargs: Any) -> None:
        """
        Record the process logging configuration requested by ``main``.

        :param destination: Process-log destination.
        :param kwargs: Keyword arguments passed to ``configure_process_logging``.
        :returns: None.
        """
        captured["destination"] = destination
        captured.update(kwargs)
        return

    async def _stop_immediately() -> None:
        """
        Let ``main`` return after installing logging.

        :returns: None.
        """

    monkeypatch.setattr(
        "omnigent.process_logging.configure_process_logging",
        _capture_process_logging,
    )
    monkeypatch.setattr(
        "omnigent.runner._entry._run_tunnel_from_env",
        _stop_immediately,
    )

    main()

    assert captured == {"destination": "runner", "force": True}


def test_main_preserves_runtime_import_path(
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
) -> None:
    """Local callable packages must be installed outside the session workspace."""

    async def _stop_immediately() -> None:
        """Let ``main`` return without starting a tunnel.

        :returns: None.
        """

    monkeypatch.setattr(
        "omnigent.runner._entry._run_tunnel_from_env",
        _stop_immediately,
    )
    monkeypatch.chdir(tmp_path)
    monkeypatch.setattr(sys, "path", [p for p in sys.path if p != str(tmp_path)])

    runtime_path = list(sys.path)

    main()

    assert sys.path == runtime_path
    assert str(tmp_path) not in sys.path


def test_main_preserves_unexpected_runtime_errors(
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    """Unexpected runtime failures still propagate for traceback visibility.

    :param monkeypatch: Pytest monkeypatch fixture.
    :param capsys: Pytest stdout/stderr capture fixture.
    :returns: None.
    """

    async def _raise_unexpected_runtime_error() -> None:
        """Raise a runtime error unrelated to tunnel rejection.

        :returns: None.
        :raises RuntimeError: Always, with an unexpected message.
        """
        raise RuntimeError("programming bug")

    monkeypatch.setattr(
        "omnigent.runner._entry._run_tunnel_from_env",
        _raise_unexpected_runtime_error,
    )

    with pytest.raises(RuntimeError, match="programming bug"):
        main()

    assert capsys.readouterr().err == ""


def test_make_auth_token_factory_resolves_sdk_auth_once(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """
    The token factory resolves Databricks SDK auth ONCE and reuses it across
    every token fetch, instead of rebuilding ``Config`` per call.

    This is the regression guard for the per-request Databricks CLI auth tax
    (~0.5s/call) that dominated runner establish and per-turn latency on App
    backends: each token fetch used to build a fresh ``Config`` and shell out
    to ``databricks auth token``. If the factory regresses to per-call
    resolution, ``resolve_calls`` jumps from 1 to the number of invocations
    and this test fails.

    :param monkeypatch: Pytest monkeypatch fixture.
    :returns: None.
    """
    import omnigent.inner.databricks_executor as dbx

    class _CountingConfig:
        """Config double whose authenticate() counts calls."""

        def __init__(self) -> None:
            self.authenticate_calls = 0

        def authenticate(self) -> dict[str, str]:
            self.authenticate_calls += 1
            return {"Authorization": "Bearer tok-abc"}

    cfg = _CountingConfig()
    resolve_calls = {"n": 0}

    def _fake_resolve(profile: str | None = None) -> tuple[Any, str]:
        """Stand in for _resolve_databricks_auth; counts resolutions."""
        resolve_calls["n"] += 1
        return (
            dbx._DatabricksBearerAuth(cfg, profile_name="oss"),
            "https://ex.databricks.com",
        )

    monkeypatch.setattr(dbx, "_resolve_databricks_auth", _fake_resolve)
    # No stored OIDC token → the factory falls through to the SDK path.
    monkeypatch.setattr("omnigent.cli_auth.load_token", lambda _url, **_kw: None)

    factory = _make_auth_token_factory(server_url="https://ex.databricks.com")
    assert factory is not None

    tokens = [factory() for _ in range(5)]

    # Bare bearer returned on every call (current_token strips the prefix).
    # A failure means the SDK path didn't supply the token through reuse.
    assert tokens == ["tok-abc"] * 5
    # THE FIX: SDK auth resolved exactly once for the probe + 5 calls. A
    # value > 1 means per-call resolution (the old _read_databrickscfg
    # behavior, i.e. the per-request CLI auth tax) has regressed.
    assert resolve_calls["n"] == 1, (
        f"_resolve_databricks_auth called {resolve_calls['n']}x; expected 1 "
        f"(resolve-once-and-cache). >1 means the per-request auth tax "
        f"regressed."
    )
    # authenticate() runs once per token fetch: the factory's own probe (1)
    # plus the 5 explicit calls = 6. These are cheap in-memory SDK cache
    # hits, NOT CLI shell-outs — that's the behavior the fix preserves.
    assert cfg.authenticate_calls == 6, (
        f"Expected 6 authenticate() calls (probe + 5), got {cfg.authenticate_calls}."
    )


@pytest.mark.parametrize(
    "agent_id,version",
    [
        ("../../etc/cron.d/evil", "0"),  # parent traversal via separators
        ("/etc/passwd", "0"),  # absolute-looking id
        ("..", "0"),  # bare dot-dot
        ("a/../../b", "0"),  # mixed traversal
        ("back\\..\\..\\slash", "0"),  # backslash separators
        ("normal_id", "../../etc"),  # traversal via the X-Agent-Version header
        ("normal_id", "../sibling"),  # version escapes one level up
    ],
)
def test_agent_cache_dest_contains_traversal(tmp_path: Path, agent_id: str, version: str) -> None:
    """A crafted agent_id or version cannot place the cache dir outside the root.

    The runner builds the per-agent cache directory from the (server-provided
    but untrusted) agent_id and ``X-Agent-Version`` header. If separators/`..`
    in *either* field are not neutralized,
    ``spec_cache_root / f"{agent_id}-v{version}"`` could escape the cache root
    and let a bundle write be redirected onto an arbitrary filesystem location.
    _agent_cache_dest must keep the result inside spec_cache_root regardless of
    which field carries the traversal.

    :param tmp_path: Cache root fixture.
    :param agent_id: An agent id under test (traversal-laden or normal).
    :param version: A version string under test (traversal-laden or normal).
    """
    cache_root = (tmp_path / "specs").resolve()
    cache_root.mkdir()

    dest = _agent_cache_dest(cache_root, agent_id, version)

    # Containment is the whole point: a failure here means the separator
    # stripping + is_relative_to guard regressed and a crafted id escaped
    # the cache root (the path-injection the fix closes).
    assert dest.is_relative_to(cache_root), f"{dest} escaped {cache_root}"
    # Separators are neutralized, so the cache dir is a single child of the
    # root (no nested/parent components survive).
    assert dest.parent == cache_root


def test_agent_cache_dest_normal_id_round_trips(tmp_path: Path) -> None:
    """A normal agent id/version maps to the expected child directory.

    Proves the sanitization doesn't mangle well-formed ids — only the
    f-string shape changes for traversal inputs.

    :param tmp_path: Cache root fixture.
    """
    cache_root = (tmp_path / "specs").resolve()
    cache_root.mkdir()

    dest = _agent_cache_dest(cache_root, "ag_abc123", "3")

    assert dest == cache_root / "ag_abc123-v3"


@pytest.mark.asyncio
async def test_install_signal_handlers_degrades_when_wakeup_fd_unusable(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A broken signal wakeup fd must degrade, not crash the runner.

    Zygote-forked runners crash-looped when the loop's wakeup fd came up
    in blocking mode ("the fd 6 must be in non-blocking mode"): the
    RuntimeError from ``add_signal_handler`` escaped ``main``. Handler
    registration must warn and stop after the first failure instead.
    """
    loop = asyncio.get_running_loop()
    attempts: list[int] = []

    def _broken_add_signal_handler(sig: int, *args: Any) -> None:
        attempts.append(sig)
        raise RuntimeError("the fd 6 must be in non-blocking mode")

    monkeypatch.setattr(loop, "add_signal_handler", _broken_add_signal_handler)

    _install_signal_handlers(asyncio.Event())

    # First failure marks the loop degraded; SIGTERM is skipped, not retried.
    assert attempts == [signal.SIGINT]


def test_maybe_prewarm_ambient_detection_gates_on_launch_harness(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Only claude-native launches prewarm ambient detection at boot.

    Terminal auto-create resolves provider config with an ambient sweep (a
    ~0.6-0.9s ``claude auth status`` subprocess on macOS); the boot prewarm
    overlaps that with runner boot. Other harnesses never resolve it, so
    they must not pay a speculative subprocess on every launch.
    """
    from omnigent.onboarding import ambient
    from omnigent.runner._entry import _maybe_prewarm_ambient_detection
    from omnigent.runner.identity import RUNNER_LAUNCH_HARNESS_ENV_VAR

    prewarms: list[str] = []
    monkeypatch.setattr(ambient, "prewarm_detect_providers", lambda: prewarms.append("prewarm"))

    monkeypatch.delenv(RUNNER_LAUNCH_HARNESS_ENV_VAR, raising=False)
    _maybe_prewarm_ambient_detection()
    monkeypatch.setenv(RUNNER_LAUNCH_HARNESS_ENV_VAR, "codex-native")
    _maybe_prewarm_ambient_detection()
    assert prewarms == []

    monkeypatch.setenv(RUNNER_LAUNCH_HARNESS_ENV_VAR, "claude-native")
    _maybe_prewarm_ambient_detection()
    assert prewarms == ["prewarm"]


def test_auth_token_factory_refreshes_expired_oidc_token(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """The wiring that actually keeps an unattended host alive: when the stored
    OIDC token has lapsed but a login-issued refresh grant is present, the
    auth-token factory returns the REFRESHED token — so the next reconnect
    authenticates instead of crash-looping. Guards the load->refresh->fallback
    integration in ``_factory`` (only the unit-level refresh was covered before).
    """
    monkeypatch.setenv("RUNNER_SERVER_URL", "https://omnigent.example.com")
    # A plain `omnigent login` host on the stored-OIDC-token path: no host
    # bootstrap bearer and no managed-sandbox delegation.
    monkeypatch.delenv(RUNNER_INITIAL_AUTH_TOKEN_ENV_VAR, raising=False)
    monkeypatch.delenv("OMNIGENT_RUNNER_DELEGATED_AUTH", raising=False)
    # Stored token reads as unusable (expired / inside the renewal window)...
    monkeypatch.setattr("omnigent.cli_auth.load_token", lambda _url, **_kw: None)
    # ...but the refresh grant mints a fresh session JWT.
    refresh_calls: list[str] = []

    def _refresh(url: str) -> str:
        refresh_calls.append(url)
        return "refreshed-jwt"

    monkeypatch.setattr("omnigent.cli_auth.refresh_stored_token", _refresh)

    factory = _make_auth_token_factory()

    assert factory is not None
    assert factory() == "refreshed-jwt"
    assert refresh_calls, "the refresh path must have run"


@pytest.mark.parametrize(
    ("raw_value", "expected"),
    [(None, False), ("0", False), ("1", True)],
)
def test_runner_global_cleanup_ownership_is_explicit(
    monkeypatch: pytest.MonkeyPatch,
    raw_value: str | None,
    expected: bool,
) -> None:
    """Only host-launched runners delegate machine-global cleanup."""
    from omnigent.runner._entry import _runner_host_owns_global_cleanup_from_env
    from omnigent.runner.identity import RUNNER_HOST_OWNS_GLOBAL_CLEANUP_ENV_VAR

    if raw_value is None:
        monkeypatch.delenv(RUNNER_HOST_OWNS_GLOBAL_CLEANUP_ENV_VAR, raising=False)
    else:
        monkeypatch.setenv(RUNNER_HOST_OWNS_GLOBAL_CLEANUP_ENV_VAR, raw_value)

    assert _runner_host_owns_global_cleanup_from_env() is expected


@pytest.mark.asyncio
async def test_runner_hides_scheduled_task_tools_only_when_server_turns_automations_off(tmp_path):
    from omnigent.automations_availability import AUTOMATIONS_HEADER
    from omnigent.tools.manager import ToolManager
    from tests.server.helpers import build_agent_bundle

    bundle = build_agent_bundle("automations-agent")
    # "1" is on; no header is an older server, which keeps the tools.
    gate_headers = [{AUTOMATIONS_HEADER: "0"}, {AUTOMATIONS_HEADER: "1"}, {}]

    def handler(request):
        return httpx.Response(
            200,
            content=bundle,
            headers={
                "X-Agent-Version": "1",
                "X-Agent-Session-Scoped": "true",
                **gate_headers.pop(0),
            },
        )

    async with httpx.AsyncClient(
        transport=httpx.MockTransport(handler), base_url="http://server.test"
    ) as client:
        results = [
            await _resolve_agent_spec_from_server(
                client, _AgentSpecCache(tmp_path), "ag_automations", session_id="session"
            )
            for _ in range(3)
        ]

    def advertised(spec):
        names = {schema["function"]["name"] for schema in ToolManager(spec).get_tool_schemas()}
        return "sys_scheduled_task_create" in names and "sys_scheduled_task_list" in names

    assert [advertised(result.spec) for result in results] == [False, True, True]


@pytest.mark.asyncio
async def test_runner_keeps_user_inbox_tools_only_when_the_server_turns_them_on(tmp_path):
    from omnigent.automations_availability import USER_INBOX_HEADER
    from omnigent.tools.manager import ToolManager
    from tests.server.helpers import build_agent_bundle

    # The group is on by default, so a plain agent gets the tools where offered.
    bundle = build_agent_bundle("inbox-agent")
    # No header is a server without the Inbox routes, so the tools would only fail.
    gate_headers = [{USER_INBOX_HEADER: "0"}, {USER_INBOX_HEADER: "1"}, {}]

    def handler(request):
        return httpx.Response(
            200,
            content=bundle,
            headers={
                "X-Agent-Version": "1",
                "X-Agent-Session-Scoped": "true",
                **gate_headers.pop(0),
            },
        )

    async with httpx.AsyncClient(
        transport=httpx.MockTransport(handler), base_url="http://server.test"
    ) as client:
        results = [
            await _resolve_agent_spec_from_server(
                client, _AgentSpecCache(tmp_path), "ag_inbox", session_id="session"
            )
            for _ in range(3)
        ]

    def advertised(spec):
        names = {schema["function"]["name"] for schema in ToolManager(spec).get_tool_schemas()}
        return {"sys_user_inbox_post", "sys_user_inbox_list"} <= names

    assert [advertised(result.spec) for result in results] == [False, True, False]


@pytest.mark.asyncio
async def test_runner_offers_memory_tools_only_when_the_server_says_memory_is_available(tmp_path):
    from omnigent.memory_availability import MEMORY_HEADER, MEMORY_SEARCH_HEADER
    from omnigent.tools.manager import ToolManager
    from tests.server.helpers import build_agent_bundle

    bundle = build_agent_bundle("memory-agent")
    # "1" is on; "0" and no header (an older server, with no /v1/memory) are off.
    # The search header adds memory_search on top of the other four.
    gate_headers = [
        {MEMORY_HEADER: "1", MEMORY_SEARCH_HEADER: "1"},
        {MEMORY_HEADER: "1", MEMORY_SEARCH_HEADER: "0"},
        {MEMORY_HEADER: "1"},
        {MEMORY_HEADER: "0", MEMORY_SEARCH_HEADER: "1"},
        {},
    ]

    def handler(request):
        return httpx.Response(
            200,
            content=bundle,
            headers={
                "X-Agent-Version": "1",
                "X-Agent-Session-Scoped": "true",
                **gate_headers.pop(0),
            },
        )

    async with httpx.AsyncClient(
        transport=httpx.MockTransport(handler), base_url="http://server.test"
    ) as client:
        results = [
            await _resolve_agent_spec_from_server(
                client, _AgentSpecCache(tmp_path), "ag_memory", session_id="session"
            )
            for _ in range(5)
        ]

    def advertised(spec):
        names = {schema["function"]["name"] for schema in ToolManager(spec).get_tool_schemas()}
        return ("memory_write" in names, "memory_search" in names)

    assert [advertised(result.spec) for result in results] == [
        (True, True),
        (True, False),
        (True, False),
        (False, False),
        (False, False),
    ]


@pytest.mark.parametrize(("authored", "search"), [(True, True), (True, False), (False, True)])
async def test_cached_opted_out_bundle_restores_only_authored_memory(tmp_path, authored, search):
    from omnigent.memory_availability import (
        MEMORY_HEADER,
        MEMORY_OPT_OUT_HEADER,
        MEMORY_PREFERENCE_HEADER,
        MEMORY_SEARCH_HEADER,
    )
    from omnigent.runner._entry import _load_agent_spec_bundle
    from omnigent.runner.native.orchestration import (
        _codex_own_memory_launch,
        _ensure_orchestrator_skills_in_bundle,
        _memory_skill_spec,
        _native_startup_instructions,
        _session_memory_opted_out,
    )
    from omnigent.tools.manager import ToolManager
    from tests.server.helpers import build_agent_bundle

    response = httpx.Response(
        200,
        content=build_agent_bundle("memory-agent", tool_groups={"memory": authored}),
        headers={
            MEMORY_HEADER: "0",
            MEMORY_OPT_OUT_HEADER: "1",
            MEMORY_PREFERENCE_HEADER: "1",
            MEMORY_SEARCH_HEADER: "1" if search else "0",
        },
    )
    resolved = _load_agent_spec_bundle(tmp_path / "cache", response, "agent")
    assert resolved.spec.tool_groups.memory is False

    def handler(request):
        if request.url.path == "/v1/settings/managed-memory":
            return httpx.Response(200, json={"enabled": True})
        if request.url.path == "/v1/info":
            return httpx.Response(200, json={"memory": True})
        return httpx.Response(200, json={"entries": []})

    async with httpx.AsyncClient(
        transport=httpx.MockTransport(handler), base_url="http://server.test"
    ) as client:
        choice = await _session_memory_opted_out(resolved, client, "session")
        assert choice is False
        effective = _memory_skill_spec(resolved, choice)
        assert effective.tool_groups.memory is authored
        names = {
            schema["function"]["name"] for schema in ToolManager(effective).get_tool_schemas()
        }
        assert ("memory_write" in names) is authored
        assert ("memory_search" in names) is (authored and search)
        _ensure_orchestrator_skills_in_bundle(resolved.workdir, effective)
        assert (resolved.workdir / "skills" / "import-memory").is_symlink() is authored
        guidance = await _native_startup_instructions(
            resolved, client, "session", memory_suppressed=False
        )
        assert ("Long-term memory" in guidance) is authored
        assert ("memory_search" in guidance) is (authored and search)
        overrides, _ = await _codex_own_memory_launch(
            resolved, client, session_id="session", offer=False, preference=choice
        )
        assert (overrides == ["features.memories=false"]) is authored
        assert _memory_skill_spec(resolved, None).tool_groups.memory is False
        assert resolved.spec.tool_groups.memory is False


async def test_runner_selection_changes_without_rewriting_cached_bundle(tmp_path):
    import json

    from omnigent.mcp_selection import (
        FACTORY_MCP_SELECTION,
        FACTORY_MCP_SERVICE,
        MCP_SELECTION_HEADER,
        MCP_SELECTION_PREFIX,
    )
    from tests.server.helpers import build_agent_bundle

    bundle = build_agent_bundle("selected-agent")
    labels = [
        {MCP_SELECTION_PREFIX + "tracker": "1"},
        {MCP_SELECTION_PREFIX + "tracker": "0"},
        {},
        # The server's Factory service loads like any registry selection.
        {FACTORY_MCP_SELECTION: "1"},
    ]

    def handler(request):
        assert request.headers[MCP_SELECTION_HEADER] == "1"
        return httpx.Response(
            200,
            content=bundle,
            headers={
                "X-Agent-Version": "1",
                "X-Agent-Session-Scoped": "true",
                MCP_SELECTION_HEADER: json.dumps(labels.pop(0)),
            },
        )

    async with httpx.AsyncClient(
        transport=httpx.MockTransport(handler), base_url="http://server.test"
    ) as client:
        results = [
            await _resolve_agent_spec_from_server(
                client, _AgentSpecCache(tmp_path), "ag_selected", session_id="session"
            )
            for _ in range(4)
        ]
    assert [[s.name for s in result.spec.mcp_servers] for result in results] == [
        ["tracker"],
        [],
        [],
        [FACTORY_MCP_SERVICE],
    ]
    assert len({result.workdir for result in results}) == 4
    assert "registry" not in (results[0].workdir / "config.yaml").read_text()


_UNREGISTERED_HANDLER_CONFIG = (
    "spec_version: 1\nname: handler-agent\nexecutor:\n  config:\n    harness: claude-sdk\n"
    "guardrails:\n  policies:\n    custom_gate:\n      type: function\n      on: [tool_call]\n"
    "      function:\n        path: example_org.policies.custom_gate\n        arguments: {}\n"
)


async def test_resolve_agent_spec_rejects_unregistered_handler_in_tenant_bundle(
    tmp_path: Path,
) -> None:
    """A session-scoped (tenant) bundle may not name an unregistered policy handler."""
    bundle = bundle_files({"config.yaml": _UNREGISTERED_HANDLER_CONFIG.encode()})

    async with httpx.AsyncClient(
        transport=httpx.MockTransport(lambda _: httpx.Response(200, content=bundle)),
        base_url="http://server.test",
    ) as client:
        with pytest.raises(OmnigentError, match="not a registered policy handler"):
            await _resolve_agent_spec_from_server(
                client, _AgentSpecCache(tmp_path), "ag_tenant", session_id="conv_test"
            )


async def test_resolve_agent_spec_loads_operator_bundle_handler_without_module_list(
    tmp_path: Path,
) -> None:
    """Operator-authored bundles keep custom handlers even when no module list is sent."""
    bundle = bundle_files({"config.yaml": _UNREGISTERED_HANDLER_CONFIG.encode()})

    async with httpx.AsyncClient(
        transport=httpx.MockTransport(
            lambda _: httpx.Response(
                200, content=bundle, headers={"X-Agent-Session-Scoped": "false"}
            )
        ),
        base_url="http://server.test",
    ) as client:
        resolved = await _resolve_agent_spec_from_server(
            client, _AgentSpecCache(tmp_path), "ag_operator", session_id="conv_test"
        )

    assert resolved is not None
    assert resolved.spec.name == "handler-agent"


async def test_resolve_agent_spec_loads_operator_callable_tools(tmp_path: Path) -> None:
    """Operator bundles may declare server-side callable tools, as the shipped examples do."""
    example = Path("tests/resources/examples/agent_with_tools.yaml").read_bytes()
    bundle = bundle_files({"agent.yaml": example})

    async with httpx.AsyncClient(
        transport=httpx.MockTransport(
            lambda _: httpx.Response(
                200, content=bundle, headers={"X-Agent-Session-Scoped": "false"}
            )
        ),
        base_url="http://server.test",
    ) as client:
        resolved = await _resolve_agent_spec_from_server(
            client, _AgentSpecCache(tmp_path), "ag_tools", session_id="conv_test"
        )

    assert resolved is not None
    assert resolved.spec.name == "assistant_with_tools"


async def test_resolve_agent_spec_ignores_mutated_named_cache(tmp_path: Path) -> None:
    """A workload-writable cache directory under the bundle's name is never parsed."""
    bundle = _spec_bundle("original")
    digest = hashlib.sha256(bundle).hexdigest()[:16]
    previous = _agent_cache_dest(tmp_path, "ag_mutated", f"1-{digest}")
    previous.mkdir()
    (previous / "config.yaml").write_text("name: [unparseable", encoding="utf-8")

    async with httpx.AsyncClient(
        transport=httpx.MockTransport(
            lambda _: httpx.Response(200, content=bundle, headers={"X-Agent-Version": "1"})
        ),
        base_url="http://server.test",
    ) as client:
        resolved = await _resolve_agent_spec_from_server(
            client, _AgentSpecCache(tmp_path), "ag_mutated", session_id="conv_test"
        )

    assert resolved is not None
    assert resolved.spec.name == "original"
    assert resolved.workdir != previous
    assert (previous / "config.yaml").read_text(encoding="utf-8") == "name: [unparseable"


async def test_session_spec_workdirs_release_only_their_session(tmp_path: Path) -> None:
    """Releasing one session removes its extractions and leaves other sessions' alone."""
    workdirs = _SessionSpecWorkdirs()
    first = tmp_path / "first"
    second = tmp_path / "second"
    first.mkdir()
    second.mkdir()
    assert await workdirs.retain("first", workdirs.lease("first"), first)
    assert await workdirs.retain("second", workdirs.lease("second"), second)

    await workdirs.release("first")

    assert not first.exists()
    assert second.exists()
    await workdirs.release("second")
    assert not second.exists()


async def test_stale_lease_cannot_join_a_reused_session(tmp_path: Path) -> None:
    """A resolution finishing after its session was released discards its extraction."""
    workdirs = _SessionSpecWorkdirs()
    stale_lease = workdirs.lease("session")
    await workdirs.release("session")
    current_lease = workdirs.lease("session")
    stale = tmp_path / "stale"
    current = tmp_path / "current"
    stale.mkdir()
    current.mkdir()

    assert not await workdirs.retain("session", stale_lease, stale)
    assert await workdirs.retain("session", current_lease, current)
    await workdirs.release("session")

    assert not stale.exists()
    assert not current.exists()


async def test_session_resolution_is_removed_on_session_delete(tmp_path: Path) -> None:
    """Deleting a session through the runner API removes its extracted bundle directory."""
    workdirs = _SessionSpecWorkdirs()
    extraction = tmp_path / "extraction"
    extraction.mkdir()
    assert await workdirs.retain("session", workdirs.lease("session"), extraction)

    async with httpx.AsyncClient(
        base_url="https://server.invalid",
        transport=httpx.MockTransport(lambda _: httpx.Response(404)),
    ) as server_client:
        app = create_runner_app(server_client=server_client, spec_workdir_cleanup=workdirs.release)
        async with httpx.AsyncClient(
            base_url="https://runner.invalid", transport=httpx.ASGITransport(app=app)
        ) as runner_client:
            response = await runner_client.delete("/v1/sessions/session")

    assert response.status_code == 200
    assert not extraction.exists()


async def test_invalid_bundle_leaves_no_partial_extraction(tmp_path: Path) -> None:
    """A bundle that fails to load is removed rather than left in the extraction root."""
    async with httpx.AsyncClient(
        transport=httpx.MockTransport(lambda _: httpx.Response(200, content=b"not a tarball")),
        base_url="http://server.test",
    ) as client:
        with pytest.raises(ExtractionError):
            await _resolve_agent_spec_from_server(
                client, _AgentSpecCache(tmp_path), "ag_bad", session_id="conv_test"
            )
    assert list(tmp_path.iterdir()) == []


# Handlers this module declares as an operator-configured policy module.
POLICY_REGISTRY = [{"handler": "example_org.policies.configured_gate"}]


def _policy_bundle(handler: str) -> bytes:
    config = (
        "spec_version: 1\nname: policy-agent\nexecutor:\n  config:\n    harness: claude-sdk\n"
        "guardrails:\n  policies:\n    gate:\n      type: function\n      on: [tool_call]\n"
        f"      function:\n        path: {handler}\n        arguments: {{}}\n"
    )
    return bundle_files({"config.yaml": config.encode()})


@pytest.fixture
def restored_policy_registry() -> Iterator[None]:
    yield
    load_registry()


def _policy_modules_header(modules: list[str]) -> dict[str, str]:
    return {POLICY_MODULES_HEADER: json.dumps(modules)}


async def _resolve_tenant_policy_bundle(
    cache: _AgentSpecCache, handler: str, headers: dict[str, str] | None = None
) -> ResolvedSpec | None:
    bundle = _policy_bundle(handler)
    async with httpx.AsyncClient(
        transport=httpx.MockTransport(
            lambda _: httpx.Response(200, content=bundle, headers=headers or {})
        ),
        base_url="http://server.test",
    ) as client:
        return await _resolve_agent_spec_from_server(
            client, cache, "ag_policy", session_id="conv_test"
        )


async def test_runner_accepts_tenant_handler_from_server_policy_modules(
    tmp_path: Path, restored_policy_registry: None
) -> None:
    """A tenant bundle may use a handler from a module the server sends with the bundle."""
    headers = _policy_modules_header([__name__])

    resolved = await _resolve_tenant_policy_bundle(
        _AgentSpecCache(tmp_path), "example_org.policies.configured_gate", headers
    )

    assert resolved is not None
    assert resolved.spec.name == "policy-agent"


async def test_runner_rejects_tenant_handler_outside_server_policy_modules(
    tmp_path: Path, restored_policy_registry: None
) -> None:
    """A handler the server does not configure is rejected, even with a module list present."""
    headers = _policy_modules_header([__name__])

    with pytest.raises(OmnigentError, match="not a registered policy handler"):
        await _resolve_tenant_policy_bundle(
            _AgentSpecCache(tmp_path), "example_org.policies.unconfigured_gate", headers
        )


async def test_runner_rejects_tenant_handler_without_module_list(
    tmp_path: Path, restored_policy_registry: None
) -> None:
    """A tenant bundle with a custom handler is rejected when the server sends no module list."""
    with pytest.raises(OmnigentError, match="not a registered policy handler"):
        await _resolve_tenant_policy_bundle(
            _AgentSpecCache(tmp_path), "example_org.policies.configured_gate"
        )


async def test_runner_drops_previous_policy_modules_when_server_omits_them(
    tmp_path: Path, restored_policy_registry: None
) -> None:
    """Registration follows the latest response: a later list without the module rejects it."""
    cache = _AgentSpecCache(tmp_path)
    handler = "example_org.policies.configured_gate"
    await _resolve_tenant_policy_bundle(cache, handler, _policy_modules_header([__name__]))

    with pytest.raises(OmnigentError, match="not a registered policy handler"):
        await _resolve_tenant_policy_bundle(cache, handler)


async def test_runner_accepts_tenant_handler_on_local_single_user_server(
    tmp_path: Path, restored_policy_registry: None
) -> None:
    """A local single-user server keeps its operator's custom handlers for tenant bundles."""
    resolved = await _resolve_tenant_policy_bundle(
        _AgentSpecCache(tmp_path),
        "example_org.policies.unconfigured_gate",
        {LOCAL_SINGLE_USER_HEADER: "1"},
    )

    assert resolved is not None
    assert resolved.spec.name == "policy-agent"


@pytest.mark.parametrize("raw", ["not json", '"a string"', '["ok", 3]'])
async def test_runner_rejects_malformed_policy_modules_header(tmp_path: Path, raw: str) -> None:
    """A malformed module list fails the resolution instead of registering nothing silently."""
    with pytest.raises(RuntimeError, match="malformed policy modules header"):
        await _resolve_tenant_policy_bundle(
            _AgentSpecCache(tmp_path),
            "example_org.policies.configured_gate",
            {POLICY_MODULES_HEADER: raw},
        )
