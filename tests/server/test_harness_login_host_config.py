"""Per-owner host-config render for harness logins + managed-host launch.

The render is generic server-launched-session plumbing; the launch test
exercises it through ``launch_managed_host`` (the ``sandbox.host_config``
instance) with the fake launcher, asserting the config installed on the
host carries the owner's providers.
"""

from __future__ import annotations

import copy
import time
from dataclasses import dataclass
from typing import Any

import pytest

from omnigent.onboarding.provider_config import load_providers
from omnigent.onboarding.sandboxes.base import SandboxHostLauncher
from omnigent.server.harness_logins import (
    HarnessLoginConfig,
    build_owner_host_config_renderer,
    harness_login_configs_from_providers,
    render_owner_host_config,
)
from omnigent.server.managed_hosts import (
    ManagedSandboxConfig,
    ManagedSandboxDeployment,
    launch_managed_host,
)
from omnigent.stores.host_store import HostStore


class _RecordingLauncher(SandboxHostLauncher):
    """Minimal managed-host launcher recording the installed host_config.

    Local stand-in for tests.server.helpers.FakeSandboxLauncher (whose
    module needs test extras this environment may not carry).
    """

    provider = "modal"  # type: ignore[assignment]

    def __init__(self, host_store: HostStore, owner: str) -> None:
        self._host_store = host_store
        self._owner = owner
        self.host_configs: list[dict[str, Any] | None] = []

    def prepare(self) -> None:
        pass

    def provision(self, host_name: str) -> str:
        return "sb-fake-1"

    def start_host(
        self,
        sandbox_id: str,
        *,
        token: str,
        host_id: str,
        host_name: str,
        server_url: str,
        repos: Any = (),
        host_config: Any = None,
        on_stage: Any = None,
    ) -> str:
        self.host_configs.append(host_config)
        self._host_store.upsert_on_connect(host_id=host_id, name=host_name, user_id=self._owner)
        return "/root/workspace"


_DEPLOYMENT: dict[str, Any] = {
    "providers": {
        "litellm": {
            "kind": "gateway",
            "default": ["anthropic", "openai"],
            "anthropic": {"base_url": "https://gw.example/v1", "api_key_ref": "env:GW_KEY"},
            "openai": {"base_url": "https://gw.example/v1", "api_key_ref": "env:GW_KEY"},
        },
        "claude-enterprise": {
            "kind": "subscription",
            "cli": "claude",
            "allowed_organization_ids": ["org-example"],
        },
    }
}
_OWNER_CLAUDE = {
    "claude-enterprise": {
        "kind": "subscription",
        "cli": "claude",
        "allowed_organization_ids": ["org-example"],
    }
}


def test_owner_login_claims_family_default_over_gateway() -> None:
    deployment = copy.deepcopy(_DEPLOYMENT)
    rendered = render_owner_host_config(deployment, _OWNER_CLAUDE)
    assert rendered is not None
    providers = rendered["providers"]
    assert providers["claude-enterprise"]["default"] == ["anthropic"]
    # Gateway keeps the family the owner did not claim.
    assert providers["litellm"]["default"] == ["openai"]
    # Exactly one default per family: the rendered config parses cleanly.
    entries = load_providers(rendered)
    assert entries["claude-enterprise"].default_families == frozenset({"anthropic"})
    # Inputs are not mutated.
    assert deployment == _DEPLOYMENT


def test_locked_family_keeps_deployment_default() -> None:
    deployment = {**copy.deepcopy(_DEPLOYMENT), "locked_provider_families": ["anthropic"]}
    rendered = render_owner_host_config(deployment, _OWNER_CLAUDE)
    assert rendered is not None
    providers = rendered["providers"]
    assert providers["litellm"]["default"] == ["anthropic", "openai"]
    # Owner entry still rendered (explicitly selectable), just not default.
    assert "default" not in providers["claude-enterprise"]
    assert "locked_provider_families" not in rendered


def test_malformed_lock_list_fails_closed() -> None:
    deployment = {**copy.deepcopy(_DEPLOYMENT), "locked_provider_families": "anthropic"}
    rendered = render_owner_host_config(deployment, _OWNER_CLAUDE)
    assert rendered is not None
    assert rendered["providers"]["litellm"]["default"] == ["anthropic", "openai"]
    assert "default" not in rendered["providers"]["claude-enterprise"]


def test_explicit_default_false_opts_out_and_copilot_claims_nothing() -> None:
    owner = {
        "claude-enterprise": {"kind": "subscription", "cli": "claude", "default": False},
        "copilot-enterprise": {"kind": "subscription", "cli": "copilot"},
    }
    rendered = render_owner_host_config(copy.deepcopy(_DEPLOYMENT), owner)
    assert rendered is not None
    providers = rendered["providers"]
    assert providers["litellm"]["default"] == ["anthropic", "openai"]
    assert providers["copilot-enterprise"] == {"kind": "subscription", "cli": "copilot"}


def test_no_deployment_and_no_owner_providers_renders_none() -> None:
    assert render_owner_host_config(None, {}) is None
    rendered = render_owner_host_config(None, _OWNER_CLAUDE)
    assert rendered is not None
    assert rendered["providers"]["claude-enterprise"]["default"] == ["anthropic"]


def test_configs_carry_provider_entries_for_render() -> None:
    providers = load_providers(copy.deepcopy(_DEPLOYMENT))
    configs = harness_login_configs_from_providers(providers)
    assert configs["claude"].provider_entries == _OWNER_CLAUDE


@dataclass
class _Connection:
    metadata: dict[str, Any]


class _Store:
    def __init__(self, connection: _Connection | None) -> None:
        self._connection = connection

    def get(self, user_id: str) -> _Connection | None:
        return self._connection


def _renderer(connection: _Connection | None, *, enabled: bool = True):
    config = HarnessLoginConfig(
        cli="claude",
        provider_names=("claude-enterprise",),
        provider_entries=copy.deepcopy(_OWNER_CLAUDE),
        enabled=lambda: enabled,
    )
    return build_owner_host_config_renderer({"claude": (config, _Store(connection))})


def test_renderer_only_renders_connected_unexpired_owner() -> None:
    connected = _renderer(_Connection({"status": "connected", "expires_at": time.time() + 3600}))
    rendered = connected("alice@example.com", copy.deepcopy(_DEPLOYMENT))
    assert rendered is not None
    assert rendered["providers"]["claude-enterprise"]["default"] == ["anthropic"]

    for renderer in (
        _renderer(None),
        _renderer(_Connection({"expires_at": time.time() - 10})),
        _renderer(_Connection({"expires_at": None}), enabled=False),
    ):
        rendered = renderer("alice@example.com", copy.deepcopy(_DEPLOYMENT))
        assert rendered is not None
        assert rendered["providers"]["litellm"]["default"] == ["anthropic", "openai"]
        assert "default" not in rendered["providers"]["claude-enterprise"]


@pytest.mark.asyncio
async def test_managed_launch_installs_owner_rendered_host_config(db_uri: str) -> None:
    """Generic managed-host launch: owner's providers land in host_config."""
    host_store = HostStore(db_uri)
    owner = "alice@example.com"

    fake = _RecordingLauncher(host_store, owner)
    deployment = ManagedSandboxDeployment.single(
        ManagedSandboxConfig(
            server_url="https://srv.example.com",
            launcher_factory=lambda: fake,
            token_ttl_s=3600,
            host_config=copy.deepcopy(_DEPLOYMENT),
        )
    )
    deployment.owner_host_config = _renderer(_Connection({"expires_at": None}))

    await launch_managed_host(config=deployment, owner=owner, host_store=host_store)

    expected = render_owner_host_config(copy.deepcopy(_DEPLOYMENT), _OWNER_CLAUDE)
    assert fake.host_configs == [expected]


@pytest.mark.asyncio
async def test_managed_launch_survives_renderer_fault(db_uri: str) -> None:
    host_store = HostStore(db_uri)
    owner = "alice@example.com"

    def _boom(owner_id: str, host_config: Any) -> Any:
        raise RuntimeError("render fault")

    fake = _RecordingLauncher(host_store, owner)
    deployment = ManagedSandboxDeployment.single(
        ManagedSandboxConfig(
            server_url="https://srv.example.com",
            launcher_factory=lambda: fake,
            token_ttl_s=3600,
            host_config=copy.deepcopy(_DEPLOYMENT),
        )
    )
    deployment.owner_host_config = _boom
    result = await launch_managed_host(config=deployment, owner=owner, host_store=host_store)
    assert result.workspace == "/root/workspace"
    assert fake.host_configs == [_DEPLOYMENT]
