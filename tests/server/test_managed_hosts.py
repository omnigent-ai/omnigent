"""Tests for :mod:`omnigent.server.managed_hosts`."""

from __future__ import annotations

import asyncio
import datetime
import logging
import re
import subprocess
import sys
import threading
import time
import types
import uuid
from collections.abc import Callable, Iterator, Sequence
from dataclasses import replace
from pathlib import Path
from types import SimpleNamespace
from typing import Any, ClassVar

import click
import pytest
from fastapi import FastAPI, HTTPException
from httpx import ASGITransport, AsyncClient
from pydantic import BaseModel, TypeAdapter

from omnigent.db.utils import builtin_agent_id, generate_agent_id, now_epoch
from omnigent.entities.agent import Agent
from omnigent.onboarding.sandboxes.base import (
    SandboxGoneError,
    SandboxHostLauncher,
    render_host_config_write_command,
)
from omnigent.onboarding.sandboxes.blaxel import managed_token_ttl_s as blaxel_managed_token_ttl_s
from omnigent.onboarding.sandboxes.e2b import managed_token_ttl_s as e2b_managed_token_ttl_s
from omnigent.onboarding.sandboxes.lambda_microvm import (
    managed_token_ttl_s as lambda_microvm_managed_token_ttl_s,
)
from omnigent.onboarding.sandboxes.registry import (
    COMMUNITY_MODULE_PREFIX,
    SandboxProviderContribution,
    SandboxProviderMetadata,
    reset_plugin_state_for_tests,
)
from omnigent.runtime.agent_cache import AgentCache
from omnigent.server.app import create_app
from omnigent.server.feature_flags import Feature
from omnigent.server.managed_hosts import (
    BOXLITE_MANAGED_TOKEN_TTL_S,
    DAYTONA_MANAGED_TOKEN_TTL_S,
    ISLO_MANAGED_TOKEN_TTL_S,
    KUBERNETES_HOME_SIZE_LIMIT_DEFAULT,
    KUBERNETES_MANAGED_TOKEN_TTL_S,
    MANAGED_REPO_LABEL_KEY,
    MICROSANDBOX_MANAGED_TOKEN_TTL_S,
    MODAL_MANAGED_TOKEN_TTL_S,
    OPENSHELL_MANAGED_TOKEN_TTL_S,
    ManagedHostLaunch,
    ManagedLaunch,
    ManagedLaunchTracker,
    ManagedSandboxConfig,
    ManagedSandboxDeployment,
    RepoWorkspace,
    build_owner_launcher,
    host_resume_supported,
    launch_managed_host,
    managed_repo_labels,
    parse_project_repository,
    parse_repo_workspace,
    parse_sandbox_config,
    read_managed_repo_workspaces,
    relaunch_managed_host,
    resolve_managed_agent_label,
    resume_managed_host,
    terminate_managed_host,
    unattended_relaunch_backoff_s,
)
from omnigent.server.managed_sandbox_reaper import ManagedSandboxReaper
from omnigent.stores.agent_store.sqlalchemy_store import SqlAlchemyAgentStore
from omnigent.stores.artifact_store.local import LocalArtifactStore
from omnigent.stores.conversation_store import DeliveryClaim
from omnigent.stores.conversation_store.sqlalchemy_store import SqlAlchemyConversationStore
from omnigent.stores.file_store.sqlalchemy_store import SqlAlchemyFileStore
from omnigent.stores.host_store import MANAGED_RESUME_LEASE, Host, HostStore
from tests._helpers.conversation_store import record_background_tasks
from tests._helpers.import_host_harness import serving_features
from tests._helpers.polling import poll_until_async
from tests._helpers.statements import recorded_statements
from tests.server.helpers import (
    FakeSandboxLauncher,
    HostStartInvocation,
    install_fake_blaxel_launcher,
    install_fake_boxlite_launcher,
    install_fake_daytona_launcher,
    install_fake_e2b_launcher,
    install_fake_islo_launcher,
    install_fake_kubernetes_launcher,
    install_fake_lambda_microvm_launcher,
    install_fake_microsandbox_launcher,
    install_fake_modal_launcher,
    install_fake_openshell_launcher,
)

pytestmark = pytest.mark.asyncio

_OWNER = "alice@example.com"


def _injected_config(
    fake: FakeSandboxLauncher,
    *,
    server_url: str = "https://srv.example.com",
    token_ttl_s: int = 3600,
    host_config: dict[str, object] | None = None,
) -> ManagedSandboxDeployment:
    """
    Build a one-provider deployment that injects *fake* through the
    launcher-factory seam — the same way an embedding deployment injects
    a custom launcher.

    :param fake: The launcher every launch should use.
    :param server_url: Server URL the sandbox host dials back to.
    :param token_ttl_s: Launch-token lifetime in seconds.
    :param host_config: In-sandbox config.yaml content to forward, or ``None``.
    :returns: A ready one-provider :class:`ManagedSandboxDeployment`.
    """
    return ManagedSandboxDeployment.single(
        ManagedSandboxConfig(
            server_url=server_url,
            launcher_factory=lambda: fake,
            token_ttl_s=token_ttl_s,
            host_config=host_config,
        )
    )


async def test_direct_launch_without_catalog_rejects_missing_selection_before_prepare(
    db_uri: str,
) -> None:
    class ProfileLauncher(FakeSandboxLauncher):
        manages_profiles: ClassVar[bool] = True

        def prepare(self) -> None:
            pytest.fail("Unselected provider must not prepare")

    with pytest.raises(HTTPException) as caught:
        await launch_managed_host(
            config=_injected_config(ProfileLauncher()), owner=_OWNER, host_store=HostStore(db_uri)
        )
    assert caught.value.status_code == 422


class _ClassifyingFakeSandboxLauncher(FakeSandboxLauncher):
    """
    A fake that declares ``classifies_runner_by_agent`` and records the
    ``agent_name`` threaded to ``start_host``.

    Stands in for the Kubernetes launcher — the only in-tree provider that
    consumes the classifier. The exec-model :class:`FakeSandboxLauncher` does
    NOT declare the capability, so the launch path never passes it the keyword.
    """

    def __init__(self, **kwargs: Any) -> None:
        super().__init__(**kwargs)
        self.agent_names: list[str | None] = []

    @property
    def capabilities(self) -> Any:
        return replace(super().capabilities, classifies_runner_by_agent=True)

    def start_host(self, sandbox_id: str, *, agent_name: str | None = None, **kwargs: Any) -> str:
        """Record the threaded agent name, then run the shared exec-model start."""
        self.agent_names.append(agent_name)
        return super().start_host(sandbox_id, **kwargs)


class _StubAgentStore:
    """Minimal AgentStore stand-in returning crafted agents (or raising)."""

    def __init__(self, agents: dict[str, Agent] | None = None, *, error: bool = False) -> None:
        self._agents = agents or {}
        self._error = error

    def get(self, agent_id: str) -> Agent | None:
        if self._error:
            raise RuntimeError("simulated agent-store failure")
        return self._agents.get(agent_id)


def _task_starting_store() -> SimpleNamespace:
    """Conversation-store stand-in that only starts background work, as a plain task."""
    return SimpleNamespace(create_background_task=asyncio.create_task)


# ── parse_sandbox_config ────────────────────────────────────


def test_parse_absent_section_disables_managed_hosts() -> None:
    """No ``sandbox:`` section → managed hosts simply not configured."""
    assert parse_sandbox_config(None) is None


@pytest.mark.parametrize(
    ("value", "expected_ttl"),
    [(None, MODAL_MANAGED_TOKEN_TTL_S), (300, 300), (3600, 3600), (31_536_000, 31_536_000)],
)
def test_parse_token_ttl_override(value: int | None, expected_ttl: int) -> None:
    config = parse_sandbox_config(
        {"provider": "modal", "server_url": "https://s.example.com", "token_ttl_s": value}
    )
    assert config is not None
    assert config.default.token_ttl_s == expected_ttl


@pytest.mark.parametrize("value", [False, 300.0, "3600", 0, 299, 31_536_001, 10**400])
def test_parse_token_ttl_rejects_malformed_value(value: object) -> None:
    with pytest.raises(ValueError, match=r"sandbox\.token_ttl_s"):
        parse_sandbox_config(
            {"provider": "modal", "server_url": "https://s.example.com", "token_ttl_s": value}
        )


def test_parse_reaper_defaults_disabled_with_thirty_day_cutoff() -> None:
    """Managed sandbox cleanup is opt-in and defaults to a 30-day age."""
    config = parse_sandbox_config({"provider": "modal", "server_url": "https://s.example.com"})
    assert config is not None
    assert config.reaper.enabled is False
    assert config.reaper.terminate_after_offline_days == 30
    assert config.reaper.sweep_interval_s == 86400


def test_parse_reaper_is_one_deployment_wide_policy_for_multiple_providers() -> None:
    """One top-level reaper config applies across every offered provider."""
    config = parse_sandbox_config(
        {
            "server_url": "https://s.example.com",
            "reaper": {
                "enabled": True,
                "terminate_after_offline_days": 7,
                "sweep_interval_s": 1234,
            },
            "providers": [
                {"provider": "modal"},
                {"provider": "e2b"},
            ],
        }
    )
    assert config is not None
    assert config.reaper.enabled is True
    assert config.reaper.terminate_after_offline_days == 7
    assert config.reaper.sweep_interval_s == 1234
    assert [entry.provider for entry in config.offered()] == ["modal", "e2b"]


@pytest.mark.parametrize(
    ("reaper", "expected_fragment"),
    [
        (True, "must be a mapping"),
        ({"enabled": "yes"}, "enabled.*boolean"),
        ({"terminate_after_offline_days": 0}, "positive integer"),
        ({"terminate_after_offline_days": True}, "positive integer"),
        ({"terminate_after_offline_days": "30d"}, "positive integer"),
        ({"sweep_interval_s": 0}, "positive integer"),
        ({"sweep_interval_s": True}, "positive integer"),
        ({"sweep_interval_s": "1d"}, "positive integer"),
        ({"offline_after_s": 60}, "unknown key"),
    ],
)
def test_parse_reaper_rejects_malformed_config(
    reaper: object,
    expected_fragment: str,
) -> None:
    """Reaper typos fail server startup instead of silently disabling cleanup."""
    with pytest.raises(ValueError, match=expected_fragment):
        parse_sandbox_config(
            {
                "provider": "modal",
                "server_url": "https://s.example.com",
                "reaper": reaper,
            }
        )


def test_parse_reaper_rejects_per_provider_override() -> None:
    """The reaper loop is configured once, never independently per provider."""
    with pytest.raises(ValueError, match="deployment-wide"):
        parse_sandbox_config(
            {
                "server_url": "https://s.example.com",
                "providers": [
                    {"provider": "modal", "reaper": {"enabled": True}},
                    {"provider": "e2b"},
                ],
            }
        )


def test_parse_shutdown_drain_defaults_to_no_wait() -> None:
    """A single replica has nowhere for an in-flight launch to bind, so shutdown doesn't wait."""
    config = parse_sandbox_config({"provider": "modal", "server_url": "https://s.example.com"})
    assert config is not None
    assert config.shutdown_drain_s == 0.0


@pytest.mark.parametrize("providers", [False, True])
def test_parse_shutdown_drain_is_deployment_wide(providers: bool) -> None:
    raw: dict[str, object] = {"server_url": "https://s.example.com", "shutdown_drain_s": 240}
    if providers:
        raw["providers"] = [{"provider": "modal"}, {"provider": "e2b"}]
    else:
        raw["provider"] = "modal"
    config = parse_sandbox_config(raw)
    assert config is not None
    assert config.shutdown_drain_s == 240.0


@pytest.mark.parametrize("value", [-1, True, "240s", float("inf"), float("nan"), 10**400])
def test_parse_shutdown_drain_rejects_malformed_value(value: object) -> None:
    with pytest.raises(ValueError, match=r"shutdown_drain_s.*non-negative"):
        parse_sandbox_config(
            {"provider": "modal", "server_url": "https://s.example.com", "shutdown_drain_s": value}
        )


@pytest.mark.parametrize("value", [-1.0, float("inf"), float("nan")])
def test_directly_built_deployment_rejects_malformed_shutdown_drain(value: float) -> None:
    """Embedders build the deployment in code, so it validates the drain itself."""
    config = parse_sandbox_config({"provider": "modal", "server_url": "https://s.example.com"})
    assert config is not None
    with pytest.raises(ValueError, match=r"shutdown_drain_s.*non-negative"):
        ManagedSandboxDeployment(configs=config.configs, shutdown_drain_s=value)


def test_parse_shutdown_drain_rejects_per_provider_override() -> None:
    with pytest.raises(ValueError, match="deployment-wide"):
        parse_sandbox_config(
            {
                "server_url": "https://s.example.com",
                "providers": [{"provider": "modal", "shutdown_drain_s": 240}],
            }
        )


def test_parse_valid_modal_config_builds_image_parameterized_factory(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """
    The documented modal YAML shape parses into a config whose factory
    constructs Modal launchers carrying the configured image — the
    pre-baked-image thread that makes managed startup fast.
    """
    cfg = parse_sandbox_config(
        {
            "provider": "modal",
            # Trailing slash is normalized: the URL is interpolated into
            # `omnigent host --server <url>` and double slashes break joins.
            "server_url": "https://srv.example.com/",
            "modal": {"image": "docker.io/me/omnigent-host:latest"},
        }
    )
    assert cfg is not None
    cfg = cfg.default
    assert cfg.server_url == "https://srv.example.com"
    assert cfg.token_ttl_s == MODAL_MANAGED_TOKEN_TTL_S
    # modal is in PROVIDERS_WITH_MANAGED_LAUNCH, so the parsed config
    # advertises managed launch (drives /v1/info's capability flag).
    assert cfg.managed_launch_supported is True
    # The parsed provider is carried through so /v1/info can label the
    # web UI's option ("Modal Sandbox").
    assert cfg.provider == "modal"
    # The factory resolves ModalSandboxLauncher at call time; substitute
    # the fake at that public seam to observe the constructor wiring.
    fake = FakeSandboxLauncher()
    install_fake_modal_launcher(monkeypatch, fake)
    assert cfg.launcher_factory() is fake
    assert fake.image == "docker.io/me/omnigent-host:latest"
    # No secrets configured → None reaches the launcher (its env-var
    # fallback applies), not an empty list.
    assert fake.secrets is None


def test_parse_modal_without_image_defaults_to_official(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """
    `provider: modal` + `server_url` is a complete config: the image is
    optional and defaults to the official prebaked host image (the
    launcher resolves env override / official default when constructed
    with image=None).
    """
    cfg = parse_sandbox_config({"provider": "modal", "server_url": "https://s.example.com"})
    assert cfg is not None
    cfg = cfg.default
    fake = FakeSandboxLauncher()
    install_fake_modal_launcher(monkeypatch, fake)
    assert cfg.launcher_factory() is fake
    # image=None → the launcher's own resolution (env var → official
    # default) applies, rather than a config-pinned ref.
    assert fake.image is None


def test_parse_non_modal_provider_yields_rejecting_factory() -> None:
    """
    lakebox configs parse (a deployment can stage config before
    managed-launch support lands), but their factory rejects with a 400
    naming the provider when a managed session is actually requested.
    """
    cfg = parse_sandbox_config({"provider": "lakebox", "server_url": "https://s.example.com"})
    assert cfg is not None
    cfg = cfg.default
    # A staged provider must not advertise managed launch on /v1/info —
    # the web UI would offer a sandbox option every create rejects.
    assert cfg.managed_launch_supported is False
    # The provider is still parsed onto the config; /v1/info gates on
    # managed_launch_supported, so the name is not surfaced while staged.
    assert cfg.provider == "lakebox"
    with pytest.raises(HTTPException) as exc:
        cfg.launcher_factory()
    assert exc.value.status_code == 400
    assert "lakebox" in exc.value.detail


def test_parse_valid_daytona_config_builds_parameterized_factory(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """
    The documented daytona YAML shape parses into a config whose
    factory constructs Daytona launchers carrying the configured image
    and env-passthrough names, sizing, auto-delete and named secrets,
    with the daytona token TTL (keepalives extend sandboxes; 7-day policy bound).
    """
    cfg = parse_sandbox_config(
        {
            "provider": "daytona",
            "server_url": "https://srv.example.com/",
            "daytona": {
                "image": "docker.io/me/omnigent-host:latest",
                "env": ["OPENAI_API_KEY", "GIT_TOKEN"],
                "cpu": 4,
                "memory": 8,
                "disk": 20,
                "auto_stop_minutes": 60,
                "auto_delete_interval": 60,
                "secrets": {"MY_API_KEY": "my-secret-name"},
            },
        }
    )
    assert cfg is not None
    cfg = cfg.default
    assert cfg.server_url == "https://srv.example.com"
    assert cfg.token_ttl_s == DAYTONA_MANAGED_TOKEN_TTL_S
    assert cfg.managed_launch_supported is True
    fake = FakeSandboxLauncher()
    install_fake_daytona_launcher(monkeypatch, fake)
    assert cfg.launcher_factory() is fake
    assert fake.image == "docker.io/me/omnigent-host:latest"
    assert fake.env == ["OPENAI_API_KEY", "GIT_TOKEN"]
    assert (fake.cpu, fake.memory, fake.disk) == (4, 8, 20)
    assert fake.auto_delete_interval == 60
    assert fake.auto_stop_minutes == 60
    assert fake.daytona_secrets == {"MY_API_KEY": "my-secret-name"}


def test_daytona_snapshot_conflicts_with_image() -> None:
    """A snapshot names the image to boot, so a registry image as well is ambiguous."""
    with pytest.raises(ValueError, match=r"sandbox\.daytona\.snapshot.*image"):
        parse_sandbox_config(
            {
                "provider": "daytona",
                "server_url": "https://server.example.com",
                "daytona": {"snapshot": "omnigent-host", "image": "example.com/host:latest"},
            }
        )


def test_parse_daytona_without_section_defaults(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """
    `provider: daytona` + `server_url` is a complete config: image,
    env, sizing and secrets are optional and reach the launcher as None
    (its own env-var fallbacks / official-image and size defaults apply).
    """
    cfg = parse_sandbox_config({"provider": "daytona", "server_url": "https://s.example.com"})
    assert cfg is not None
    cfg = cfg.default
    fake = FakeSandboxLauncher()
    install_fake_daytona_launcher(monkeypatch, fake)
    assert cfg.launcher_factory() is fake
    assert fake.image is None
    assert fake.snapshot is None
    assert fake.env is None
    assert (fake.cpu, fake.memory, fake.disk, fake.auto_delete_interval) == (None,) * 4
    assert fake.auto_stop_minutes is None
    assert fake.daytona_secrets is None


@pytest.mark.parametrize(("minutes", "ok"), [(19, False), (20, True), (0, True)])
def test_daytona_auto_stop_must_outlast_the_keepalive(
    monkeypatch: pytest.MonkeyPatch, minutes: int, ok: bool
) -> None:
    """
    A positive auto-stop shorter than twice the 600 s keepalive could
    stop a sandbox whose runner is still working; ``0`` uses the default.
    """
    monkeypatch.delenv("OMNIGENT_MANAGED_KEEPALIVE_INTERVAL_S", raising=False)
    raw = {
        "provider": "daytona",
        "server_url": "https://s.example.com",
        "daytona": {"auto_stop_minutes": minutes},
    }
    if ok:
        assert parse_sandbox_config(raw) is not None
    else:
        with pytest.raises(ValueError, match="twice the keepalive interval"):
            parse_sandbox_config(raw)


def test_parse_valid_blaxel_config_builds_parameterized_factory(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    cfg = parse_sandbox_config(
        {
            "provider": "blaxel",
            "server_url": "https://srv.example.com/",
            "blaxel": {
                "image": "blaxel/omnigent-host:test-tag",
                "env": ["OPENAI_API_KEY"],
                "region": "us-test-1",
                "memory_mb": 8192,
                "ttl": "24h",
            },
        }
    )

    assert cfg is not None
    cfg = cfg.default
    assert cfg.server_url == "https://srv.example.com"
    assert cfg.token_ttl_s == blaxel_managed_token_ttl_s("24h")
    assert cfg.managed_launch_supported is True
    fake = FakeSandboxLauncher()
    install_fake_blaxel_launcher(monkeypatch, fake)
    assert cfg.launcher_factory() is fake
    assert fake.image == "blaxel/omnigent-host:test-tag"
    assert fake.env == ["OPENAI_API_KEY"]
    assert fake.region == "us-test-1"
    assert fake.memory_mb == 8192
    assert fake.ttl == "24h"


def test_parse_blaxel_without_section_uses_launcher_fallbacks(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    cfg = parse_sandbox_config({"provider": "blaxel", "server_url": "https://s.example"})

    assert cfg is not None
    cfg = cfg.default
    fake = FakeSandboxLauncher()
    install_fake_blaxel_launcher(monkeypatch, fake)
    assert cfg.launcher_factory() is fake
    assert fake.image is None
    assert fake.env is None
    assert fake.region is None
    assert fake.memory_mb is None
    assert fake.ttl is None
    assert cfg.token_ttl_s == blaxel_managed_token_ttl_s()


def test_parse_blaxel_token_ttl_tracks_configured_sandbox_ttl() -> None:
    """
    A managed session sized past the 24h default raises the sandbox age and
    the launch-token lifetime together, so the token never expires while
    Blaxel still keeps the host alive.
    """
    cfg = parse_sandbox_config(
        {
            "provider": "blaxel",
            "server_url": "https://s.example",
            "blaxel": {"ttl": "7d"},
        }
    )

    assert cfg is not None
    cfg = cfg.default
    assert cfg.token_ttl_s == 7 * 24 * 3600 + 3600
    assert cfg.token_ttl_s > blaxel_managed_token_ttl_s()


def test_parse_blaxel_rejects_malformed_sandbox_ttl() -> None:
    with pytest.raises(ValueError, match=re.escape("sandbox.blaxel.ttl")):
        parse_sandbox_config(
            {
                "provider": "blaxel",
                "server_url": "https://s.example",
                "blaxel": {"ttl": "forever"},
            }
        )


def test_parse_valid_boxlite_cloud_config_builds_parameterized_factory(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """
    The documented boxlite YAML shape (cloud: remote ``boxlite serve``)
    parses into a config whose factory constructs boxlite launchers
    carrying the endpoint, image, and env-passthrough names, with the
    boxlite token TTL (no platform lifetime cap; 7-day policy bound).
    """
    cfg = parse_sandbox_config(
        {
            "provider": "boxlite",
            "server_url": "https://srv.example.com/",
            "boxlite": {
                "image": "docker.io/me/omnigent-host:latest",
                "env": ["OPENAI_API_KEY", "GIT_TOKEN"],
                "cloud": {"endpoint": "https://boxlite.example.com:8100"},
                "disk_size_gb": 100,
            },
        }
    )
    assert cfg is not None
    cfg = cfg.default
    assert cfg.server_url == "https://srv.example.com"
    assert cfg.token_ttl_s == BOXLITE_MANAGED_TOKEN_TTL_S
    assert cfg.managed_launch_supported is True
    assert cfg.provider == "boxlite"
    fake = FakeSandboxLauncher()
    install_fake_boxlite_launcher(monkeypatch, fake)
    assert cfg.launcher_factory() is fake
    assert fake.endpoint == "https://boxlite.example.com:8100"
    assert fake.image == "docker.io/me/omnigent-host:latest"
    assert fake.env == ["OPENAI_API_KEY", "GIT_TOKEN"]
    assert fake.disk_size_gb == 100


def test_parse_boxlite_without_section_defaults_local(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """
    `provider: boxlite` + `server_url` is a complete config: the boxlite
    block is optional, so endpoint/image/env reach the launcher as None
    — LOCAL mode (embedded micro-VMs on the server host, no endpoint).
    """
    cfg = parse_sandbox_config({"provider": "boxlite", "server_url": "https://s.example.com"})
    assert cfg is not None
    cfg = cfg.default
    fake = FakeSandboxLauncher()
    install_fake_boxlite_launcher(monkeypatch, fake)
    assert cfg.launcher_factory() is fake
    assert fake.endpoint is None
    assert fake.image is None
    assert fake.env is None
    assert fake.disk_size_gb is None


def test_parse_boxlite_resources_reach_launcher(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """
    `sandbox.boxlite.cpus` / `memory_mib` reach the launcher.

    These were module constants, so a workload that needed more than the
    built-in 4096 MiB had no way to ask for it: the guest kernel OOM-killed it
    and the host saw only a stalled session.
    """
    cfg = parse_sandbox_config(
        {
            "provider": "boxlite",
            "server_url": "https://s.example.com",
            "boxlite": {"cpus": 4, "memory_mib": 8192},
        }
    )
    assert cfg is not None
    cfg = cfg.default
    fake = FakeSandboxLauncher()
    install_fake_boxlite_launcher(monkeypatch, fake)
    assert cfg.launcher_factory() is fake
    assert fake.cpus == 4
    assert fake.memory_mib == 8192


def test_parse_boxlite_resources_default_to_none_when_omitted(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Omitting them keeps the launcher's own defaults — None, not 0."""
    cfg = parse_sandbox_config({"provider": "boxlite", "server_url": "https://s.example.com"})
    assert cfg is not None
    cfg = cfg.default
    fake = FakeSandboxLauncher()
    install_fake_boxlite_launcher(monkeypatch, fake)
    assert cfg.launcher_factory() is fake
    assert fake.cpus is None
    assert fake.memory_mib is None


@pytest.mark.parametrize("key", ["cpus", "memory_mib"])
@pytest.mark.parametrize("bad", [0, -1, "8192", 1.5, True])
def test_parse_boxlite_resources_reject_non_positive_integers(key: str, bad: object) -> None:
    """A bad value fails loudly at config load, naming the field."""
    with pytest.raises(ValueError, match=f"sandbox.boxlite.{key}"):
        parse_sandbox_config(
            {
                "provider": "boxlite",
                "server_url": "https://s.example.com",
                "boxlite": {key: bad},
            }
        )


def test_parse_boxlite_local_customization_reaches_launcher(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """
    `sandbox.boxlite.home_dir` + `registry` reach the launcher: a custom data
    dir and a private-registry block (credential env NAMES, never values).
    """
    cfg = parse_sandbox_config(
        {
            "provider": "boxlite",
            "server_url": "https://s.example.com",
            "boxlite": {
                "local": {
                    "home_dir": "/data/boxlite",
                    "registry": {
                        "host": "ghcr.io",
                        "username_env": "GHCR_USER",
                        "password_env": "GHCR_PAT",
                    },
                },
            },
        }
    )
    assert cfg is not None
    cfg = cfg.default
    fake = FakeSandboxLauncher()
    install_fake_boxlite_launcher(monkeypatch, fake)
    assert cfg.launcher_factory() is fake
    assert fake.home_dir == "/data/boxlite"
    assert fake.registry == {
        "host": "ghcr.io",
        "username_env": "GHCR_USER",
        "password_env": "GHCR_PAT",
    }


def test_parse_valid_islo_config_builds_parameterized_factory(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """
    The documented islo YAML shape parses into a config whose factory
    constructs Islo launchers carrying image, env names, API override,
    and optional Islo sandbox sizing/profile fields.
    """
    cfg = parse_sandbox_config(
        {
            "provider": "islo",
            "server_url": "https://srv.example.com/",
            "islo": {
                "image": "docker.io/me/omnigent-host:latest",
                "env": ["OPENAI_API_KEY", "GIT_TOKEN"],
                "base_url": "https://api.islo.dev/",
                "gateway_profile": "default",
                "snapshot_name": "warm-host",
                "workdir": "/root/workspace",
                "vcpus": 4,
                "memory_mb": 8192,
                "disk_gb": 40,
                "idle_pause_after_s": 1200,
            },
        }
    )
    assert cfg is not None
    cfg = cfg.default
    assert cfg.server_url == "https://srv.example.com"
    assert cfg.token_ttl_s == ISLO_MANAGED_TOKEN_TTL_S
    assert cfg.managed_launch_supported is True
    assert cfg.provider == "islo"
    fake = FakeSandboxLauncher()
    install_fake_islo_launcher(monkeypatch, fake)
    assert cfg.launcher_factory() is fake
    assert fake.image == "docker.io/me/omnigent-host:latest"
    assert fake.env == ["OPENAI_API_KEY", "GIT_TOKEN"]
    assert fake.base_url == "https://api.islo.dev/"
    assert fake.gateway_profile == "default"
    assert fake.snapshot_name == "warm-host"
    assert fake.workdir == "/root/workspace"
    assert fake.vcpus == 4
    assert fake.memory_mb == 8192
    assert fake.disk_gb == 40
    assert fake.idle_pause_after_s == 1200


def test_parse_islo_without_section_defaults(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """
    `provider: islo` + `server_url` is a complete config: optional
    constructor fields reach the launcher as None so its env-var
    fallbacks / official-image default apply.
    """
    cfg = parse_sandbox_config({"provider": "islo", "server_url": "https://s.example.com"})
    assert cfg is not None
    cfg = cfg.default
    fake = FakeSandboxLauncher()
    install_fake_islo_launcher(monkeypatch, fake)
    assert cfg.launcher_factory() is fake
    assert fake.image is None
    assert fake.env is None
    assert fake.base_url is None
    assert fake.gateway_profile is None
    assert fake.snapshot_name is None
    assert fake.workdir is None
    assert fake.vcpus is None
    assert fake.memory_mb is None
    assert fake.disk_gb is None
    assert fake.idle_pause_after_s == 900


def test_parse_islo_config_idle_pause_null_disables_lifecycle(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Explicit null opts out of Islo's default idle pause policy."""
    cfg = parse_sandbox_config(
        {
            "provider": "islo",
            "server_url": "https://s.example.com",
            "islo": {"idle_pause_after_s": None},
        }
    )
    assert cfg is not None
    cfg = cfg.default
    fake = FakeSandboxLauncher()
    install_fake_islo_launcher(monkeypatch, fake)

    assert cfg.launcher_factory() is fake
    assert fake.idle_pause_after_s is None


def test_parse_valid_e2b_config_builds_parameterized_factory(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """
    The documented e2b YAML shape parses into a config whose factory
    constructs E2B launchers carrying the configured template name and
    env-passthrough names, with the e2b token TTL (24h cap → mirror
    Modal's 25h token lifetime).
    """
    cfg = parse_sandbox_config(
        {
            "provider": "e2b",
            "server_url": "https://srv.example.com/",
            "e2b": {
                "template": "omnigent-host",
                "env": ["OPENAI_API_KEY", "GIT_TOKEN"],
            },
        }
    )
    assert cfg is not None
    cfg = cfg.default
    assert cfg.server_url == "https://srv.example.com"
    assert cfg.token_ttl_s == e2b_managed_token_ttl_s()
    assert cfg.managed_launch_supported is True
    assert cfg.provider == "e2b"
    fake = FakeSandboxLauncher()
    install_fake_e2b_launcher(monkeypatch, fake)
    assert cfg.launcher_factory() is fake
    assert fake.template == "omnigent-host"
    assert fake.env == ["OPENAI_API_KEY", "GIT_TOKEN"]


def test_parse_e2b_without_section_defaults(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """
    `provider: e2b` + `server_url` is a complete config: template and
    env are optional and reach the launcher as None (its own env-var
    fallbacks / default-template apply).
    """
    cfg = parse_sandbox_config({"provider": "e2b", "server_url": "https://s.example.com"})
    assert cfg is not None
    cfg = cfg.default
    fake = FakeSandboxLauncher()
    install_fake_e2b_launcher(monkeypatch, fake)
    assert cfg.launcher_factory() is fake
    assert fake.template is None
    assert fake.env is None


def test_parse_e2b_template_rejects_non_string(monkeypatch: pytest.MonkeyPatch) -> None:
    """A present-but-malformed e2b template fails loud at parse time."""
    with pytest.raises(ValueError, match=r"sandbox\.e2b\.template"):
        parse_sandbox_config(
            {
                "provider": "e2b",
                "server_url": "https://s.example.com",
                "e2b": {"template": ""},
            }
        )


def test_parse_valid_openshell_config_builds_parameterized_factory(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """
    The documented openshell YAML shape parses into a config whose
    factory constructs OpenShell launchers carrying image, env names,
    and the optional gateway cluster.
    """
    cfg = parse_sandbox_config(
        {
            "provider": "openshell",
            "server_url": "https://srv.example.com/",
            "openshell": {
                "image": "docker.io/me/omnigent-host:latest",
                "env": ["OPENAI_API_KEY", "GIT_TOKEN"],
                "cluster": "my-gateway",
                "workspace": "team-alpha",
                "node_selector": {"kata-install": "true"},
                "runtime_class": "kata-containers",
            },
        }
    )
    assert cfg is not None
    cfg = cfg.default
    assert cfg.server_url == "https://srv.example.com"
    assert cfg.token_ttl_s == OPENSHELL_MANAGED_TOKEN_TTL_S
    assert cfg.managed_launch_supported is True
    assert cfg.provider == "openshell"
    fake = FakeSandboxLauncher()
    install_fake_openshell_launcher(monkeypatch, fake)
    assert cfg.launcher_factory() is fake
    assert fake.image == "docker.io/me/omnigent-host:latest"
    assert fake.env == ["OPENAI_API_KEY", "GIT_TOKEN"]
    assert fake.cluster == "my-gateway"
    assert fake.workspace == "team-alpha"
    assert fake.node_selector == {"kata-install": "true"}
    assert fake.runtime_class == "kata-containers"


def test_parse_openshell_without_section_defaults(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """
    `provider: openshell` + `server_url` is a complete config: optional
    constructor fields reach the launcher as None so its env-var
    fallbacks / official-image default / active-gateway apply.
    """
    cfg = parse_sandbox_config({"provider": "openshell", "server_url": "https://s.example.com"})
    assert cfg is not None
    cfg = cfg.default
    fake = FakeSandboxLauncher()
    install_fake_openshell_launcher(monkeypatch, fake)
    assert cfg.launcher_factory() is fake
    assert fake.image is None
    assert fake.env is None
    assert fake.cluster is None
    assert fake.workspace is None


def test_parse_valid_kubernetes_config_builds_parameterized_factory(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """
    The documented kubernetes YAML shape parses into a config whose factory
    constructs Kubernetes launchers carrying namespace / Secret / SA / node
    selector / in-cluster / resources / pod-ready timeout, with the 7-day
    token TTL.
    """
    cfg = parse_sandbox_config(
        {
            "provider": "kubernetes",
            "server_url": "http://omnigent.omnigent.svc.cluster.local/",
            "kubernetes": {
                "image": "ghcr.io/me/omnigent-host:latest",
                "env": ["OPENAI_API_KEY", "GIT_TOKEN"],
                "namespace": "omnigent-sandboxes",
                "secret_name": "omnigent-creds",
                "service_account": "omnigent-runner",
                "node_selector": {"omnigent.ai/runner-ready": "true"},
                "runtime_class": "kata",
                "in_cluster": True,
                "resources": {
                    "requests": {"cpu": "500m", "ephemeral-storage": "2Gi"},
                    "limits": {"memory": "8Gi", "ephemeral-storage": "8Gi"},
                },
                "pod_ready_timeout_s": 300,
                "home_size_limit": "20Gi",
            },
        }
    )
    assert cfg is not None
    cfg = cfg.default
    assert cfg.server_url == "http://omnigent.omnigent.svc.cluster.local"
    assert cfg.token_ttl_s == KUBERNETES_MANAGED_TOKEN_TTL_S
    assert cfg.managed_launch_supported is True
    assert cfg.provider == "kubernetes"
    fake = FakeSandboxLauncher()
    install_fake_kubernetes_launcher(monkeypatch, fake)
    assert cfg.launcher_factory() is fake
    assert fake.image == "ghcr.io/me/omnigent-host:latest"
    assert fake.env == ["OPENAI_API_KEY", "GIT_TOKEN"]
    assert fake.namespace == "omnigent-sandboxes"
    assert fake.secret_name == "omnigent-creds"
    assert fake.service_account == "omnigent-runner"
    assert fake.node_selector == {"omnigent.ai/runner-ready": "true"}
    assert fake.runtime_class == "kata"
    assert fake.in_cluster is True
    assert fake.resources == {
        "requests": {"cpu": "500m", "ephemeral-storage": "2Gi"},
        "limits": {"memory": "8Gi", "ephemeral-storage": "8Gi"},
    }
    assert fake.pod_ready_timeout_s == 300
    assert fake.home_size_limit == "20Gi"


def test_parse_kubernetes_without_section_defaults(monkeypatch: pytest.MonkeyPatch) -> None:
    """
    `provider: kubernetes` + `server_url` is a complete config: optional fields
    reach the launcher as None so its env-var fallbacks / defaults apply.
    """
    cfg = parse_sandbox_config(
        {"provider": "kubernetes", "server_url": "http://s.svc.cluster.local"}
    )
    assert cfg is not None
    cfg = cfg.default
    fake = FakeSandboxLauncher()
    install_fake_kubernetes_launcher(monkeypatch, fake)
    assert cfg.launcher_factory() is fake
    assert fake.namespace is None
    assert fake.secret_name is None
    assert fake.in_cluster is None
    assert fake.resources is None
    assert fake.pvc_mounts is None
    assert fake.pod_ready_timeout_s is None
    # Absent, not None: a stock deployment gets a bounded HOME emptyDir.
    assert fake.home_size_limit == KUBERNETES_HOME_SIZE_LIMIT_DEFAULT == "8Gi"


def test_parse_kubernetes_home_size_limit_default_mirrors_launcher() -> None:
    """The parse-time default and the launcher's manifest default stay in step."""
    import omnigent.onboarding.sandboxes.kubernetes as k8s

    assert KUBERNETES_HOME_SIZE_LIMIT_DEFAULT == k8s._HOME_SIZE_LIMIT_DEFAULT


def test_parse_kubernetes_home_size_limit_null_is_unbounded(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """An explicit `home_size_limit: null` reaches the launcher as None (no sizeLimit)."""
    cfg = parse_sandbox_config(
        {
            "provider": "kubernetes",
            "server_url": "http://s.svc.cluster.local",
            "kubernetes": {"home_size_limit": None},
        }
    )
    assert cfg is not None
    cfg = cfg.default
    fake = FakeSandboxLauncher()
    install_fake_kubernetes_launcher(monkeypatch, fake)
    assert cfg.launcher_factory() is fake
    assert fake.home_size_limit is None


def test_parse_host_config_threads_verbatim_without_resolving_secrets(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """
    A valid host_config lands on the parsed config verbatim, and its
    ``api_key_ref: env:`` reference is NOT resolved at parse time — the
    variable names sandbox environment, not server environment, so parsing
    must succeed with the variable unset on the server.
    """
    monkeypatch.delenv("LITELLM_API_KEY", raising=False)
    monkeypatch.delenv("OMNIGENT_LITELLM_API_KEY", raising=False)
    host_config = {
        "providers": {
            "litellm": {
                "kind": "gateway",
                "default": ["pi"],
                "openai": {
                    "base_url": "http://litellm.litellm.svc.cluster.local/v1",
                    "api_key_ref": "env:LITELLM_API_KEY",
                    "wire_api": "chat",
                },
            }
        }
    }

    cfg = parse_sandbox_config(
        {"provider": "modal", "server_url": "https://s.example.com", "host_config": host_config}
    )

    assert cfg is not None
    cfg = cfg.default
    assert cfg.host_config == host_config


def test_parse_absent_host_config_is_none() -> None:
    """No host_config key → nothing forwarded, existing configs unchanged."""
    cfg = parse_sandbox_config({"provider": "modal", "server_url": "https://s.example.com"})
    assert cfg is not None
    cfg = cfg.default
    assert cfg.host_config is None


def test_parse_host_config_null_providers_fails_loud() -> None:
    """
    An explicit ``providers: null`` fails parse. Left through, the sandbox
    merge would write ``providers: null`` over any existing block and the
    harness would silently fall back to its own login — the exact
    degradation this parse exists to stop.
    """
    with pytest.raises(ValueError, match=r"sandbox\.host_config\.providers"):
        parse_sandbox_config(
            {
                "provider": "modal",
                "server_url": "https://s.example.com",
                "host_config": {"providers": None},
            }
        )


def test_parse_host_config_duplicate_default_fails_loud() -> None:
    """Duplicate defaults fail at server startup, before sandbox launch."""
    provider = {
        "kind": "gateway",
        "default": ["pi"],
        "openai": {
            "base_url": "https://gateway.example.com/v1",
            "api_key_ref": "env:GATEWAY_API_KEY",
        },
    }

    with pytest.raises(
        ValueError,
        match=r"sandbox\.host_config\.providers.*multiple providers.*'pi' family",
    ):
        parse_sandbox_config(
            {
                "provider": "modal",
                "server_url": "https://s.example.com",
                "host_config": {
                    "providers": {
                        "first": provider,
                        "second": provider,
                    }
                },
            }
        )


def test_parse_host_config_inline_api_key_fails_loud() -> None:
    """Literal provider credentials cannot ride in the managed host config."""
    with pytest.raises(ValueError, match=r"api_key_ref: env:VAR"):
        parse_sandbox_config(
            {
                "provider": "modal",
                "server_url": "https://s.example.com",
                "host_config": {
                    "providers": {
                        "openai": {
                            "kind": "key",
                            "openai": {
                                "base_url": "https://api.openai.com/v1",
                                "api_key": "sk-inline-secret",
                            },
                        }
                    }
                },
            }
        )


def test_parse_host_config_lossy_json_key_collision_fails_loud() -> None:
    """JSON key coercion cannot silently collapse distinct config entries."""
    with pytest.raises(ValueError, match=r"JSON-serializable"):
        parse_sandbox_config(
            {
                "provider": "modal",
                "server_url": "https://s.example.com",
                "host_config": {"metadata": {1: "integer", "1": "string"}},
            }
        )


@pytest.mark.parametrize(
    ("kubernetes_block", "expected_fragment"),
    [
        ({"namespace": "Bad_NS"}, "sandbox.kubernetes.namespace"),
        ({"node_selector": {"omnigent.ai/x": "Bad Value"}}, "node_selector"),
        ({"runtime_class": "Not_A_DNS_Name"}, "sandbox.kubernetes.runtime_class"),
        ({"resources": {"requests": {"cpu": "not a quantity!"}}}, "valid Kubernetes quantity"),
        ({"resources": {"requests": {"disk": "1Gi"}}}, "unknown key"),
        (
            {"resources": {"limits": {"ephemeral-storage": "eight gigs"}}},
            "valid Kubernetes quantity",
        ),
        ({"in_cluster": "yes"}, "must be a boolean"),
        # The HOME sizeLimit must be a real quantity string (or an explicit
        # null): a number or a typo would either fail the Pod's admission or
        # silently leave the emptyDir unbounded.
        ({"home_size_limit": 8}, "quantity string"),
        ({"home_size_limit": ""}, "quantity string"),
        ({"home_size_limit": "lots"}, "valid Kubernetes quantity"),
        # A misspelled section key would silently no-op (e.g. no PVCs mounted)
        # without the allowlist check.
        ({"pvc_mount": [{"claim_name": "c", "mount_path": "/mnt/x"}]}, "unknown key"),
        # The wait budget must be a real positive integer — a coerced "90" or
        # a YAML boolean would silently change how long launches may take.
        ({"pod_ready_timeout_s": 0}, "positive integer"),
        ({"pod_ready_timeout_s": "90"}, "positive integer"),
        ({"pod_ready_timeout_s": True}, "positive integer"),
    ],
)
def test_parse_kubernetes_invalid_block_fails_loud(
    kubernetes_block: dict[str, object], expected_fragment: str
) -> None:
    """An operator typo in the kubernetes block fails parse loud, not at launch."""
    with pytest.raises(ValueError, match=expected_fragment):
        parse_sandbox_config(
            {
                "provider": "kubernetes",
                "server_url": "http://s.svc.cluster.local",
                "kubernetes": kubernetes_block,
            }
        )


def test_parse_kubernetes_pvc_mounts_normalizes_and_reaches_launcher(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """pvc_mounts parse into normalized entries (read_only defaults True) on the launcher."""
    cfg = parse_sandbox_config(
        {
            "provider": "kubernetes",
            "server_url": "http://s.svc.cluster.local",
            "kubernetes": {
                "pvc_mounts": [
                    {"claim_name": "omnigent-datasets", "mount_path": "/mnt/datasets"},
                    {"claim_name": "scratch", "mount_path": "/mnt/scratch", "read_only": False},
                ]
            },
        }
    )
    assert cfg is not None
    cfg = cfg.default
    fake = FakeSandboxLauncher()
    install_fake_kubernetes_launcher(monkeypatch, fake)
    assert cfg.launcher_factory() is fake
    assert fake.pvc_mounts == [
        {"claim_name": "omnigent-datasets", "mount_path": "/mnt/datasets", "read_only": True},
        {"claim_name": "scratch", "mount_path": "/mnt/scratch", "read_only": False},
    ]


def test_parse_kubernetes_without_pvc_mounts_is_none(monkeypatch: pytest.MonkeyPatch) -> None:
    """Omitted (or empty) pvc_mounts reach the launcher as None — no volumes added."""
    cfg = parse_sandbox_config(
        {
            "provider": "kubernetes",
            "server_url": "http://s.svc.cluster.local",
            "kubernetes": {"pvc_mounts": []},
        }
    )
    assert cfg is not None
    cfg = cfg.default
    fake = FakeSandboxLauncher()
    install_fake_kubernetes_launcher(monkeypatch, fake)
    assert cfg.launcher_factory() is fake
    assert fake.pvc_mounts is None


def test_parse_valid_lambda_microvm_config_builds_parameterized_factory(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """
    The documented lambda_microvm YAML shape parses into a config whose factory
    constructs Lambda MicroVM launchers carrying region / image / version /
    execution role / env, with the lifetime-derived token TTL.
    """
    cfg = parse_sandbox_config(
        {
            "provider": "lambda_microvm",
            "server_url": "https://srv.example.com/",
            "lambda_microvm": {
                "region": "us-east-1",
                "image_identifier": "omnigent-host",
                "image_version": "1.0",
                "execution_role_arn": "arn:aws:iam::123456789012:role/omnigent-microvm-exec",
                "env": ["ANTHROPIC_API_KEY", "GIT_TOKEN"],
                "egress_network_connectors": [
                    "arn:aws:lambda:us-east-1:123456789012:network-connector:nc-abc",
                    "arn:aws:lambda:us-east-1:123456789012:network-connector:nc-def",
                ],
            },
        }
    )
    assert cfg is not None
    cfg = cfg.default
    assert cfg.server_url == "https://srv.example.com"
    assert cfg.token_ttl_s == lambda_microvm_managed_token_ttl_s()
    assert cfg.managed_launch_supported is True
    assert cfg.provider == "lambda_microvm"
    fake = FakeSandboxLauncher()
    install_fake_lambda_microvm_launcher(monkeypatch, fake)
    assert cfg.launcher_factory() is fake
    assert fake.region == "us-east-1"
    assert fake.image_identifier == "omnigent-host"
    assert fake.image_version == "1.0"
    assert fake.execution_role_arn == "arn:aws:iam::123456789012:role/omnigent-microvm-exec"
    assert fake.env == ["ANTHROPIC_API_KEY", "GIT_TOKEN"]
    assert fake.egress_network_connectors == [
        "arn:aws:lambda:us-east-1:123456789012:network-connector:nc-abc",
        "arn:aws:lambda:us-east-1:123456789012:network-connector:nc-def",
    ]


def test_parse_lambda_microvm_egress_connectors_rejects_non_list() -> None:
    """A malformed egress_network_connectors field fails parse loud."""
    with pytest.raises(ValueError, match=r"sandbox\.lambda_microvm\.egress_network_connectors"):
        parse_sandbox_config(
            {
                "provider": "lambda_microvm",
                "server_url": "https://srv.example.com",
                "lambda_microvm": {"egress_network_connectors": "not-a-list"},
            }
        )


def test_parse_lambda_microvm_without_section_defaults(monkeypatch: pytest.MonkeyPatch) -> None:
    """
    `provider: lambda_microvm` + `server_url` parses: optional fields reach the
    launcher as None so its env-var fallbacks apply (image/role required at
    launch, surfaced by the launcher's own prepare()).
    """
    cfg = parse_sandbox_config(
        {"provider": "lambda_microvm", "server_url": "https://srv.example.com"}
    )
    assert cfg is not None
    cfg = cfg.default
    assert cfg.provider == "lambda_microvm"
    fake = FakeSandboxLauncher()
    install_fake_lambda_microvm_launcher(monkeypatch, fake)
    assert cfg.launcher_factory() is fake
    assert fake.region is None
    assert fake.image_identifier is None
    assert fake.execution_role_arn is None
    assert fake.env is None


def test_parse_lambda_microvm_rejects_non_string_field() -> None:
    """A malformed lambda_microvm field fails parse loud, not at launch."""
    with pytest.raises(ValueError, match=r"sandbox\.lambda_microvm\.region"):
        parse_sandbox_config(
            {
                "provider": "lambda_microvm",
                "server_url": "https://srv.example.com",
                "lambda_microvm": {"region": 123},
            }
        )


def test_parse_lambda_microvm_rejects_unknown_key() -> None:
    """A typo in the lambda_microvm block stops startup instead of being ignored."""
    with pytest.raises(ValueError, match=r"sandbox\.lambda_microvm"):
        parse_sandbox_config(
            {
                "provider": "lambda_microvm",
                "server_url": "https://srv.example.com",
                "lambda_microvm": {"image_identifer": "omnigent-host"},
            }
        )


def test_parse_kubernetes_tolerations_normalizes_and_reaches_launcher(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """tolerations parse into normalized entries (operator defaults 'Equal') on the launcher."""
    cfg = parse_sandbox_config(
        {
            "provider": "kubernetes",
            "server_url": "http://s.svc.cluster.local",
            "kubernetes": {
                "tolerations": [
                    {
                        "key": "sei.io/node-role",
                        "value": "omnigent-sandbox",
                        "effect": "NoSchedule",
                    },
                    {"operator": "Exists", "effect": "NoExecute", "tolerationSeconds": 300},
                ]
            },
        }
    )
    assert cfg is not None
    cfg = cfg.default
    fake = FakeSandboxLauncher()
    install_fake_kubernetes_launcher(monkeypatch, fake)
    assert cfg.launcher_factory() is fake
    assert fake.tolerations == [
        {
            "key": "sei.io/node-role",
            "operator": "Equal",
            "value": "omnigent-sandbox",
            "effect": "NoSchedule",
        },
        {"operator": "Exists", "effect": "NoExecute", "tolerationSeconds": 300},
    ]


def test_parse_kubernetes_without_tolerations_is_none(monkeypatch: pytest.MonkeyPatch) -> None:
    """Omitted (or empty) tolerations reach the launcher as None — no tolerations added."""
    cfg = parse_sandbox_config(
        {
            "provider": "kubernetes",
            "server_url": "http://s.svc.cluster.local",
            "kubernetes": {"tolerations": []},
        }
    )
    assert cfg is not None
    cfg = cfg.default
    fake = FakeSandboxLauncher()
    install_fake_kubernetes_launcher(monkeypatch, fake)
    assert cfg.launcher_factory() is fake
    assert fake.tolerations is None


@pytest.mark.parametrize(
    ("tolerations", "expected_fragment"),
    [
        # Wrong container shapes.
        ("sei.io/node-role", "must be a list"),
        ([["sei.io/node-role"]], "must be a mapping"),
        ([{"bogus": "x"}], "unknown key"),
        # key/value field shape.
        ([{"key": "", "operator": "Equal"}], "key.*must be a non-empty string"),
        ([{"key": "k", "value": 123}], "value.*must be a string"),
        # key/value Kubernetes label format.
        ([{"key": "sei.io/node role", "operator": "Exists"}], "not a valid Kubernetes label key"),
        (
            [{"key": "k", "operator": "Equal", "value": "x" * 64}],
            "not a valid Kubernetes label value",
        ),
        # operator/effect given the wrong Python type outright (a config typo
        # nesting a mapping/list under a scalar field) must still fail as
        # ValueError, not escape as an unhandled TypeError from the `in`
        # membership test against an unhashable value.
        ([{"operator": {"nested": "mapping"}}], "operator.*must be one of"),
        ([{"key": "k", "effect": ["NoSchedule"]}], "effect.*must be one of"),
        # key/operator combinations Kubernetes itself would reject.
        ([{"operator": "Equal"}], "only pairs with 'Exists'"),
        ([{"key": "sei.io/x", "operator": "Maybe"}], "operator.*must be one of"),
        ([{"operator": "Exists", "value": "x"}], "not allowed with operator 'Exists'"),
        # effect / tolerationSeconds combinations.
        ([{"key": "sei.io/x", "effect": "Sometimes"}], "effect.*must be one of"),
        (
            [{"key": "sei.io/x", "effect": "NoSchedule", "tolerationSeconds": 60}],
            "only applies with effect 'NoExecute'",
        ),
        (
            [{"key": "sei.io/x", "tolerationSeconds": "60"}],
            "tolerationSeconds.*must be an integer",
        ),
    ],
)
def test_parse_kubernetes_tolerations_invalid_fails_loud(
    tolerations: object, expected_fragment: str
) -> None:
    """An operator typo in tolerations fails at parse (server startup), not at launch."""
    with pytest.raises(ValueError, match=expected_fragment):
        parse_sandbox_config(
            {
                "provider": "kubernetes",
                "server_url": "http://s.svc.cluster.local",
                "kubernetes": {"tolerations": tolerations},
            }
        )


@pytest.mark.parametrize(
    ("pvc_mounts", "expected_fragment"),
    [
        # Wrong container shapes.
        ("nfs-share", "must be a list"),
        ([["claim"]], "must be a mapping"),
        # Unknown / missing keys.
        ([{"claim_name": "c", "mount_path": "/mnt/x", "sub_path": "y"}], "unknown key"),
        ([{"mount_path": "/mnt/x"}], "claim_name"),
        ([{"claim_name": "c"}], "mount_path"),
        # Bad claim names (PVC names are DNS-1123 subdomains).
        ([{"claim_name": "Bad_Claim", "mount_path": "/mnt/x"}], "claim_name"),
        # Bad mount paths: relative, unnormalized, root, reserved.
        ([{"claim_name": "c", "mount_path": "mnt/x"}], "absolute"),
        ([{"claim_name": "c", "mount_path": "/mnt/../etc"}], "normalized"),
        ([{"claim_name": "c", "mount_path": "/mnt/x/"}], "normalized"),
        ([{"claim_name": "c", "mount_path": "/home//omnigent"}], "normalized"),
        ([{"claim_name": "c", "mount_path": "/home/./omnigent"}], "normalized"),
        # Exactly two leading slashes survive posixpath.normpath (POSIX) but
        # the kernel collapses them, so '//home/omnigent' would shadow HOME.
        ([{"claim_name": "c", "mount_path": "//home/omnigent"}], "normalized"),
        ([{"claim_name": "c", "mount_path": "//mnt/x"}], "normalized"),
        ([{"claim_name": "c", "mount_path": "/"}], "reserved"),
        ([{"claim_name": "c", "mount_path": "/home/omnigent/data"}], "reserved"),
        ([{"claim_name": "c", "mount_path": "/var/run/secrets/x"}], "reserved"),
        # Ancestors of reserved paths: a PVC at /home would mount over the
        # HOME emptyDir's /home/omnigent mountpoint (likewise /var, /var/run
        # over the Secret projections).
        ([{"claim_name": "c", "mount_path": "/home"}], "reserved"),
        ([{"claim_name": "c", "mount_path": "/var"}], "reserved"),
        ([{"claim_name": "c", "mount_path": "/var/run"}], "reserved"),
        # /var/run -> /run and /var/lock -> /run/lock on the Debian-based
        # host image: every spelling of any path under them must be
        # rejected, not just the secrets subtree.
        ([{"claim_name": "c", "mount_path": "/run"}], "reserved"),
        ([{"claim_name": "c", "mount_path": "/run/secrets"}], "reserved"),
        ([{"claim_name": "c", "mount_path": "/run/cache"}], "reserved"),
        ([{"claim_name": "c", "mount_path": "/var/run/cache"}], "reserved"),
        ([{"claim_name": "c", "mount_path": "/var/lock"}], "reserved"),
        ([{"claim_name": "c", "mount_path": "/var/lock/cache"}], "reserved"),
        ([{"claim_name": "c", "mount_path": "/tmp"}], "reserved"),
        ([{"claim_name": "c", "mount_path": "/etc"}], "reserved"),
        # /opt hosts the image's omnigent venv (/opt/venv).
        ([{"claim_name": "c", "mount_path": "/opt"}], "reserved"),
        ([{"claim_name": "c", "mount_path": "/opt/venv"}], "reserved"),
        # read_only must be a boolean, not a truthy string.
        ([{"claim_name": "c", "mount_path": "/mnt/x", "read_only": "yes"}], "boolean"),
        # Duplicates / nesting between entries.
        (
            [
                {"claim_name": "a", "mount_path": "/mnt/x"},
                {"claim_name": "b", "mount_path": "/mnt/x"},
            ],
            "duplicate",
        ),
        (
            [
                {"claim_name": "a", "mount_path": "/mnt/x"},
                {"claim_name": "b", "mount_path": "/mnt/x/sub"},
            ],
            "nested",
        ),
    ],
)
def test_parse_kubernetes_pvc_mounts_invalid_fails_loud(
    pvc_mounts: object, expected_fragment: str
) -> None:
    """An operator typo in pvc_mounts fails at parse (server startup), not at launch."""
    with pytest.raises(ValueError, match=expected_fragment):
        parse_sandbox_config(
            {
                "provider": "kubernetes",
                "server_url": "http://s.svc.cluster.local",
                "kubernetes": {"pvc_mounts": pvc_mounts},
            }
        )


@pytest.mark.parametrize(
    "mount_path", ["/home/other", "/home/omnigent-data", "/var/lib", "/runway"]
)
def test_parse_kubernetes_pvc_mounts_reserved_check_is_segment_aware(mount_path: str) -> None:
    """Siblings sharing a string prefix with a reserved path (or its parent) are allowed."""
    cfg = parse_sandbox_config(
        {
            "provider": "kubernetes",
            "server_url": "http://s.svc.cluster.local",
            "kubernetes": {"pvc_mounts": [{"claim_name": "c", "mount_path": mount_path}]},
        }
    )
    assert cfg is not None
    cfg = cfg.default


def test_parse_kubernetes_pvc_mounts_sibling_prefix_is_not_nested() -> None:
    """/mnt/data vs /mnt/database share a string prefix but are distinct mounts."""
    cfg = parse_sandbox_config(
        {
            "provider": "kubernetes",
            "server_url": "http://s.svc.cluster.local",
            "kubernetes": {
                "pvc_mounts": [
                    {"claim_name": "a", "mount_path": "/mnt/data"},
                    {"claim_name": "b", "mount_path": "/mnt/database"},
                ]
            },
        }
    )
    assert cfg is not None
    cfg = cfg.default


def test_parse_kubernetes_pvc_mounts_nesting_is_rejected_regardless_of_order() -> None:
    """The pairwise collision check catches nesting anywhere in a 3-entry list."""
    with pytest.raises(ValueError, match="nested"):
        parse_sandbox_config(
            {
                "provider": "kubernetes",
                "server_url": "http://s.svc.cluster.local",
                "kubernetes": {
                    "pvc_mounts": [
                        {"claim_name": "a", "mount_path": "/mnt/x/sub"},
                        {"claim_name": "b", "mount_path": "/mnt/y"},
                        {"claim_name": "c", "mount_path": "/mnt/x"},
                    ]
                },
            }
        )


def test_parse_kubernetes_pvc_mounts_rejects_explicit_null_read_only() -> None:
    """An explicit YAML `read_only: null` is rejected, not silently defaulted."""
    with pytest.raises(ValueError, match="boolean"):
        parse_sandbox_config(
            {
                "provider": "kubernetes",
                "server_url": "http://s.svc.cluster.local",
                "kubernetes": {
                    "pvc_mounts": [{"claim_name": "c", "mount_path": "/mnt/x", "read_only": None}]
                },
            }
        )


def test_reserved_mount_prefixes_pin_the_launcher_home_dir() -> None:
    """The mirrored HOME prefix must track the launcher's _HOME_DIR — a rename
    there without updating the reserved list would let a mount shadow HOME."""
    from omnigent.onboarding.sandboxes.kubernetes import _HOME_DIR
    from omnigent.server.managed_hosts import _KUBERNETES_RESERVED_MOUNT_PREFIXES

    assert _HOME_DIR in _KUBERNETES_RESERVED_MOUNT_PREFIXES


def test_parse_kubernetes_pvc_mounts_allows_same_claim_at_two_paths() -> None:
    """One claim may be mounted at two paths (e.g. RO datasets + RW scratch subtrees)."""
    cfg = parse_sandbox_config(
        {
            "provider": "kubernetes",
            "server_url": "http://s.svc.cluster.local",
            "kubernetes": {
                "pvc_mounts": [
                    {"claim_name": "shared", "mount_path": "/mnt/a"},
                    {"claim_name": "shared", "mount_path": "/mnt/b", "read_only": False},
                ]
            },
        }
    )
    assert cfg is not None
    cfg = cfg.default


def test_parse_kubernetes_secret_mounts_normalizes_and_reaches_launcher(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """secret_mounts parse into normalized {secret_name, mount_path} on the launcher."""
    cfg = parse_sandbox_config(
        {
            "provider": "kubernetes",
            "server_url": "http://s.svc.cluster.local",
            "kubernetes": {
                "secret_mounts": [
                    {"secret_name": "git-token", "mount_path": "/mnt/secrets/git"},
                    {"secret_name": "npm-token", "mount_path": "/mnt/secrets/npm"},
                ]
            },
        }
    )
    assert cfg is not None
    cfg = cfg.default
    fake = FakeSandboxLauncher()
    install_fake_kubernetes_launcher(monkeypatch, fake)
    assert cfg.launcher_factory() is fake
    assert fake.secret_mounts == [
        {"secret_name": "git-token", "mount_path": "/mnt/secrets/git"},
        {"secret_name": "npm-token", "mount_path": "/mnt/secrets/npm"},
    ]


def test_parse_kubernetes_without_secret_mounts_is_none(monkeypatch: pytest.MonkeyPatch) -> None:
    """Omitted (or empty) secret_mounts reach the launcher as None — no volumes added."""
    cfg = parse_sandbox_config(
        {
            "provider": "kubernetes",
            "server_url": "http://s.svc.cluster.local",
            "kubernetes": {"secret_mounts": []},
        }
    )
    assert cfg is not None
    cfg = cfg.default
    fake = FakeSandboxLauncher()
    install_fake_kubernetes_launcher(monkeypatch, fake)
    assert cfg.launcher_factory() is fake
    assert fake.secret_mounts is None


@pytest.mark.parametrize(
    ("secret_mounts", "expected_fragment"),
    [
        # Wrong container shapes.
        ("git-token", "must be a list"),
        ([["git-token"]], "must be a mapping"),
        # Unknown / missing keys. read_only is NOT a secret_mounts key (a Secret
        # volume is read-only by nature), so it reads as an unknown key.
        ([{"secret_name": "s", "mount_path": "/mnt/x", "read_only": True}], "unknown key"),
        ([{"secret_name": "s", "mount_path": "/mnt/x", "default_mode": 292}], "unknown key"),
        ([{"mount_path": "/mnt/x"}], "secret_name"),
        ([{"secret_name": "s"}], "mount_path"),
        # Bad Secret names (Secret names are DNS-1123 subdomains).
        ([{"secret_name": "Bad_Secret", "mount_path": "/mnt/x"}], "secret_name"),
        # Bad mount paths: relative, unnormalized, doubled-slash, root, reserved.
        ([{"secret_name": "s", "mount_path": "mnt/x"}], "absolute"),
        ([{"secret_name": "s", "mount_path": "/mnt/../etc"}], "normalized"),
        ([{"secret_name": "s", "mount_path": "/mnt/x/"}], "normalized"),
        ([{"secret_name": "s", "mount_path": "//mnt/x"}], "normalized"),
        ([{"secret_name": "s", "mount_path": "/"}], "reserved"),
        ([{"secret_name": "s", "mount_path": "/home/omnigent/data"}], "reserved"),
        ([{"secret_name": "s", "mount_path": "/var/run/secrets/x"}], "reserved"),
        # Ancestors of reserved paths would mount over HOME / the Secret projections.
        ([{"secret_name": "s", "mount_path": "/home"}], "reserved"),
        ([{"secret_name": "s", "mount_path": "/var/run"}], "reserved"),
        ([{"secret_name": "s", "mount_path": "/etc"}], "reserved"),
        # Duplicates / nesting between entries.
        (
            [
                {"secret_name": "a", "mount_path": "/mnt/x"},
                {"secret_name": "b", "mount_path": "/mnt/x"},
            ],
            "duplicate",
        ),
        (
            [
                {"secret_name": "a", "mount_path": "/mnt/x"},
                {"secret_name": "b", "mount_path": "/mnt/x/sub"},
            ],
            "nested",
        ),
    ],
)
def test_parse_kubernetes_secret_mounts_invalid_fails_loud(
    secret_mounts: object, expected_fragment: str
) -> None:
    """An operator typo in secret_mounts fails at parse (server startup), not at launch."""
    with pytest.raises(ValueError, match=expected_fragment):
        parse_sandbox_config(
            {
                "provider": "kubernetes",
                "server_url": "http://s.svc.cluster.local",
                "kubernetes": {"secret_mounts": secret_mounts},
            }
        )


@pytest.mark.parametrize("mount_path", ["/home/other", "/var/lib", "/runway", "/mnt/secrets"])
def test_parse_kubernetes_secret_mounts_reserved_check_is_segment_aware(mount_path: str) -> None:
    """Siblings sharing a string prefix with a reserved path (or its parent) are allowed."""
    cfg = parse_sandbox_config(
        {
            "provider": "kubernetes",
            "server_url": "http://s.svc.cluster.local",
            "kubernetes": {"secret_mounts": [{"secret_name": "s", "mount_path": mount_path}]},
        }
    )
    assert cfg is not None
    cfg = cfg.default


@pytest.mark.parametrize(
    ("secret_path", "expected_fragment"),
    [("/mnt/data", "same mount_path"), ("/mnt/data/token", "nested")],
)
def test_parse_kubernetes_rejects_pvc_and_secret_mount_overlap(
    secret_path: str, expected_fragment: str
) -> None:
    """A secret_mounts path equal to or nested under a pvc_mounts path fails loud."""
    with pytest.raises(ValueError, match=expected_fragment):
        parse_sandbox_config(
            {
                "provider": "kubernetes",
                "server_url": "http://s.svc.cluster.local",
                "kubernetes": {
                    "pvc_mounts": [{"claim_name": "c", "mount_path": "/mnt/data"}],
                    "secret_mounts": [{"secret_name": "s", "mount_path": secret_path}],
                },
            }
        )


def test_parse_kubernetes_pvc_and_secret_mounts_coexist_at_distinct_paths(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Non-overlapping PVC and Secret mounts both reach the launcher."""
    cfg = parse_sandbox_config(
        {
            "provider": "kubernetes",
            "server_url": "http://s.svc.cluster.local",
            "kubernetes": {
                "pvc_mounts": [{"claim_name": "datasets", "mount_path": "/mnt/datasets"}],
                "secret_mounts": [{"secret_name": "git-token", "mount_path": "/mnt/secrets/git"}],
            },
        }
    )
    assert cfg is not None
    cfg = cfg.default
    fake = FakeSandboxLauncher()
    install_fake_kubernetes_launcher(monkeypatch, fake)
    assert cfg.launcher_factory() is fake
    assert fake.pvc_mounts == [
        {"claim_name": "datasets", "mount_path": "/mnt/datasets", "read_only": True}
    ]
    assert fake.secret_mounts == [{"secret_name": "git-token", "mount_path": "/mnt/secrets/git"}]


def test_parse_kubernetes_secret_mounts_sibling_prefix_is_not_nested() -> None:
    """/mnt/data vs /mnt/database share a string prefix but are distinct mounts."""
    cfg = parse_sandbox_config(
        {
            "provider": "kubernetes",
            "server_url": "http://s.svc.cluster.local",
            "kubernetes": {
                "secret_mounts": [
                    {"secret_name": "a", "mount_path": "/mnt/data"},
                    {"secret_name": "b", "mount_path": "/mnt/database"},
                ]
            },
        }
    )
    assert cfg is not None
    cfg = cfg.default


def test_parse_kubernetes_secret_mounts_nesting_is_rejected_regardless_of_order() -> None:
    """The pairwise collision check catches nesting anywhere in a 3-entry list."""
    with pytest.raises(ValueError, match="nested"):
        parse_sandbox_config(
            {
                "provider": "kubernetes",
                "server_url": "http://s.svc.cluster.local",
                "kubernetes": {
                    "secret_mounts": [
                        {"secret_name": "a", "mount_path": "/mnt/x/sub"},
                        {"secret_name": "b", "mount_path": "/mnt/y"},
                        {"secret_name": "c", "mount_path": "/mnt/x"},
                    ]
                },
            }
        )


def test_parse_kubernetes_secret_mounts_allows_same_secret_at_two_paths() -> None:
    """One Secret may be projected at two distinct paths."""
    cfg = parse_sandbox_config(
        {
            "provider": "kubernetes",
            "server_url": "http://s.svc.cluster.local",
            "kubernetes": {
                "secret_mounts": [
                    {"secret_name": "shared", "mount_path": "/mnt/a"},
                    {"secret_name": "shared", "mount_path": "/mnt/b"},
                ]
            },
        }
    )
    assert cfg is not None
    cfg = cfg.default


def test_parse_valid_microsandbox_config_builds_parameterized_factory(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """
    The documented microsandbox YAML shape parses into a config whose
    factory constructs microsandbox launchers carrying image, env names,
    sizing, idle-drain, and network mode.
    """
    cfg = parse_sandbox_config(
        {
            "provider": "microsandbox",
            "server_url": "http://host.microsandbox.internal:8799/",
            "microsandbox": {
                "image": "docker.io/me/omnigent-host:latest",
                "env": ["OPENAI_API_KEY", "GIT_TOKEN"],
                "cpus": 4,
                "memory_mib": 8192,
                "idle_timeout_s": 0,
                "network": "all",
                "host_ports": [8317, 8799],
            },
        }
    )
    assert cfg is not None
    cfg = cfg.default
    assert cfg.server_url == "http://host.microsandbox.internal:8799"
    assert cfg.token_ttl_s == MICROSANDBOX_MANAGED_TOKEN_TTL_S
    assert cfg.managed_launch_supported is True
    assert cfg.provider == "microsandbox"
    fake = FakeSandboxLauncher()
    install_fake_microsandbox_launcher(monkeypatch, fake)
    assert cfg.launcher_factory() is fake
    assert fake.image == "docker.io/me/omnigent-host:latest"
    assert fake.env == ["OPENAI_API_KEY", "GIT_TOKEN"]
    assert fake.cpus == 4
    assert fake.memory_mib == 8192
    assert fake.idle_timeout_s == 0
    assert fake.network == "all"
    # server_url port always leads; configured extras follow, de-duplicated.
    assert fake.host_ports == [8799, 8317]


def test_parse_microsandbox_without_section_defaults(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """
    `provider: microsandbox` + `server_url` is a complete config: optional
    constructor fields reach the launcher as None so its defaults (official
    image, 2 vCPU / 4 GiB, 24h idle drain, "host" network) apply.
    """
    cfg = parse_sandbox_config(
        {"provider": "microsandbox", "server_url": "http://host.microsandbox.internal:8799"}
    )
    assert cfg is not None
    cfg = cfg.default
    fake = FakeSandboxLauncher()
    install_fake_microsandbox_launcher(monkeypatch, fake)
    assert cfg.launcher_factory() is fake
    assert fake.image is None
    assert fake.env is None
    assert fake.cpus is None
    assert fake.memory_mib is None
    assert fake.idle_timeout_s is None
    assert fake.network is None
    # Managed VMs run untrusted code on the server's machine, so even the
    # no-section default scopes guest-to-host access to the dial-back port.
    assert fake.host_ports == [8799]


def test_parse_microsandbox_public_server_does_not_open_host_port(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A public server URL needs no corresponding host-machine rule."""
    cfg = parse_sandbox_config(
        {"provider": "microsandbox", "server_url": "https://omnigent.example.com"}
    )
    assert cfg is not None
    cfg = cfg.default
    fake = FakeSandboxLauncher()
    install_fake_microsandbox_launcher(monkeypatch, fake)
    assert cfg.launcher_factory() is fake
    assert fake.host_ports == []


def test_parse_microsandbox_public_server_keeps_explicit_host_ports(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Operators can still expose named host-local services explicitly."""
    cfg = parse_sandbox_config(
        {
            "provider": "microsandbox",
            "server_url": "https://omnigent.example.com",
            "microsandbox": {"host_ports": [8317]},
        }
    )
    assert cfg is not None
    fake = FakeSandboxLauncher()
    install_fake_microsandbox_launcher(monkeypatch, fake)
    assert cfg.default.launcher_factory() is fake
    assert fake.host_ports == [8317]


@pytest.mark.parametrize(
    ("raw", "expected_fragment"),
    [
        # Non-mapping section.
        ("modal", "must be a mapping"),
        # Unknown / missing provider.
        ({"provider": "bogus", "server_url": "https://s"}, "sandbox.provider"),
        ({"server_url": "https://s"}, "sandbox.provider"),
        # Missing / empty server_url.
        ({"provider": "modal", "modal": {"image": "x"}}, "server_url"),
        ({"provider": "modal", "server_url": "  ", "modal": {"image": "x"}}, "server_url"),
        # modal section present but malformed.
        ({"provider": "modal", "server_url": "https://s", "modal": "x"}, "sandbox.modal"),
        (
            {"provider": "modal", "server_url": "https://s", "modal": {"image": "  "}},
            "sandbox.modal.image",
        ),
        # daytona section present but malformed.
        ({"provider": "daytona", "server_url": "https://s", "daytona": "x"}, "sandbox.daytona"),
        (
            {"provider": "daytona", "server_url": "https://s", "daytona": {"snapshot": " "}},
            "sandbox.daytona.snapshot",
        ),
        (
            {"provider": "daytona", "server_url": "https://s", "daytona": {"image": "  "}},
            "sandbox.daytona.image",
        ),
        (
            {"provider": "daytona", "server_url": "https://s", "daytona": {"env": "OPENAI"}},
            "sandbox.daytona.env",
        ),
        (
            {"provider": "daytona", "server_url": "https://s", "daytona": {"env": ["", "X"]}},
            "sandbox.daytona.env",
        ),
        (
            {"provider": "daytona", "server_url": "https://s", "daytona": {"memory": 0}},
            "sandbox.daytona.memory",
        ),
        (
            {"provider": "daytona", "server_url": "https://s", "daytona": {"cpu": "4"}},
            "sandbox.daytona.cpu",
        ),
        (
            {
                "provider": "daytona",
                "server_url": "https://s",
                "daytona": {"auto_delete_interval": -1},
            },
            "sandbox.daytona.auto_delete_interval",
        ),
        (
            {"provider": "daytona", "server_url": "https://s", "daytona": {"secrets": ["X"]}},
            "sandbox.daytona.secrets",
        ),
        # A typo would otherwise be ignored and silently keep the default size.
        (
            {"provider": "daytona", "server_url": "https://s", "daytona": {"momory": 8}},
            "sandbox.daytona",
        ),
        # blaxel section present but malformed.
        ({"provider": "blaxel", "server_url": "https://s", "blaxel": "x"}, "sandbox.blaxel"),
        (
            {"provider": "blaxel", "server_url": "https://s", "blaxel": {"image": " "}},
            "OMNIGENT_BLAXEL_HOST_IMAGE",
        ),
        (
            {"provider": "blaxel", "server_url": "https://s", "blaxel": {"memory_mb": 0}},
            "sandbox.blaxel.memory_mb",
        ),
        (
            {"provider": "blaxel", "server_url": "https://s", "blaxel": {"region": " "}},
            "sandbox.blaxel.region",
        ),
        (
            {"provider": "blaxel", "server_url": "https://s", "blaxel": {"timeout": 10}},
            "unknown key",
        ),
        # boxlite section present but malformed.
        ({"provider": "boxlite", "server_url": "https://s", "boxlite": "x"}, "sandbox.boxlite"),
        (
            {"provider": "boxlite", "server_url": "https://s", "boxlite": {"image": "  "}},
            "sandbox.boxlite.image",
        ),
        (
            {"provider": "boxlite", "server_url": "https://s", "boxlite": {"env": "OPENAI"}},
            "sandbox.boxlite.env",
        ),
        # boxlite mode blocks (local / cloud are mutually exclusive).
        (
            {
                "provider": "boxlite",
                "server_url": "https://s",
                "boxlite": {"local": {}, "cloud": {"endpoint": "https://b"}},
            },
            "mutually exclusive",
        ),
        (
            {"provider": "boxlite", "server_url": "https://s", "boxlite": {"cloud": "x"}},
            "sandbox.boxlite.cloud",
        ),
        (
            {
                "provider": "boxlite",
                "server_url": "https://s",
                "boxlite": {"cloud": {"endpoint": "  "}},
            },
            "sandbox.boxlite.cloud.endpoint",
        ),
        (
            {"provider": "boxlite", "server_url": "https://s", "boxlite": {"local": "x"}},
            "sandbox.boxlite.local",
        ),
        # A bare `cloud:` / `local:` YAML key (value None) is malformed — it must
        # be rejected, not silently fall through to LOCAL mode (a `cloud:` typo
        # would otherwise run locally with no diagnostic).
        (
            {"provider": "boxlite", "server_url": "https://s", "boxlite": {"cloud": None}},
            "sandbox.boxlite.cloud",
        ),
        (
            {"provider": "boxlite", "server_url": "https://s", "boxlite": {"local": None}},
            "sandbox.boxlite.local",
        ),
        (
            {
                "provider": "boxlite",
                "server_url": "https://s",
                "boxlite": {"local": {"home_dir": "  "}},
            },
            "sandbox.boxlite.local.home_dir",
        ),
        (
            {
                "provider": "boxlite",
                "server_url": "https://s",
                "boxlite": {"local": {"registry": "x"}},
            },
            "sandbox.boxlite.local.registry",
        ),
        (
            {
                "provider": "boxlite",
                "server_url": "https://s",
                "boxlite": {"local": {"registry": {"transport": "https"}}},
            },
            "sandbox.boxlite.local.registry.host",
        ),
        # M3: bearer token + basic auth both set (boxlite silently drops basic).
        (
            {
                "provider": "boxlite",
                "server_url": "https://s",
                "boxlite": {
                    "local": {
                        "registry": {"host": "ghcr.io", "token_env": "T", "password_env": "P"}
                    }
                },
            },
            "mutually exclusive",
        ),
        # M4: misplaced / unknown keys are rejected, not silently ignored.
        (
            {
                "provider": "boxlite",
                "server_url": "https://s",
                "boxlite": {"endpoint": "https://b"},
            },
            "unknown key",
        ),
        (
            {"provider": "boxlite", "server_url": "https://s", "boxlite": {"bogus": 1}},
            "unknown key",
        ),
        (
            {
                "provider": "boxlite",
                "server_url": "https://s",
                "boxlite": {"cloud": {"endpoint": "https://b", "bogus": 1}},
            },
            "unknown key",
        ),
        (
            {
                "provider": "boxlite",
                "server_url": "https://s",
                "boxlite": {"local": {"registry": {"host": "ghcr.io", "passwrod_env": "P"}}},
            },
            "unknown key",
        ),
        # islo section present but malformed.
        ({"provider": "islo", "server_url": "https://s", "islo": "x"}, "sandbox.islo"),
        (
            {"provider": "islo", "server_url": "https://s", "islo": {"image": "  "}},
            "sandbox.islo.image",
        ),
        (
            {"provider": "islo", "server_url": "https://s", "islo": {"env": "OPENAI"}},
            "sandbox.islo.env",
        ),
        (
            {"provider": "islo", "server_url": "https://s", "islo": {"env": ["", "X"]}},
            "sandbox.islo.env",
        ),
        (
            {"provider": "islo", "server_url": "https://s", "islo": {"base_url": "  "}},
            "sandbox.islo.base_url",
        ),
        (
            {"provider": "islo", "server_url": "https://s", "islo": {"vcpus": 0}},
            "sandbox.islo.vcpus",
        ),
        (
            {"provider": "islo", "server_url": "https://s", "islo": {"memory_mb": "large"}},
            "sandbox.islo.memory_mb",
        ),
        (
            {"provider": "islo", "server_url": "https://s", "islo": {"idle_pause_after_s": 0}},
            "sandbox.islo.idle_pause_after_s",
        ),
        (
            {
                "provider": "islo",
                "server_url": "https://s",
                "islo": {"idle_pause_after_s": "900"},
            },
            "sandbox.islo.idle_pause_after_s",
        ),
        # microsandbox section present but malformed.
        (
            {"provider": "microsandbox", "server_url": "https://s", "microsandbox": "x"},
            "sandbox.microsandbox",
        ),
        (
            {
                "provider": "microsandbox",
                "server_url": "https://s",
                "microsandbox": {"image": "  "},
            },
            "sandbox.microsandbox.image",
        ),
        (
            {
                "provider": "microsandbox",
                "server_url": "https://s",
                "microsandbox": {"env": ["", "X"]},
            },
            "sandbox.microsandbox.env",
        ),
        (
            {
                "provider": "microsandbox",
                "server_url": "https://s",
                "microsandbox": {"cpus": 0},
            },
            "sandbox.microsandbox.cpus",
        ),
        (
            {
                "provider": "microsandbox",
                "server_url": "https://s",
                "microsandbox": {"memory_mib": "large"},
            },
            "sandbox.microsandbox.memory_mib",
        ),
        (
            {
                "provider": "microsandbox",
                "server_url": "https://s",
                "microsandbox": {"idle_timeout_s": -1},
            },
            "sandbox.microsandbox.idle_timeout_s",
        ),
        (
            {
                "provider": "microsandbox",
                "server_url": "https://s",
                "microsandbox": {"network": "lan"},
            },
            "sandbox.microsandbox.network",
        ),
        (
            {
                "provider": "microsandbox",
                "server_url": "https://s",
                "microsandbox": {"memory_gib": 4},
            },
            "unknown key",
        ),
        (
            {
                "provider": "microsandbox",
                "server_url": "https://s",
                "microsandbox": {"host_ports": [8317, "8080"]},
            },
            "sandbox.microsandbox.host_ports",
        ),
        (
            {
                "provider": "microsandbox",
                "server_url": "https://s",
                "microsandbox": {"host_ports": [0]},
            },
            "sandbox.microsandbox.host_ports",
        ),
        # An explicit :0 port cannot become a host allow-rule.
        (
            {"provider": "microsandbox", "server_url": "https://s:0"},
            "non-zero port",
        ),
        # openshell section present but malformed.
        (
            {"provider": "openshell", "server_url": "https://s", "openshell": "x"},
            "sandbox.openshell",
        ),
        (
            {"provider": "openshell", "server_url": "https://s", "openshell": {"image": "  "}},
            "sandbox.openshell.image",
        ),
        (
            {"provider": "openshell", "server_url": "https://s", "openshell": {"env": ["", "X"]}},
            "sandbox.openshell.env",
        ),
        (
            {"provider": "openshell", "server_url": "https://s", "openshell": {"cluster": "  "}},
            "sandbox.openshell.cluster",
        ),
        # host_config present but malformed (provider-agnostic top-level key).
        (
            {"provider": "modal", "server_url": "https://s", "host_config": "providers: {}"},
            "sandbox.host_config",
        ),
        (
            {"provider": "modal", "server_url": "https://s", "host_config": {"providers": "x"}},
            "sandbox.host_config.providers",
        ),
        # An invalid provider entry (bad kind) is caught by the same parser
        # omnigent itself uses — inside the sandbox this would degrade
        # silently, so parse time is the only loud failure point.
        (
            {
                "provider": "modal",
                "server_url": "https://s",
                "host_config": {"providers": {"litellm": {"kind": "bogus"}}},
            },
            "sandbox.host_config.providers",
        ),
        # yaml.safe_load turns an unquoted date into datetime.date, which the
        # per-launch json.dumps cannot take — must fail startup, not launches.
        (
            {
                "provider": "modal",
                "server_url": "https://s",
                "host_config": {"last_rotated": datetime.date(2024, 1, 1)},
            },
            "JSON-serializable",
        ),
    ],
)
def test_parse_invalid_config_fails_loud(raw: object, expected_fragment: str) -> None:
    """
    Malformed config raises with the offending key named — this is
    what stops server startup on an operator typo instead of 502-ing
    the first managed session.
    """
    with pytest.raises(ValueError, match="") as exc:
        parse_sandbox_config(raw)
    assert expected_fragment in str(exc.value)


# ── parse_repo_workspace ────────────────────────────────────


@pytest.mark.parametrize(
    ("workspace", "expected"),
    [
        # Plain https URL — default branch, name from the last segment.
        (
            "https://github.com/org/repo",
            RepoWorkspace(url="https://github.com/org/repo", branch=None, repo_name="repo"),
        ),
        # `.git` suffix stripped from the directory name, kept in the URL.
        (
            "https://github.com/org/repo.git#release-1.2",
            RepoWorkspace(
                url="https://github.com/org/repo.git",
                branch="release-1.2",
                repo_name="repo",
            ),
        ),
        # scp-style ssh form.
        (
            "git@github.com:org/repo.git",
            RepoWorkspace(url="git@github.com:org/repo.git", branch=None, repo_name="repo"),
        ),
        # Branches with slashes are legal git refs.
        (
            "https://github.com/org/repo#feature/x",
            RepoWorkspace(url="https://github.com/org/repo", branch="feature/x", repo_name="repo"),
        ),
    ],
)
def test_parse_repo_workspace_accepts_url_forms(workspace: str, expected: RepoWorkspace) -> None:
    """
    The documented ``<repo>[#<branch>]`` grammar parses into the
    validated spec the clone step consumes — URL, pinned branch, and
    the clone directory name all come from here, so a wrong field
    means a wrong `git clone` invocation.
    """
    assert parse_repo_workspace(workspace) == expected


@pytest.mark.parametrize(
    ("workspace", "expected_fragment"),
    [
        # Absolute paths are the EXTERNAL form — a path points at
        # nothing in a sandbox that doesn't exist yet.
        ("/tmp/w", "not a supported repository URL"),
        # Bare org/repo shorthand is UI-side sugar, never API surface.
        ("org/repo", "not a supported repository URL"),
        # No repo path at all.
        ("https://github.com", "not a usable https repository URL"),
        ("git@github.com", "not a usable ssh repository URL"),
        # Commit SHAs would land the agent on a detached HEAD.
        ("https://github.com/org/repo#" + "a" * 40, "not a commit SHA"),
        # Empty / malformed branch fragments.
        ("https://github.com/org/repo#", "must name a branch"),
        ("https://github.com/org/repo#-flag", "not a valid git branch name"),
        ("https://github.com/org/repo#a..b", "not a valid git branch name"),
        # A second '#' means the branch itself contains '#' —
        # unsupported in the fragment form.
        ("https://github.com/org/repo#a#b", "not a valid git branch name"),
        ("https://github.com/org/repo#a b", "must not contain whitespace"),
        # Embedded credentials would be persisted verbatim in a label + Pod spec —
        # rejected in the https AND the ssh (scp-form) branch.
        ("https://user:token@github.com/org/repo", "must not embed credentials"),
        ("git@x-access-token:tok@github.com:org/repo.git", "must not embed credentials"),
    ],
)
def test_parse_repo_workspace_rejects_malformed(workspace: str, expected_fragment: str) -> None:
    """
    Malformed workspaces fail loud at parse time with the offense
    named — this is what turns into the create's 422 instead of a
    mid-provision clone error inside a half-launched sandbox.
    """
    with pytest.raises(ValueError, match="") as exc:
        parse_repo_workspace(workspace)
    assert expected_fragment in str(exc.value)


@pytest.mark.parametrize(
    ("repository", "expected_url", "expected_branch"),
    [
        (
            {"url": " https://git.example.com/team/app.git ", "branch": " main "},
            "https://git.example.com/team/app.git",
            "main",
        ),
        (
            {"url": "https://git.example.com/team/app.git"},
            "https://git.example.com/team/app.git",
            None,
        ),
        (
            {"url": "git@git.example.com:team/app.git", "branch": "  "},
            "git@git.example.com:team/app.git",
            None,
        ),
    ],
)
def test_parse_project_repository_accepts_url_and_optional_branch(
    repository: dict[str, object], expected_url: str, expected_branch: str | None
) -> None:
    """A saved repository is trimmed and split into its URL and branch."""
    parsed = parse_project_repository(repository)
    assert (parsed.url, parsed.branch) == (expected_url, expected_branch)


@pytest.mark.parametrize(
    "repository",
    [
        "https://git.example.com/team/app.git",
        ["https://git.example.com/team/app.git"],
        {"branch": "main"},
        {"url": "https://git.example.com/team/app.git", "depth": 1},
        {"url": 3},
        {"url": "https://git.example.com/team/app.git", "branch": 7},
        {"url": "https://git.example.com/team/app.git#main"},
        {"url": "https://git.example.com/team/app.git", "branch": "-upload-pack=x"},
        {"url": "org/repo"},
    ],
)
def test_parse_project_repository_rejects_malformed_values(repository: object) -> None:
    """Anything other than an object with a valid URL and optional branch is refused."""
    with pytest.raises(ValueError):
        parse_project_repository(repository)


@pytest.mark.parametrize(
    "workspace",
    [
        "https://x-access-token:s3cr3t@github.com/org/repo",
        # No path → trips the shape guard; the secret must still not be echoed
        # (the credential check runs before any URL-echoing error).
        "https://user:s3cr3t@github.com",
        "git@x-access-token:s3cr3t@github.com:org/repo.git",
        # Unrecognised schemes take the generic branch, which must not echo either.
        "HTTPS://user:s3cr3t@github.com/org/repo",
        "ftp://user:s3cr3t@github.com/org/repo",
    ],
)
def test_credential_rejection_does_not_echo_the_token(workspace: str) -> None:
    """The credential-URL error must not include the URL — that carries the secret."""
    with pytest.raises(ValueError) as exc:
        parse_repo_workspace(workspace)
    assert "s3cr3t" not in str(exc.value)


def test_managed_repo_labels_round_trip() -> None:
    """Per-repo labels avoid the 256-char single-label cap and read back in order.

    A bare space-joined key rides along as a rollback compat shim (it fits here),
    but the indexed labels are what the current reader uses.
    """
    workspaces = ["https://github.com/org/api#main", "https://github.com/org/web"]
    labels = managed_repo_labels(workspaces)
    assert labels == {
        "omnigent.sandbox.repo.0": "https://github.com/org/api#main",
        "omnigent.sandbox.repo.1": "https://github.com/org/web",
        # Legacy bare key for a rolled-back/older reader (written only when it fits).
        "omnigent.sandbox.repo": "https://github.com/org/api#main https://github.com/org/web",
    }
    assert read_managed_repo_workspaces(labels) == workspaces
    assert managed_repo_labels([]) == {}


def test_managed_repo_labels_omit_bare_key_when_over_cap() -> None:
    """The compat bare key is skipped (never truncated) when the joined value
    would exceed the label-value cap; the indexed labels still carry every repo."""
    # Enough long URLs that the space-joined value exceeds 256 chars.
    workspaces = [f"https://github.com/some-long-org-name/repository-number-{i}" for i in range(6)]
    labels = managed_repo_labels(workspaces)
    assert "omnigent.sandbox.repo" not in labels  # no truncated bare value stored
    assert read_managed_repo_workspaces(labels) == workspaces  # indexed labels intact


def test_read_managed_repo_workspaces_orders_numerically_and_falls_back() -> None:
    """Indices order numerically (not lexically), and the legacy single label still reads."""
    # .10 must sort after .2, not before it (lexical order would break past 9).
    many = {f"omnigent.sandbox.repo.{i}": f"https://github.com/o/r{i}" for i in range(11)}
    assert read_managed_repo_workspaces(many)[-1] == "https://github.com/o/r10"
    # Legacy single space-joined label (pre-per-repo storage) still round-trips.
    legacy = {"omnigent.sandbox.repo": "https://github.com/o/a https://github.com/o/b"}
    assert read_managed_repo_workspaces(legacy) == [
        "https://github.com/o/a",
        "https://github.com/o/b",
    ]
    assert read_managed_repo_workspaces({}) == []


def test_provider_ui_capabilities_reports_multi_repo_per_provider() -> None:
    """The /v1/info map reflects each launchable provider's declared multi_repo,
    keyed by provider name; a provider declaring nothing stays off."""

    class _MultiRepoFake(FakeSandboxLauncher):
        @property
        def capabilities(self) -> Any:
            return replace(super().capabilities, multi_repo=True)

    single = FakeSandboxLauncher()  # exec-model default → multi_repo False
    multi = _MultiRepoFake()
    deployment = ManagedSandboxDeployment(
        configs=(
            ManagedSandboxConfig(
                server_url="https://s",
                provider="single",
                token_ttl_s=3600,
                launcher_factory=lambda: single,
            ),
            ManagedSandboxConfig(
                server_url="https://s",
                provider="multi",
                token_ttl_s=3600,
                launcher_factory=lambda: multi,
            ),
        )
    )
    assert deployment.provider_ui_capabilities() == {
        "single": {"multi_repo": False, "accepts_session_move": True},
        "multi": {"multi_repo": True, "accepts_session_move": True},
    }


class _NoticeLauncher(FakeSandboxLauncher):
    """A provider whose unattended runs need the owner to keep a credential fresh."""

    automation_notice = "Keep your laptop's credentials fresh."


def test_provider_automation_notices_list_only_launchable_providers_that_set_one() -> None:
    """A launchable provider's automation notice reaches /v1/info for the automation
    form; a provider without one, or one that can't launch, is absent."""

    def unlaunchable_factory() -> _NoticeLauncher:
        raise AssertionError("a provider that can't launch must not be instantiated")

    deployment = ManagedSandboxDeployment(
        configs=(
            *(
                ManagedSandboxConfig(
                    server_url="https://s",
                    provider=provider,
                    token_ttl_s=3600,
                    launcher_factory=factory,
                )
                for provider, factory in (
                    ("noted", _NoticeLauncher),
                    ("plain", FakeSandboxLauncher),
                )
            ),
            ManagedSandboxConfig(
                server_url="https://s",
                provider="unlaunchable",
                token_ttl_s=3600,
                launcher_factory=unlaunchable_factory,
                managed_launch_supported=False,
            ),
        )
    )

    assert deployment.provider_automation_notices() == {
        "noted": "Keep your laptop's credentials fresh."
    }


def test_provider_ui_capabilities_report_which_providers_take_a_moved_session() -> None:
    """A provider that manages sandbox profiles is reported as no destination for
    a move, which the move route refuses, whether profile discovery is on or not."""
    deployment = ManagedSandboxDeployment(
        configs=tuple(
            ManagedSandboxConfig(
                server_url="https://s",
                provider=provider,
                token_ttl_s=3600,
                launcher_factory=FakeSandboxLauncher,
                manages_profiles=manages_profiles,
            )
            for provider, manages_profiles in (("plain", False), ("profiled", True))
        )
    )

    capabilities = deployment.provider_ui_capabilities()

    assert capabilities["plain"]["accepts_session_move"] is True
    assert capabilities["profiled"]["accepts_session_move"] is False


def test_provider_ui_capabilities_enable_inference_only_on_configured_target() -> None:
    launcher = FakeSandboxLauncher()
    profile = {
        "providers": {"gateway": {"kind": "gateway"}},
        "inference": {"harnesses": {"pi-native": {"provider": "gateway"}}},
    }
    deployment = ManagedSandboxDeployment(
        configs=tuple(
            ManagedSandboxConfig(
                server_url="https://s",
                provider=provider,
                token_ttl_s=3600,
                launcher_factory=lambda: launcher,
                host_config=config,
            )
            for provider, config in (
                ("kubernetes", None),
                ("modal", {"inference": {"harnesses": {}}}),
                ("agent_sandbox", profile),
            )
        )
    )
    assert deployment.provider_ui_capabilities() == {
        "kubernetes": {"multi_repo": False, "accepts_session_move": True},
        "modal": {"multi_repo": False, "accepts_session_move": True},
        "agent_sandbox": {
            "multi_repo": False,
            "accepts_session_move": True,
            "inference_models": True,
        },
    }


def test_provider_ui_capabilities_advertise_default_models_for_unbound_discovery() -> None:
    launcher = FakeSandboxLauncher()
    gateway = {
        "providers": {
            "gateway": {
                "kind": "gateway",
                "openai": {
                    "base_url": "https://gateway.example/v1",
                    "api_key_ref": "env:POD_KEY",
                    "wire_api": "responses",
                },
            }
        }
    }
    discovery = {"gateway": {"base_url": "https://catalog.example/v1", "api_key_ref": "env:KEY"}}
    bound = {**gateway, "inference": {"harnesses": {"codex-native": {"provider": "gateway"}}}}

    async def hook(harness: str, user_id: str | None) -> list[dict[str, Any]]:
        return []

    def config(provider: str, **fields: Any) -> ManagedSandboxConfig:
        return ManagedSandboxConfig(
            server_url="https://s",
            provider=provider,
            token_ttl_s=3600,
            launcher_factory=lambda: launcher,
            **fields,
        )

    deployment = ManagedSandboxDeployment(
        configs=(
            config("hooked", default_model_options=hook),
            config("discovered", host_config=gateway, model_discovery=discovery),
            config("static", host_config=gateway),
            config("bound", host_config=bound, model_discovery=discovery),
            config(
                "malformed",
                host_config={"providers": {"gateway": "nope"}},
                model_discovery=discovery,
            ),
            config(
                "malformed-inference",
                host_config={**gateway, "inference": "nope"},
                model_discovery=discovery,
            ),
        )
    )
    assert deployment.provider_ui_capabilities() == {
        "hooked": {"multi_repo": False, "accepts_session_move": True, "default_models": True},
        "discovered": {"multi_repo": False, "accepts_session_move": True, "default_models": True},
        "static": {"multi_repo": False, "accepts_session_move": True},
        "bound": {"multi_repo": False, "accepts_session_move": True, "inference_models": True},
        "malformed": {"multi_repo": False, "accepts_session_move": True},
        "malformed-inference": {"multi_repo": False, "accepts_session_move": True},
    }


# ── GET /v1/info: managed_sandboxes_enabled ─────────────────


def _capability_probe_app(
    db_uri: str,
    tmp_path: Path,
    sandbox_config: ManagedSandboxDeployment | None,
    *,
    host_store: HostStore | None = None,
) -> FastAPI:
    """
    Build a real app wired with *sandbox_config* to probe ``GET /v1/info``.

    Minimal store wiring — the probe handler reads only the
    ``sandbox_config`` closure, but the app factory needs real stores.

    :param db_uri: SQLite connection URI for the app's stores.
    :param tmp_path: Per-test scratch dir for artifact/cache stores.
    :param sandbox_config: The sandbox config under test, or ``None``
        when managed hosts are not configured.
    :param host_store: Optional managed-host store for lifespan tests.
    :returns: The assembled FastAPI app.
    """
    artifact_store = LocalArtifactStore(str(tmp_path / "artifacts"))
    return create_app(
        agent_store=SqlAlchemyAgentStore(db_uri),
        file_store=SqlAlchemyFileStore(db_uri),
        conversation_store=SqlAlchemyConversationStore(db_uri),
        artifact_store=artifact_store,
        agent_cache=AgentCache(artifact_store=artifact_store, cache_dir=tmp_path / "cache"),
        host_store=host_store,
        sandbox_config=sandbox_config,
    )


@pytest.mark.parametrize("enabled", [False, True])
async def test_lifespan_gates_one_deployment_wide_managed_sandbox_reaper(
    runtime_init: None,
    db_uri: str,
    tmp_path: Path,
    enabled: bool,
) -> None:
    """One lifespan task covers all providers and obeys the global enable flag."""
    config = parse_sandbox_config(
        {
            "server_url": "https://s.example.com",
            "reaper": {"enabled": enabled},
            "providers": [{"provider": "modal"}, {"provider": "e2b"}],
        }
    )
    assert config is not None
    app = _capability_probe_app(
        db_uri,
        tmp_path,
        config,
        host_store=HostStore(db_uri),
    )

    async with app.router.lifespan_context(app):
        reaper = getattr(app.state, "managed_sandbox_reaper", None)
        assert isinstance(reaper, ManagedSandboxReaper)
        assert reaper._sandbox_config is config
        assert reaper._reap_offline is enabled
        assert reaper._task is not None
        assert not reaper._task.done()

    assert reaper._task is None


@pytest.mark.parametrize(
    ("sandbox_raw", "expected", "expected_provider"),
    [
        # Launch-capable provider configured → the web UI may offer the
        # sandbox option, labeled with the provider name ("Modal Sandbox").
        ({"provider": "modal", "server_url": "https://s.example.com"}, True, "modal"),
        # Blaxel supports managed launch and must be exposed to the web UI.
        ({"provider": "blaxel", "server_url": "https://s.example.com"}, True, "blaxel"),
        # No `sandbox:` section → a managed create would 400; the option
        # must not be advertised and no provider is named.
        (None, False, None),
        # advertising it would offer a create path that always fails, so
        # the option is hidden and the provider stays unnamed.
        ({"provider": "lakebox", "server_url": "https://s.example.com"}, False, None),
        # Daytona has managed-launch support like modal → offered and
        # named so the UI can label it ("Daytona Sandbox").
        ({"provider": "daytona", "server_url": "https://s.example.com"}, True, "daytona"),
        # Islo has managed-launch support too → offered and provider-labeled.
        ({"provider": "islo", "server_url": "https://s.example.com"}, True, "islo"),
    ],
)
async def test_info_reports_managed_sandboxes_capability(
    db_uri: str,
    tmp_path: Path,
    sandbox_raw: dict[str, object] | None,
    expected: bool,
    expected_provider: str | None,
) -> None:
    """
    ``GET /v1/info`` advertises managed sandboxes iff the wired config
    can actually serve a managed launch, and names the backing provider
    (``sandbox_provider``) so the web UI can label the option per
    provider — but only when the option is actually offered.
    """
    app = _capability_probe_app(db_uri, tmp_path, parse_sandbox_config(sandbox_raw))
    async with AsyncClient(transport=ASGITransport(app=app), base_url="http://test") as client:
        resp = await client.get("/v1/info")
    assert resp.status_code == 200, resp.text
    body = resp.json()
    assert body["managed_sandboxes_enabled"] is expected
    assert body["session_fork_workspaces"] is True
    # The provider name is surfaced only when the option is offered; a
    # staged/absent config leaks nothing (provider stays None), so the
    # daytona/none cases never name a backend.
    assert body["sandbox_provider"] == expected_provider


async def test_info_reports_enabled_for_injected_custom_launcher(
    db_uri: str,
    tmp_path: Path,
) -> None:
    """
    The embedding seam: a directly-constructed config (custom launcher
    factory, no YAML) defaults to advertising managed launch — the
    deployment's factory IS the support. With no provider named, the UI
    falls back to the generic "New Sandbox" label (``sandbox_provider``
    is None).
    """
    config = ManagedSandboxDeployment.single(
        ManagedSandboxConfig(
            server_url="https://s.example.com",
            launcher_factory=lambda: FakeSandboxLauncher(),
            token_ttl_s=3600,
        )
    )
    app = _capability_probe_app(db_uri, tmp_path, config)
    async with AsyncClient(transport=ASGITransport(app=app), base_url="http://test") as client:
        resp = await client.get("/v1/info")
    assert resp.status_code == 200, resp.text
    body = resp.json()
    assert body["managed_sandboxes_enabled"] is True
    # No provider set on the injected config → the UI keeps the generic
    # label rather than inventing a name.
    assert body["sandbox_provider"] is None


async def test_info_reports_a_providers_automation_notice_apart_from_its_flags(
    db_uri: str,
    tmp_path: Path,
) -> None:
    """``GET /v1/info`` reports a provider's text notice in its own map, so the
    capability map keeps its boolean-valued contract."""
    config = ManagedSandboxDeployment.single(
        ManagedSandboxConfig(
            server_url="https://s.example.com",
            provider="noted",
            launcher_factory=_NoticeLauncher,
            token_ttl_s=3600,
        )
    )
    app = _capability_probe_app(db_uri, tmp_path, config)
    async with AsyncClient(transport=ASGITransport(app=app), base_url="http://test") as client:
        resp = await client.get("/v1/info")
    assert resp.status_code == 200, resp.text
    body = resp.json()
    assert body["sandbox_provider_automation_notices"] == {
        "noted": "Keep your laptop's credentials fresh."
    }
    capabilities = body["sandbox_provider_capabilities"]
    assert capabilities == {"noted": {"multi_repo": False, "accepts_session_move": True}}
    TypeAdapter(dict[str, dict[str, bool]]).validate_python(capabilities, strict=True)


# ── launch_managed_host ─────────────────────────────────────


@pytest.mark.parametrize("requested_host_id", [None, "0123456789abcdef0123456789abcdef"])
async def test_launch_success_registers_host_and_returns_workspace(
    db_uri: str, requested_host_id: str | None
) -> None:
    """
    Golden path: provision → pre-register the host row with its token
    → start host → host online. A requested id is the one the host starts
    under, and only then does the host route by it.

    The launcher arrives through the config's factory seam (no
    patching), and the fake's ``on_host_start`` connects exactly as
    the real tunnel would after validating the launch token
    (``upsert_on_connect`` against the pre-registered row), so the
    online poll observes a genuine hosts-table transition.
    """
    host_store = HostStore(db_uri)
    state = ManagedLaunch(settled=asyncio.Event())

    def _register(invocation: HostStartInvocation) -> None:
        """Simulate the sandbox host connecting over the tunnel."""
        assert state.host_online_failure_hint is not None
        assert state.host_online_failure_hint() is None
        host_store.upsert_on_connect(
            host_id=invocation.host_id,
            name=invocation.host_name,
            user_id=_OWNER,
        )

    fake = FakeSandboxLauncher(on_host_start=_register)

    result = await launch_managed_host(
        config=_injected_config(fake),
        owner=_OWNER,
        host_store=host_store,
        host_id=requested_host_id,
        launch_state=state,
    )

    assert state.host_online_failure_hint is None
    assert fake.prepared is True
    # Only a requested id needs the host to key off its default here.
    config_writes = [cmd for cmd in fake.commands if cmd.startswith("python3 -c")]
    if requested_host_id is None:
        assert config_writes == []
    else:
        slice_key = {"host": {"slice_key_enabled": True}}
        assert config_writes == [render_host_config_write_command(slice_key)]
    # The workspace was created in the sandbox's home and returned.
    assert result.workspace == "/root/workspace"
    assert any('mkdir -p "$HOME/workspace"' in cmd for cmd in fake.commands)
    # The start command dials back to the configured server URL.
    start = fake.host_starts[0]
    assert "--server https://srv.example.com" in start.command
    assert result.host_id == start.host_id
    assert start.host_name == f"managed-{start.host_id[:8]}"
    if requested_host_id is not None:
        assert start.host_id == requested_host_id
    # The hosts row carries the managed binding with full content; the
    # provider comes from the LAUNCHER (not config), so injected custom
    # launchers record their own name.
    host = host_store.get_host(result.host_id)
    assert host is not None
    assert host.user_id == _OWNER
    assert host.name == start.host_name
    assert host.status == "online"
    assert host.sandbox_provider == "modal"
    assert host.sandbox_id == "sb-fake-1"
    # The token injected into the sandbox is the one whose digest was
    # stored: resolving it (the tunnel's auth path) yields this host,
    # which also proves it is unexpired.
    resolved = host_store.resolve_launch_token(start.host_id, start.token)
    assert resolved is not None
    assert resolved.host_id == result.host_id
    # Nothing was torn down on the success path.
    assert fake.terminated == []


async def test_launch_threads_agent_name_only_to_a_classifying_launcher(db_uri: str) -> None:
    """A launcher that DECLARES ``classifies_runner_by_agent`` receives the
    resolved agent name at ``start_host``, so its runner Pod is stamped."""
    host_store = HostStore(db_uri)

    def _register(invocation: HostStartInvocation) -> None:
        host_store.upsert_on_connect(
            host_id=invocation.host_id, name=invocation.host_name, user_id=_OWNER
        )

    fake = _ClassifyingFakeSandboxLauncher(on_host_start=_register)
    await launch_managed_host(
        config=_injected_config(fake),
        owner=_OWNER,
        host_store=host_store,
        agent_name="research-agent",
    )
    assert fake.agent_names == ["research-agent"]


async def test_launch_never_passes_agent_name_to_a_non_classifying_launcher(db_uri: str) -> None:
    """
    An exec-model launcher does not declare the capability, so the launch path
    NEVER threads ``agent_name`` into its ``start_host`` — even when a name
    resolved. The gate is on the capability, not on the value; the exec-model
    ``start_host`` has no such keyword, so a launch that reached it would raise
    ``TypeError`` and 502. The launch succeeding proves the keyword was omitted.
    """
    host_store = HostStore(db_uri)

    def _register(invocation: HostStartInvocation) -> None:
        host_store.upsert_on_connect(
            host_id=invocation.host_id, name=invocation.host_name, user_id=_OWNER
        )

    fake = FakeSandboxLauncher(on_host_start=_register)
    result = await launch_managed_host(
        config=_injected_config(fake),
        owner=_OWNER,
        host_store=host_store,
        agent_name="research-agent",
    )
    # The host started normally through the exec-model path (no TypeError).
    assert len(fake.host_starts) == 1
    assert host_store.get_host(result.host_id) is not None


async def test_relaunch_threads_agent_name_to_classifying_start_host(db_uri: str) -> None:
    """
    A relaunch re-stamps the runner: the agent name reaches the fresh
    generation's ``start_host``, so a reused runner keeps its classifier and the
    admission policy keeps injecting the credential.
    """
    host_store = HostStore(db_uri)

    def _register(invocation: HostStartInvocation) -> None:
        host_store.upsert_on_connect(
            host_id=invocation.host_id, name=invocation.host_name, user_id=_OWNER
        )

    fake = _ClassifyingFakeSandboxLauncher(on_host_start=_register)
    config = _injected_config(fake)
    first = await launch_managed_host(config=config, owner=_OWNER, host_store=host_store)
    gen1 = host_store.get_host(first.host_id)
    assert gen1 is not None

    await relaunch_managed_host(
        config=config, host=gen1, host_store=host_store, agent_name="code-reviewer"
    )
    # First launch had no agent; the relaunch carried it through.
    assert fake.agent_names == [None, "code-reviewer"]


async def test_launch_materializes_host_config_before_host_start(db_uri: str) -> None:
    """
    A configured host_config is written into the sandbox strictly BEFORE
    ``omnigent host`` starts — the whole point of the injection is that the
    host boots with its providers already on disk.
    """
    host_store = HostStore(db_uri)

    def _register(invocation: HostStartInvocation) -> None:
        host_store.upsert_on_connect(
            host_id=invocation.host_id,
            name=invocation.host_name,
            user_id=_OWNER,
            managed_token=invocation.token,
        )

    fake = FakeSandboxLauncher(on_host_start=_register)
    host_config: dict[str, object] = {"providers": {"litellm": {"kind": "gateway"}}}

    await launch_managed_host(
        config=_injected_config(fake, host_config=host_config),
        owner=_OWNER,
        host_store=host_store,
    )

    write_index = fake.commands.index(render_host_config_write_command(host_config))
    host_index = next(i for i, cmd in enumerate(fake.commands) if "omnigent host --server" in cmd)
    assert write_index < host_index


async def test_resume_rematerializes_host_config_before_host_restart(db_uri: str) -> None:
    """
    Waking a dormant sandbox re-runs the config write before re-execing the
    host — resume_managed_host bypasses _register_and_start_host, so this is a
    distinct wiring point, and re-materializing is what lets an operator's
    host_config change land on the next wake without a new sandbox. The wake
    also re-materializes the host's keying, which the caller derives from the
    session.
    """
    host_store = HostStore(db_uri)

    def _register(invocation: HostStartInvocation) -> None:
        host_store.upsert_on_connect(
            host_id=invocation.host_id,
            name=invocation.host_name,
            user_id=_OWNER,
        )

    fake = FakeSandboxLauncher(on_host_start=_register, can_resume=True)
    host_config: dict[str, object] = {"providers": {"litellm": {"kind": "gateway"}}}
    config = _injected_config(fake, host_config=host_config)

    result = await launch_managed_host(config=config, owner=_OWNER, host_store=host_store)
    host_store.set_offline(result.host_id)
    commands_before = len(fake.commands)

    await resume_managed_host(result.host_id, host_store, config, slice_key_enabled=True)

    assert fake.resumed == ["sb-fake-1"]
    resumed_commands = fake.commands[commands_before:]
    write_index = resumed_commands.index(
        render_host_config_write_command({**host_config, "host": {"slice_key_enabled": True}})
    )
    host_index = next(
        i for i, cmd in enumerate(resumed_commands) if "omnigent host --server" in cmd
    )
    assert write_index < host_index


def test_host_slice_key_enabled_only_for_the_requested_host() -> None:
    """Relaunch and wake key only the host the create named, so a later host can't inherit it."""
    from omnigent.server.managed_hosts import host_slice_key_enabled

    requested = {"omnigent.sandbox.requested_host_id": "0123456789abcdef0123456789abcdef"}

    assert host_slice_key_enabled(requested, "0123456789abcdef0123456789abcdef") is True
    assert host_slice_key_enabled(requested, "fedcba9876543210fedcba9876543210") is False
    assert host_slice_key_enabled({}, "0123456789abcdef0123456789abcdef") is False


async def test_launch_without_host_config_writes_no_config(db_uri: str) -> None:
    """No host_config → the launch issues no config-write command at all."""
    host_store = HostStore(db_uri)

    def _register(invocation: HostStartInvocation) -> None:
        host_store.upsert_on_connect(
            host_id=invocation.host_id,
            name=invocation.host_name,
            user_id=_OWNER,
        )

    fake = FakeSandboxLauncher(on_host_start=_register)

    await launch_managed_host(config=_injected_config(fake), owner=_OWNER, host_store=host_store)

    assert not any(cmd.startswith("python3 -c") for cmd in fake.commands)


async def test_launch_and_resume_without_optional_kwargs_support_legacy_start_host_signature(
    db_uri: str,
) -> None:
    """
    A deployment-injected launcher whose ``start_host`` override predates the
    optional ``host_config`` and ``on_stage`` parameters keeps launching and
    resuming when neither value is set.
    """
    host_store = HostStore(db_uri)

    def _register(invocation: HostStartInvocation) -> None:
        host_store.upsert_on_connect(
            host_id=invocation.host_id,
            name=invocation.host_name,
            user_id=_OWNER,
        )

    class _LegacySignatureLauncher(FakeSandboxLauncher):
        """Overrides start_host with the pre-host_config explicit signature."""

        def start_host(
            self,
            sandbox_id: str,
            *,
            token: str,
            host_id: str,
            host_name: str,
            server_url: str,
            repos: Sequence[RepoWorkspace] = (),
        ) -> str:
            return super().start_host(
                sandbox_id,
                token=token,
                host_id=host_id,
                host_name=host_name,
                server_url=server_url,
                repos=repos,
            )

    fake = _LegacySignatureLauncher(on_host_start=_register, can_resume=True)
    config = _injected_config(fake)

    def construct() -> _LegacySignatureLauncher:
        assert threading.current_thread() is threading.main_thread()
        return fake

    config.default.launcher_factory = construct

    result = await launch_managed_host(config=config, owner=_OWNER, host_store=host_store)
    host_store.set_offline(result.host_id)
    await resume_managed_host(result.host_id, host_store, config)

    assert [start.host_id for start in fake.host_starts] == [result.host_id, result.host_id]
    assert fake.resumed == ["sb-fake-1"]


async def test_launch_with_injected_custom_launcher(db_uri: str) -> None:
    """
    The embedding seam end to end: a deployment-defined launcher (a
    provider name the YAML path doesn't even know) drives the whole
    managed flow, and its provider is what lands on the host row — so
    teardown later dispatches back to the same custom launcher.
    """
    host_store = HostStore(db_uri)

    class _AcmeLauncher(FakeSandboxLauncher):
        """Custom launcher under a deployment-private provider name."""

        provider: ClassVar[str] = "acme-cloud"

    def _register(invocation: HostStartInvocation) -> None:
        """Simulate the sandbox host connecting over the tunnel."""
        host_store.upsert_on_connect(
            host_id=invocation.host_id,
            name=invocation.host_name,
            user_id=_OWNER,
        )

    fake = _AcmeLauncher(on_host_start=_register)
    config = _injected_config(fake)

    def construct() -> _AcmeLauncher:
        assert threading.current_thread() is threading.main_thread()
        return fake

    config.default.launcher_factory = construct

    result = await launch_managed_host(config=config, owner=_OWNER, host_store=host_store)

    host = host_store.get_host(result.host_id)
    assert host is not None
    assert host.sandbox_provider == "acme-cloud"
    assert host.sandbox_id == "sb-fake-1"

    await relaunch_managed_host(host=host, host_store=host_store, config=config)
    host = host_store.get_host(result.host_id)
    assert host is not None

    # Teardown resolves the launcher through the same config factory
    # (provider matches the row) — the custom launcher's terminate runs.
    await terminate_managed_host(host, host_store, config)
    assert fake.terminated == ["sb-fake-1", "sb-fake-2"]
    assert host_store.get_host(result.host_id) is None


def _registering_host(host_store: HostStore) -> Callable[[HostStartInvocation], None]:
    """Simulate the sandbox host connecting over the tunnel as soon as it starts."""

    def _register(invocation: HostStartInvocation) -> None:
        host_store.upsert_on_connect(
            host_id=invocation.host_id, name=invocation.host_name, user_id=_OWNER
        )

    return _register


async def test_launch_persists_start_assigned_sandbox_id(db_uri: str) -> None:
    """
    A provider that assigns the real sandbox id only at start (Lambda
    MicroVMs' run-microvm) has that id persisted over the reserved
    provision id, so terminate keys off the id the provider knows.
    """
    host_store = HostStore(db_uri)
    # provision returns "sb-fake-1"; the host start surfaces the real id.
    fake = FakeSandboxLauncher(
        on_host_start=_registering_host(host_store), started_sandbox_id="microvm-real-1"
    )
    config = _injected_config(fake)

    state = ManagedLaunch(settled=asyncio.Event())
    result = await launch_managed_host(
        config=config, owner=_OWNER, host_store=host_store, launch_state=state
    )
    assert state.started_sandbox_id == "microvm-real-1"

    host = host_store.get_host(result.host_id)
    assert host is not None
    assert host.sandbox_id == result.sandbox_id == "microvm-real-1"

    await terminate_managed_host(host, host_store, config)
    assert fake.terminated == ["microvm-real-1"]
    assert host_store.get_host(result.host_id) is None


async def test_launch_failure_terminates_start_assigned_sandbox_id(
    db_uri: str, monkeypatch: pytest.MonkeyPatch
) -> None:
    """
    When a start-assigned-id provider fails AFTER the host starts (the online
    poll times out), failure cleanup terminates the REAL id, not the reserved
    one, so the just-started sandbox does not leak.
    """
    monkeypatch.setattr("omnigent.server.managed_hosts.MANAGED_HOST_ONLINE_TIMEOUT_S", 0.05)
    monkeypatch.setattr("omnigent.server.managed_hosts._ONLINE_POLL_INTERVAL_S", 0.01)
    host_store = HostStore(db_uri)
    fake = FakeSandboxLauncher(started_sandbox_id="microvm-real-2")
    config = _injected_config(fake)

    with pytest.raises(HTTPException):
        await launch_managed_host(config=config, owner=_OWNER, host_store=host_store)

    assert fake.terminated == ["microvm-real-2"]


async def test_launch_terminates_real_sandbox_when_id_write_fails(
    db_uri: str, monkeypatch: pytest.MonkeyPatch
) -> None:
    """
    If persisting the start-assigned id fails, the row still names the reserved
    id. Cleanup must still release the real sandbox the provider just started,
    and the first launch's row must not survive.
    """
    host_store = HostStore(db_uri)

    def _failing_write(*_args: object, **_kwargs: object) -> Host | None:
        raise RuntimeError("database unavailable")

    monkeypatch.setattr(host_store, "update_sandbox_id", _failing_write)
    fake = FakeSandboxLauncher(
        on_host_start=_registering_host(host_store), started_sandbox_id="microvm-real-3"
    )

    with pytest.raises(HTTPException) as exc:
        await launch_managed_host(
            config=_injected_config(fake), owner=_OWNER, host_store=host_store
        )

    assert exc.value.status_code == 502
    assert "microvm-real-3" in fake.terminated
    assert len(fake.host_starts) == 1
    assert host_store.get_host(fake.host_starts[0].host_id) is None


@pytest.mark.parametrize("superseded", [False, True])
async def test_relaunch_terminates_real_sandbox_when_id_write_fails(
    db_uri: str, monkeypatch: pytest.MonkeyPatch, superseded: bool
) -> None:
    """A relaunch keeps its row on failure, and still releases the real new sandbox."""
    host_store = HostStore(db_uri)
    fake = FakeSandboxLauncher(
        on_host_start=_registering_host(host_store), started_sandbox_id="microvm-gen-1"
    )
    config = _injected_config(fake)
    first = await launch_managed_host(config=config, owner=_OWNER, host_store=host_store)
    host = host_store.get_host(first.host_id)
    assert host is not None and host.sandbox_id == "microvm-gen-1"

    original_update = host_store.update_sandbox_id

    def _failing_write(host_id: str, **kwargs: Any) -> Host | None:
        if not superseded:
            raise RuntimeError("database unavailable")
        armed = host_store.get_host(host_id)
        assert armed is not None and armed.sandbox_id is not None
        replacement = host_store.rearm_managed_host(
            host_id,
            sandbox_id=armed.sandbox_id,
            expected_updated_at=armed.updated_at,
            token="replacement-token",
            token_expires_at=now_epoch() + 3600,
        )
        assert replacement is not None
        return original_update(host_id, **kwargs)

    monkeypatch.setattr(host_store, "update_sandbox_id", _failing_write)
    fake._started_sandbox_id = "microvm-gen-2"

    state = ManagedLaunch(settled=asyncio.Event())
    with pytest.raises(HTTPException):
        await relaunch_managed_host(
            host=host, host_store=host_store, config=config, launch_state=state
        )

    assert state.started_sandbox_id == "microvm-gen-2"
    assert "microvm-gen-2" in fake.terminated
    kept = host_store.get_host(first.host_id)
    assert kept is not None
    if superseded:
        assert kept.sandbox_id == "sb-fake-2"
        assert host_store.resolve_launch_token(first.host_id, "replacement-token") is not None
        assert fake.terminated == ["microvm-gen-1", "microvm-gen-2"]


async def test_relaunch_timeout_releases_the_start_assigned_sandbox(
    db_uri: str, monkeypatch: pytest.MonkeyPatch
) -> None:
    """
    A relaunch whose host never comes online detaches and terminates the id
    start_host assigned. The row holds that id by then, not the reserved one,
    so cleanup keyed off the reserved id would leave the new sandbox running.
    """
    host_store = HostStore(db_uri)
    fake = FakeSandboxLauncher(
        on_host_start=_registering_host(host_store), started_sandbox_id="microvm-gen-1"
    )
    config = _injected_config(fake)
    first = await launch_managed_host(config=config, owner=_OWNER, host_store=host_store)
    host_store.set_offline(first.host_id)
    host = host_store.get_host(first.host_id)
    assert host is not None and host.sandbox_id == "microvm-gen-1"

    # The replacement starts but its host never connects.
    monkeypatch.setattr("omnigent.server.managed_hosts.MANAGED_HOST_ONLINE_TIMEOUT_S", 0.05)
    monkeypatch.setattr("omnigent.server.managed_hosts._ONLINE_POLL_INTERVAL_S", 0.01)
    fake._on_host_start = None
    fake._started_sandbox_id = "microvm-gen-2"

    with pytest.raises(HTTPException):
        await relaunch_managed_host(host=host, host_store=host_store, config=config)

    assert fake.terminated == ["microvm-gen-1", "microvm-gen-2"]
    kept = host_store.get_host(first.host_id)
    assert kept is not None
    assert kept.sandbox_id is None and kept.terminating_sandbox_id is None
    relaunch = fake.host_starts[-1]
    assert host_store.resolve_launch_token(relaunch.host_id, relaunch.token) is None


class _NoStartedIdLauncher(FakeSandboxLauncher):
    """A launcher with no ``started_sandbox_id``, like a duck-typed one an
    embedding deployment injects."""

    @property
    def started_sandbox_id(self) -> str | None:
        raise AttributeError("started_sandbox_id")


async def test_launch_accepts_a_launcher_without_started_sandbox_id(db_uri: str) -> None:
    """
    A launcher that lacks the attribute keeps its provision-time id. Reading it
    directly would raise after start_host succeeded and tear down the sandbox
    that just started.
    """
    host_store = HostStore(db_uri)
    fake = _NoStartedIdLauncher(on_host_start=_registering_host(host_store))

    result = await launch_managed_host(
        config=_injected_config(fake), owner=_OWNER, host_store=host_store
    )

    host = host_store.get_host(result.host_id)
    assert host is not None and host.sandbox_id == "sb-fake-1"
    assert fake.terminated == []


@pytest.mark.parametrize("rearmed", [False, True])
async def test_update_sandbox_id_is_fenced_to_the_armed_generation(
    db_uri: str, monkeypatch: pytest.MonkeyPatch, rearmed: bool
) -> None:
    """An ID swap preserves both the armed credential and the last liveness observation."""
    import omnigent.stores.host_store as hosts

    observed_at = now_epoch()
    monkeypatch.setattr(hosts, "now_epoch", lambda: observed_at)
    host_store = HostStore(db_uri)
    host = host_store.register_managed_host(
        host_id="5d2f0d1a9a6c4c0f8f3b7e2a1c4d6e8f",
        name="managed-fence",
        user_id=_OWNER,
        token="tok-fence",
        provider="lambda_microvm",
        sandbox_id="managed-fence",
        token_expires_at=observed_at + 3600,
    )
    stale = host_store.update_sandbox_id(
        host.host_id,
        expected_sandbox_id="some-other-generation",
        expected_token="tok-fence",
        sandbox_id="microvm-x",
    )
    assert stale is None
    assert host_store.get_host(host.host_id) == host

    token = "tok-replacement" if rearmed else "tok-fence"
    if rearmed:
        replacement = host_store.rearm_managed_host(
            host.host_id,
            sandbox_id="managed-fence",
            expected_updated_at=host.updated_at,
            token=token,
            token_expires_at=observed_at + 3600,
        )
        assert replacement is not None
    connected = host_store.upsert_on_connect(
        host_id=host.host_id, name=host.name, user_id=_OWNER, managed_token=token
    )
    monkeypatch.setattr(hosts, "now_epoch", lambda: observed_at + hosts.HOST_LIVENESS_TTL_S + 1)
    assert not host_store.is_online(host.host_id)
    if rearmed:
        delayed = host_store.update_sandbox_id(
            host.host_id,
            expected_sandbox_id="managed-fence",
            expected_token="tok-fence",
            sandbox_id="microvm-old-launch",
        )
        assert delayed is None
        assert host_store.get_host(host.host_id) == connected
        assert host_store.resolve_launch_token(host.host_id, "tok-fence") is None

    swapped = host_store.update_sandbox_id(
        host.host_id,
        expected_sandbox_id="managed-fence",
        expected_token=token,
        sandbox_id="microvm-x",
    )
    assert swapped is not None and swapped.sandbox_id == "microvm-x"
    assert swapped.updated_at == connected.updated_at
    assert not host_store.is_online(host.host_id)
    assert host_store.resolve_launch_token(host.host_id, token) is not None


async def test_launch_unsupported_yaml_provider_rejects_before_provisioning(
    db_uri: str,
) -> None:
    """
    A staged-but-unimplemented YAML provider (lakebox) fails with a 400
    naming the provider BEFORE any provisioning happens.
    """
    config = parse_sandbox_config({"provider": "lakebox", "server_url": "https://s.example.com"})
    assert config is not None
    host_store = HostStore(db_uri)
    with pytest.raises(HTTPException) as exc:
        await launch_managed_host(config=config, owner=_OWNER, host_store=host_store)
    assert exc.value.status_code == 400
    assert "lakebox" in exc.value.detail
    # No host row was pre-registered.
    assert host_store.list_hosts(_OWNER) == []


async def test_launch_provision_failure_maps_to_502(
    db_uri: str, monkeypatch: pytest.MonkeyPatch
) -> None:
    """
    A provider failure before anything exists (preflight) maps to a
    502 with the provider's message, and leaves no host row and
    nothing to terminate.
    """
    fake = FakeSandboxLauncher()

    def _fail_prepare() -> None:
        """Simulate missing provider credentials."""
        raise click.ClickException("No Modal credentials found.")

    monkeypatch.setattr(fake, "prepare", _fail_prepare)
    host_store = HostStore(db_uri)

    with pytest.raises(HTTPException) as exc:
        await launch_managed_host(
            config=_injected_config(fake), owner=_OWNER, host_store=host_store
        )
    assert exc.value.status_code == 502
    assert "No Modal credentials found." in exc.value.detail
    assert host_store.list_hosts(_OWNER) == []
    assert fake.terminated == []


async def test_launch_host_start_failure_terminates_and_deletes_host(db_uri: str) -> None:
    """
    A failure AFTER provisioning must clean up: terminate the sandbox
    (no orphaned paid compute) and delete the pre-registered host row
    (the minted token must not stay valid, and a never-started host
    must not linger in the picker).
    """
    fake = FakeSandboxLauncher(fail_on_host_start=True)
    host_store = HostStore(db_uri)
    state = ManagedLaunch(settled=asyncio.Event())

    with pytest.raises(HTTPException) as exc:
        await launch_managed_host(
            config=_injected_config(fake), owner=_OWNER, host_store=host_store, launch_state=state
        )
    assert state.host_online_failure_hint is None
    assert exc.value.status_code == 502
    assert "simulated in-sandbox host start failure" in exc.value.detail
    assert fake.terminated == ["sb-fake-1"]
    assert host_store.list_hosts(_OWNER) == []


@pytest.mark.parametrize("relaunch", [False, True])
async def test_cancelled_launch_releases_provider_recovery_hint(
    db_uri: str, monkeypatch: pytest.MonkeyPatch, relaunch: bool
) -> None:
    from omnigent.server.routes._sessions.helpers import _provision_managed_sandbox

    tracker = ManagedLaunchTracker()
    tracker.begin("conv-hint")
    state = tracker.get("conv-hint")
    assert state is not None
    host_started = asyncio.Event()
    loop = asyncio.get_running_loop()
    fake = FakeSandboxLauncher(
        on_host_start=lambda _invocation: loop.call_soon_threadsafe(host_started.set)
    )
    monkeypatch.setattr(
        fake, "host_online_failure_hint", lambda sandbox_id: f"Inspect logs for {sandbox_id}"
    )
    host_store = HostStore(db_uri)
    existing = None
    if relaunch:
        existing = host_store.register_managed_host(
            host_id=uuid.uuid4().hex,
            name="durable-host",
            user_id=_OWNER,
            token="old-token",
            token_expires_at=now_epoch() + 3600,
            provider=fake.provider,
            sandbox_id="old-sandbox",
        )
    launch = asyncio.create_task(
        _provision_managed_sandbox(
            session_id="conv-hint",
            owner=_OWNER,
            sandbox_config=_injected_config(fake),
            repos=(),
            tracker=tracker,
            host_store=host_store,
            relaunch_host=existing,
        )
    )
    try:
        await asyncio.wait_for(host_started.wait(), 5)
        assert state.host_online_failure_hint is not None
        assert state.host_online_failure_hint() == "Inspect logs for sb-fake-1"
    finally:
        launch.cancel()
        with pytest.raises(asyncio.CancelledError):
            await launch
    assert state.host_online_failure_hint is None
    # Cancellation leaves the sandbox for its caller's cleanup.
    [host] = host_store.list_hosts(_OWNER)
    await terminate_managed_host(host, host_store, _injected_config(fake))
    assert fake.terminated == (["old-sandbox"] if relaunch else []) + ["sb-fake-1"]
    assert host_store.list_hosts(_OWNER) == []


@pytest.mark.parametrize("in_flight_at_open", [True, False])
async def test_launch_watch_keeps_a_launch_that_succeeded_while_it_was_open(
    in_flight_at_open: bool,
) -> None:
    """A successful launch leaves the tracker; a watch opened before it settled still has it."""
    tracker = ManagedLaunchTracker()
    if in_flight_at_open:
        tracker.begin("conv-watch")
    with tracker.watch("conv-watch") as watch:
        if not in_flight_at_open:
            assert watch.joinable() is None
            tracker.begin("conv-watch")
        launch = tracker.get("conv-watch")
        assert launch is not None and watch.joinable() is launch

        tracker.finish("conv-watch")

        assert tracker.get("conv-watch") is None
        assert watch.joinable() is launch and launch.error is None


async def test_launch_watch_offers_no_failed_launch_and_stops_following_once_closed() -> None:
    """A caller retries a failed launch, and a closed watch is no longer told of new ones."""
    tracker = ManagedLaunchTracker()
    with tracker.watch("conv-watch") as watch:
        tracker.begin("conv-watch")
        tracker.fail("conv-watch", "resume failed")
        assert watch.joinable() is None
        failed = watch.seen

    tracker.begin("conv-watch")

    assert watch.seen is failed


async def test_launch_watch_keeps_following_after_an_overlapping_watch_closes() -> None:
    """Two callers decide at once; the one still deciding hears of a launch after the other left.

    Their watches hold equal fields, so closing one must not close the other.
    """
    tracker = ManagedLaunchTracker()
    with tracker.watch("conv-watch") as still_deciding:
        with tracker.watch("conv-watch"):
            pass
        tracker.begin("conv-watch")
        launch = tracker.get("conv-watch")
        tracker.finish("conv-watch")

        assert launch is not None and still_deciding.joinable() is launch


async def test_launch_non_click_exception_terminates_and_deletes_host(db_uri: str) -> None:
    """
    A raw (non-Click, non-HTTP) exception during host start — a
    provider SDK error or a network failure from the in-sandbox exec —
    must trigger the same cleanup: terminate the sandbox and delete the
    host row. If the cleanup handler only caught ClickException, the
    sandbox would leak running until the provider's lifetime cap and
    the armed token would stay resolvable.
    """

    def _raise_sdk_error(invocation: HostStartInvocation) -> None:
        raise RuntimeError("simulated provider SDK failure")

    fake = FakeSandboxLauncher(on_host_start=_raise_sdk_error)
    host_store = HostStore(db_uri)

    with pytest.raises(HTTPException) as exc:
        await launch_managed_host(
            config=_injected_config(fake), owner=_OWNER, host_store=host_store
        )
    assert exc.value.status_code == 502
    assert "simulated provider SDK failure" in exc.value.detail
    assert fake.terminated == ["sb-fake-1"]
    assert host_store.list_hosts(_OWNER) == []


async def test_launch_online_timeout_terminates_and_deletes_host(
    db_uri: str, monkeypatch: pytest.MonkeyPatch
) -> None:
    """
    A host that never registers (e.g. bad image, can't reach the
    server) times out with a 502 pointing at the in-sandbox log, and
    cleans up the sandbox + host row (which revokes the token).
    """
    # No on_host_start → the host never registers.
    fake = FakeSandboxLauncher()
    # Shrink the polling budget so the timeout path runs in
    # milliseconds; production values are module constants read at
    # call time.
    monkeypatch.setattr("omnigent.server.managed_hosts.MANAGED_HOST_ONLINE_TIMEOUT_S", 0.05)
    monkeypatch.setattr("omnigent.server.managed_hosts._ONLINE_POLL_INTERVAL_S", 0.01)
    host_store = HostStore(db_uri)

    with pytest.raises(HTTPException) as exc:
        await launch_managed_host(
            config=_injected_config(fake), owner=_OWNER, host_store=host_store
        )
    assert exc.value.status_code == 502
    assert "did not come online" in exc.value.detail
    assert fake.terminated == ["sb-fake-1"]
    assert host_store.list_hosts(_OWNER) == []
    # The start command DID run (the failure was registration, not
    # startup), so its minted token exists — and must be dead.
    assert (
        host_store.resolve_launch_token(fake.host_starts[0].host_id, fake.host_starts[0].token)
        is None
    )


async def test_launch_with_repo_clones_into_workspace(db_uri: str) -> None:
    """
    A repository-URL workspace is cloned inside the sandbox BEFORE the
    host starts, and the cloned directory (not the bare workspace root)
    is what the session binds as its workspace.
    """
    host_store = HostStore(db_uri)

    def _register(invocation: HostStartInvocation) -> None:
        """Simulate the sandbox host connecting over the tunnel."""
        host_store.upsert_on_connect(
            host_id=invocation.host_id,
            name=invocation.host_name,
            user_id=_OWNER,
        )

    fake = FakeSandboxLauncher(on_host_start=_register)

    result = await launch_managed_host(
        config=_injected_config(fake),
        owner=_OWNER,
        host_store=host_store,
        repos=[parse_repo_workspace("https://github.com/org/myrepo.git#release-1.2")],
    )

    # The session workspace is the clone directory, named after the repo.
    assert result.workspace == "/root/workspace/myrepo"
    # The exact clone invocation: branch-pinned, single-branch, `--`
    # separating options from the user-supplied URL. A drift here means
    # the sandbox clones the wrong thing (or interprets the URL as a
    # flag).
    clone_cmd = (
        "git clone --branch release-1.2 --single-branch "
        "-- https://github.com/org/myrepo.git /root/workspace/myrepo"
    )
    assert clone_cmd in fake.commands
    # Clone runs before the host starts — the workspace must be ready
    # by the time the runner can launch on the registered host.
    host_start_index = next(i for i, c in enumerate(fake.commands) if "omnigent host" in c)
    assert fake.commands.index(clone_cmd) < host_start_index
    assert fake.terminated == []


async def test_launch_clone_failure_terminates_and_deletes_host(db_uri: str) -> None:
    """
    A failed clone (bad URL, missing branch, private repo) cleans up
    exactly like a host-start failure — sandbox terminated, host row
    (and its token) deleted — and the 502 names the repository so the
    create error tells the user WHAT didn't clone.
    """
    fake = FakeSandboxLauncher(fail_on_command="git clone")
    host_store = HostStore(db_uri)

    with pytest.raises(HTTPException) as exc:
        await launch_managed_host(
            config=_injected_config(fake),
            owner=_OWNER,
            host_store=host_store,
            repos=[parse_repo_workspace("https://github.com/org/private#main")],
        )
    assert exc.value.status_code == 502
    assert "failed to clone repository 'https://github.com/org/private'" in exc.value.detail
    assert "'main'" in exc.value.detail
    assert fake.terminated == ["sb-fake-1"]
    assert host_store.list_hosts(_OWNER) == []
    # The host never started — the clone failed first.
    assert fake.host_starts == []


class _EntrypointFakeLauncher(FakeSandboxLauncher):
    """
    An entrypoint-as-host fake (like the kubernetes launcher): ``provision``
    only RESERVES the sandbox id (no box created), and the host is started by a
    ``start_host`` override — not the exec-model base default.

    Records the ``start_host`` call and, to prove the token is armed BEFORE the
    host starts, captures whether the token already resolves at call time (then
    simulates the host dialing back).
    """

    provider: ClassVar[str] = "kubernetes"

    def __init__(self, host_store: HostStore) -> None:
        super().__init__()
        self._host_store = host_store
        self.start_calls: list[dict[str, object]] = []
        self.token_resolved_at_start: bool = False

    def provision(self, name: str) -> str:
        """Reserve a sandbox id (no box created); recorded + deterministic."""
        self.provisioned_names.append(name)
        return f"omnigent-pod-{len(self.provisioned_names)}"

    def run(self, sandbox_id: str, command: str, *, check: bool = True):
        """The entrypoint model never execs in — the base default is overridden."""
        raise AssertionError("entrypoint launcher must not exec via run()")

    def start_host(
        self,
        sandbox_id: str,
        *,
        token: str,
        host_id: str,
        host_name: str,
        server_url: str,
        repos: Sequence[RepoWorkspace] = (),
        host_config: dict[str, object] | None = None,
        on_stage=None,
    ) -> str:
        """Record the call, prove the token already resolves, and connect."""
        self.start_calls.append(
            {
                "sandbox_id": sandbox_id,
                "token": token,
                "host_id": host_id,
                "server_url": server_url,
                "repos": list(repos),
            }
        )
        # The token was registered before start_host, so it resolves now.
        self.token_resolved_at_start = (
            self._host_store.resolve_launch_token(host_id, token) is not None
        )
        # Simulate the host's entrypoint dialing back over the tunnel.
        self._host_store.upsert_on_connect(host_id=host_id, name=host_name, user_id=_OWNER)
        # One repo → its clone dir; none or several → the workspace parent.
        return (
            f"/home/omnigent/workspace/{repos[0].repo_name}"
            if len(repos) == 1
            else "/home/omnigent/workspace"
        )


async def test_launch_entrypoint_provider_arms_token_before_launch_host(db_uri: str) -> None:
    """
    Entrypoint-as-host seam: the uniform launch path reserves the sandbox id via
    provision(), registers the token, THEN calls start_host (never run) — so the
    host authenticates the moment its entrypoint dials back, with no race.
    """
    host_store = HostStore(db_uri)
    fake = _EntrypointFakeLauncher(host_store)

    result = await launch_managed_host(
        config=_injected_config(fake),
        owner=_OWNER,
        host_store=host_store,
        repos=[parse_repo_workspace("https://github.com/org/repo.git#main")],
    )

    # start_host ran once, with the reserved id and repo info.
    assert len(fake.start_calls) == 1
    call = fake.start_calls[0]
    assert call["sandbox_id"] == "omnigent-pod-1"
    assert call["server_url"] == "https://srv.example.com"
    assert [r.url for r in call["repos"]] == ["https://github.com/org/repo.git"]
    assert [r.repo_name for r in call["repos"]] == ["repo"]
    # The token was already resolvable when start_host ran (no dial-back race).
    assert fake.token_resolved_at_start is True
    # The workspace (cloned dir) is returned and the host is online + bound.
    assert result.workspace == "/home/omnigent/workspace/repo"
    host = host_store.get_host(result.host_id)
    assert host is not None
    assert host.status == "online"
    assert host.sandbox_provider == "kubernetes"
    assert host.sandbox_id == "omnigent-pod-1"


async def test_launch_entrypoint_provider_cleans_up_on_launch_failure(db_uri: str) -> None:
    """
    A start_host failure tears the sandbox down (by the reserved id) and deletes
    the host row, exactly like the exec path.
    """
    host_store = HostStore(db_uri)

    class _Failing(_EntrypointFakeLauncher):
        def start_host(self, sandbox_id: str, **kwargs: object) -> str:
            raise click.ClickException("pod could not be scheduled")

    fake = _Failing(host_store)
    with pytest.raises(HTTPException) as exc:
        await launch_managed_host(
            config=_injected_config(fake), owner=_OWNER, host_store=host_store
        )
    assert exc.value.status_code == 502
    assert "pod could not be scheduled" in exc.value.detail
    # The reserved sandbox was terminated and no host row survives.
    assert fake.terminated == ["omnigent-pod-1"]
    assert host_store.list_hosts(_OWNER) == []


# ── relaunch_managed_host ───────────────────────────────────


class _ReusedIdFakeLauncher(FakeSandboxLauncher):
    provider: ClassVar[str] = "blaxel"

    def provision(self, name: str) -> str:
        self.provisioned_names.append(name)
        return name


class _OwnerRecordingLauncher(FakeSandboxLauncher):
    def __init__(self, **kwargs: Any) -> None:
        super().__init__(**kwargs)
        self.events: list[tuple[str, str | None]] = []

    def bind_owner(self, owner: str) -> None:
        self.events.append(("bind_owner", owner))

    def provision(self, name: str) -> str:
        self.events.append(("provision", None))
        return super().provision(name)


async def test_launch_binds_owner_before_provision(db_uri: str) -> None:
    host_store = HostStore(db_uri)

    def _register(invocation: HostStartInvocation) -> None:
        host_store.upsert_on_connect(
            host_id=invocation.host_id, name=invocation.host_name, user_id=_OWNER
        )

    fake = _OwnerRecordingLauncher(on_host_start=_register)
    await launch_managed_host(config=_injected_config(fake), owner=_OWNER, host_store=host_store)

    assert fake.events[:2] == [("bind_owner", _OWNER), ("provision", None)]


async def test_relaunch_binds_the_host_owner(db_uri: str) -> None:
    host_store = HostStore(db_uri)
    host_owner = "bob@example.com"

    def _register(invocation: HostStartInvocation) -> None:
        host_store.upsert_on_connect(
            host_id=invocation.host_id, name=invocation.host_name, user_id=host_owner
        )

    fake = _OwnerRecordingLauncher(on_host_start=_register)
    config = _injected_config(fake)
    first = await launch_managed_host(config=config, owner=host_owner, host_store=host_store)
    gen1 = host_store.get_host(first.host_id)
    assert gen1 is not None
    assert gen1.user_id == host_owner

    fake.events.clear()
    await relaunch_managed_host(config=config, host=gen1, host_store=host_store)

    assert fake.events[-2:] == [("bind_owner", host_owner), ("provision", None)]


def test_build_owner_launcher_tolerates_launcher_without_bind_owner() -> None:
    duck = SimpleNamespace(provider="duck")
    entry = SimpleNamespace(launcher_factory=lambda: duck)

    assert build_owner_launcher(entry, None, _OWNER) is duck


async def test_relaunch_rejects_pending_reused_id_then_allows_retry(
    db_uri: str, monkeypatch
) -> None:
    host_store = HostStore(db_uri)

    def _register(invocation: HostStartInvocation) -> None:
        host_store.upsert_on_connect(
            host_id=invocation.host_id,
            name=invocation.host_name,
            user_id=_OWNER,
        )

    fake = _ReusedIdFakeLauncher(on_host_start=_register)
    config = _injected_config(fake)
    first = await launch_managed_host(config=config, owner=_OWNER, host_store=host_store)
    active = host_store.get_host(first.host_id)
    assert active is not None
    assert active.sandbox_id is not None
    assert host_store.detach_stale_managed_sandbox(
        active.host_id,
        sandbox_id=active.sandbox_id,
        expected_updated_at=active.updated_at,
    )
    pending = host_store.get_host(active.host_id)
    assert pending is not None
    terminate = fake.terminate

    def unavailable(sandbox_id):
        raise RuntimeError("provider cleanup unavailable")

    monkeypatch.setattr(fake, "terminate", unavailable)

    with pytest.raises(HTTPException) as exc:
        await relaunch_managed_host(config=config, host=pending, host_store=host_store)

    assert exc.value.status_code == 502
    assert "cleanup failed" in exc.value.detail
    assert len(fake.provisioned_names) == 1
    assert len(fake.host_starts) == 1
    assert fake.terminated == []
    still_pending = host_store.get_host(active.host_id)
    assert still_pending is not None
    assert still_pending.sandbox_id is None
    assert still_pending.terminating_sandbox_id == active.name

    monkeypatch.setattr(fake, "terminate", terminate)
    reaper = ManagedSandboxReaper(host_store=host_store, sandbox_config=config)
    assert await reaper.sweep_once() == 1
    assert fake.terminated == [active.name]
    cleared = host_store.get_host(active.host_id)
    assert cleared is not None
    assert cleared.sandbox_id is None
    assert cleared.terminating_sandbox_id is None

    relaunched = await relaunch_managed_host(config=config, host=cleared, host_store=host_store)
    assert relaunched.host_id == active.host_id
    current = host_store.get_host(active.host_id)
    assert current is not None
    assert current.status == "online"
    assert current.sandbox_id == active.name
    assert current.terminating_sandbox_id is None


async def test_relaunch_rolls_sandbox_generation_under_same_host(db_uri: str) -> None:
    """
    A relaunch terminates the dead generation, provisions a fresh
    sandbox, and re-arms the SAME host row: identity (host_id, name,
    owner) stable, sandbox id rolled, and the NEW token resolving
    while the old one no longer does — a stale token resolving would
    let a dead sandbox's leaked credential impersonate the new host.
    """
    host_store = HostStore(db_uri)

    def _register(invocation: HostStartInvocation) -> None:
        """Simulate the sandbox host connecting over the tunnel."""
        host_store.upsert_on_connect(
            host_id=invocation.host_id,
            name=invocation.host_name,
            user_id=_OWNER,
        )

    fake = FakeSandboxLauncher(on_host_start=_register)
    config = _injected_config(fake)
    first = await launch_managed_host(config=config, owner=_OWNER, host_store=host_store)
    gen1 = host_store.get_host(first.host_id)
    assert gen1 is not None
    gen1_token = fake.host_starts[0].token

    commands_before = len(fake.commands)
    relaunched = await relaunch_managed_host(
        config=config, host=gen1, host_store=host_store, slice_key_enabled=True
    )
    # The relaunch applies the keying its caller derived from the session.
    slice_key = render_host_config_write_command({"host": {"slice_key_enabled": True}})
    assert slice_key in fake.commands[commands_before:]

    # Same identity, new generation: the session's host binding (which
    # references host_id) survives the roll.
    assert relaunched.host_id == first.host_id
    assert relaunched.workspace == "/root/workspace"
    assert fake.terminated == ["sb-fake-1"]
    host = host_store.get_host(first.host_id)
    assert host is not None
    assert host.sandbox_id == "sb-fake-2"
    assert host.name == gen1.name
    assert host.user_id == _OWNER
    # Generation 2 authenticated with a NEW token; generation 1's is
    # revoked by the re-arm (its digest no longer matches anything).
    gen2_token = fake.host_starts[1].token
    assert gen2_token != gen1_token
    resolved = host_store.resolve_launch_token(fake.host_starts[1].host_id, gen2_token)
    assert resolved is not None and resolved.host_id == first.host_id
    assert host_store.resolve_launch_token(fake.host_starts[0].host_id, gen1_token) is None


@pytest.mark.parametrize(
    "connected_then_failed,cleanup_error,pending_cleanup",
    [(False, None, None), (True, None, None), (True, None, "ready"), (True, None, "blocked")]
    + [
        (True, method, None)
        for method in ("get_host", "detach_stale_managed_sandbox", "mark_sandbox_terminated")
    ],
)
async def test_relaunch_failure_keeps_host_row_and_revokes_token(
    db_uri: str,
    monkeypatch,
    connected_then_failed: bool,
    cleanup_error: str | None,
    pending_cleanup,
) -> None:
    """
    A FAILED relaunch must not delete the durable host row — deleting
    it would null the session's host binding (FK SET NULL) and make
    the session permanently unrelaunchable. The new sandbox is torn
    down and the armed token revoked, so nothing of the failed
    generation stays live; a later message retries against the kept
    row.
    """
    host_store = HostStore(db_uri)
    fail_launch = False

    def _register(invocation: HostStartInvocation) -> None:
        """Simulate the sandbox host connecting over the tunnel."""
        if fail_launch:
            monkeypatch.setattr(
                "omnigent.stores.host_store.now_epoch", lambda: gen1.updated_at + 1
            )
        host_store.upsert_on_connect(
            host_id=invocation.host_id,
            name=invocation.host_name,
            user_id=_OWNER,
        )
        if fail_launch:
            host_store.set_offline(invocation.host_id)
            if cleanup_error:
                original = getattr(host_store, cleanup_error)

                def fail_cleanup_once(*args, **kwargs):
                    monkeypatch.setattr(host_store, cleanup_error, original)
                    raise RuntimeError("cleanup database unavailable")

                monkeypatch.setattr(host_store, cleanup_error, fail_cleanup_once)
            raise RuntimeError("Host disconnected during startup")

    fake = FakeSandboxLauncher(on_host_start=_register)
    config = _injected_config(fake)
    first = await launch_managed_host(config=config, owner=_OWNER, host_store=host_store)
    gen1 = host_store.get_host(first.host_id)
    assert gen1 is not None
    if pending_cleanup:
        host_store.set_offline(gen1.host_id)
        gen1 = host_store.get_host(gen1.host_id)
        assert host_store.detach_stale_managed_sandbox(
            gen1.host_id, sandbox_id=gen1.sandbox_id, expected_updated_at=gen1.updated_at
        )
        gen1 = host_store.get_host(gen1.host_id)
    terminate = fake.terminate
    if pending_cleanup == "blocked":

        def fail_termination(sandbox_id):
            raise RuntimeError("provider cleanup unavailable")

        monkeypatch.setattr(fake, "terminate", fail_termination)

    fail_launch = True
    fake.fail_on_host_start = not connected_then_failed
    with pytest.raises(HTTPException) as exc:
        await relaunch_managed_host(config=config, host=gen1, host_store=host_store)

    assert exc.value.status_code == 502
    if pending_cleanup == "blocked":
        assert "cleanup failed" in exc.value.detail
        assert len(fake.provisioned_names) == 1
        assert host_store.get_host(first.host_id).terminating_sandbox_id == "sb-fake-1"
        monkeypatch.setattr(fake, "terminate", terminate)
        with pytest.raises(HTTPException) as exc:
            await relaunch_managed_host(config=config, host=gen1, host_store=host_store)
    if connected_then_failed:
        assert "Host disconnected during startup" in exc.value.detail
    host = host_store.get_host(first.host_id)
    assert host is not None
    if cleanup_error in ("get_host", "detach_stale_managed_sandbox"):
        # Unknown ownership must retain the sandbox for a later recovery attempt.
        assert fake.terminated == ["sb-fake-1"]
        assert host.sandbox_id == "sb-fake-2"
        return
    # Both the dead generation 1 and the failed generation 2 sandboxes
    # were terminated — nothing leaks until the provider lifetime cap.
    assert fake.terminated == ["sb-fake-1", "sb-fake-2"]
    # The row SURVIVES the failure (contrast the first-launch failure
    # tests, which delete it), so the session binding stays relaunchable.
    for invocation in fake.host_starts:
        assert host_store.resolve_launch_token(invocation.host_id, invocation.token) is None


@pytest.mark.parametrize("during_provision", [False, True])
async def test_relaunch_does_not_recreate_deleted_host(
    db_uri: str, during_provision, monkeypatch
) -> None:
    """A relaunch that loses to full teardown cleans up its new sandbox."""
    host_store = HostStore(db_uri)
    host = host_store.register_managed_host(
        host_id="c73ad22fd7be4fe2a62a36b7e0fbcaa8",
        name="managed-deleted-relaunch",
        user_id=_OWNER,
        token="deleted-relaunch-token",
        provider="modal",
        sandbox_id="sb-deleted-old",
        token_expires_at=now_epoch() + 3600,
    )
    fake = FakeSandboxLauncher()
    if during_provision:
        provision = fake.provision

        def delete_during_provision(name):
            host_store.delete_host(host.host_id)
            return provision(name)

        monkeypatch.setattr(fake, "provision", delete_during_provision)
    else:
        host_store.delete_host(host.host_id)

    with pytest.raises(HTTPException) as exc:
        await relaunch_managed_host(
            config=_injected_config(fake),
            host=host,
            host_store=host_store,
        )

    assert exc.value.status_code == 409
    assert fake.terminated == (["sb-deleted-old", "sb-fake-1"] if during_provision else [])
    assert host_store.get_host(host.host_id) is None
    if not during_provision:
        tombstone = host_store.get_host(host.host_id, include_deleted=True)
        assert tombstone is not None and tombstone.sandbox_id == "sb-deleted-old"


async def test_relaunch_rejects_unconfigured_provider(db_uri: str) -> None:
    """
    A provider mismatch (the ``sandbox:`` config changed since launch)
    fails the relaunch with a clear 400 instead of aiming another
    provider's terminate/provision at the recorded sandbox id.
    """
    host_store = HostStore(db_uri)
    host = host_store.register_managed_host(
        host_id="8369cb15e751573a1ee641d5fa09c70a",
        name="managed-mismatch",
        user_id=_OWNER,
        token="tok",
        provider="daytona",
        sandbox_id="dt-1",
        token_expires_at=now_epoch() + 3600,
    )

    fake = FakeSandboxLauncher()  # provider "modal" != row's "daytona"
    with pytest.raises(HTTPException) as exc:
        await relaunch_managed_host(
            config=_injected_config(fake), host=host, host_store=host_store
        )

    assert exc.value.status_code == 400
    assert "daytona" in exc.value.detail
    # Nothing was provisioned or terminated against the mismatched row.
    assert fake.provisioned_names == []
    assert fake.terminated == []


# ── resume_managed_host ─────────────────────────────────────


class _IsloFakeLauncher(FakeSandboxLauncher):
    """Fake launcher carrying Islo's provider label for managed resume tests."""

    provider: ClassVar[str] = "islo"


@pytest.mark.parametrize(
    "workspace_state",
    [
        "ephemeral",
        "persistent",
        "gitfile",
        "dangling_gitfile",
        "malformed_gitfile",
        "malformed_head",
        "no_repo",
        "empty",
        "stale_tmp",
        "unowned_tmp",
        "non_repo",
        "clone_failure",
    ],
)
async def test_resume_agent_sandbox_prepares_recorded_workspace(
    db_uri: str, tmp_path: Path, monkeypatch: pytest.MonkeyPatch, workspace_state: str
) -> None:
    """Wake restores a lost clone and preserves a persistent repository's local work."""
    from omnigent.onboarding.sandboxes.kubernetes import _render_workspace_prep_command

    class _AgentSandboxFakeLauncher(_EntrypointFakeLauncher):
        provider: ClassVar[str] = "agent_sandbox"

    workspace = tmp_path / "home with spaces" / "workspace"
    clone_dir = workspace / "repo"
    temporary = workspace / "repo.tmp"
    staged_clone = temporary / "clone"
    ownership_marker = temporary / ".omnigent-workspace-prep"
    call_log = tmp_path / "calls.log"
    broken_gitfile = workspace_state in {"dangling_gitfile", "malformed_gitfile"}
    malformed_head = workspace_state == "malformed_head"
    repo = (
        parse_repo_workspace("https://github.com/org/repo.git#release/test")
        if workspace_state != "no_repo"
        else None
    )
    monkeypatch.setenv("CALL_LOG", str(call_log))
    monkeypatch.setenv("GIT_CONFIG_GLOBAL", "/dev/null")
    monkeypatch.setenv("GIT_CONFIG_NOSYSTEM", "1")
    monkeypatch.setenv("GIT_ALLOW_PROTOCOL", "file")
    monkeypatch.setenv("GIT_OPTIONAL_LOCKS", "0")

    def _git(*args: str, directory: Path = clone_dir) -> str:
        return subprocess.run(
            ["git", "-C", str(directory), *args], check=True, capture_output=True, text=True
        ).stdout

    if workspace_state in {"persistent", "gitfile"}:
        initial_dir = tmp_path / "main checkout" if workspace_state == "gitfile" else clone_dir
        initial_dir.mkdir(parents=True)
        _git("init", "--initial-branch=main", directory=initial_dir)
        _git("config", "user.name", "Test", directory=initial_dir)
        _git("config", "user.email", "test@example.com", directory=initial_dir)
        _git("remote", "add", "origin", str(tmp_path / "origin.git"), directory=initial_dir)
        (initial_dir / "staged.txt").write_text("original staged\n")
        (initial_dir / "unstaged.txt").write_text("original unstaged\n")
        _git("add", ".", directory=initial_dir)
        _git("commit", "-m", "Initial commit", directory=initial_dir)
        if workspace_state == "gitfile":
            _git("worktree", "add", "-b", "local-work", str(clone_dir), directory=initial_dir)
            before_gitfile = (clone_dir / ".git").read_bytes()
            assert before_gitfile.startswith(b"gitdir: ")
        else:
            _git("checkout", "-b", "local-work")
        (clone_dir / "staged.txt").write_text("staged change\n")
        _git("add", "staged.txt")
        (clone_dir / "unstaged.txt").write_text("unstaged change\n")
        (clone_dir / "untracked.txt").write_text("keep me\n")
        before_branch = _git("branch", "--show-current")
        before_head = _git("rev-parse", "HEAD")
        before_status = _git("status", "--porcelain")
        index_path = clone_dir / _git("rev-parse", "--git-path", "index").strip()
        config_path = clone_dir / _git("rev-parse", "--git-path", "config").strip()
        before_index = index_path.read_bytes()
        before_config = config_path.read_bytes()
        assert set(before_status.splitlines()) == {
            "M  staged.txt",
            " M unstaged.txt",
            "?? untracked.txt",
        }
    elif broken_gitfile:
        clone_dir.mkdir(parents=True)
        backing_dir = tmp_path / "backing git dir"
        gitfile_contents = f"gitdir: {backing_dir}\n"
        if workspace_state == "malformed_gitfile":
            _git("init", "--bare", str(backing_dir), directory=tmp_path)
            gitfile_contents += "unexpected second line\n"
        (clone_dir / ".git").write_text(gitfile_contents)
        (clone_dir / "untracked.txt").write_text("keep me\n")
        temporary.mkdir()
        ownership_marker.touch()
        (temporary / "partial-clone.txt").write_text("keep staging too\n")
        before_files = {path: path.read_bytes() for path in workspace.rglob("*") if path.is_file()}
    elif malformed_head:
        (clone_dir / ".git").mkdir(parents=True)
        (clone_dir / ".git" / "HEAD").write_text("malformed head\n")
        (clone_dir / "untracked.txt").write_text("keep me\n")
        temporary.mkdir()
        (temporary / "partial-clone.txt").write_text("keep this too\n")
        before_files = {path: path.read_bytes() for path in workspace.rglob("*") if path.is_file()}
    elif workspace_state in {"empty", "stale_tmp"}:
        clone_dir.mkdir(parents=True)
        if workspace_state == "stale_tmp":
            temporary.mkdir()
            ownership_marker.touch()
            staged_clone.mkdir()
            (staged_clone / "partial-clone.txt").write_text("interrupted clone\n")
    elif workspace_state == "unowned_tmp":
        temporary.mkdir(parents=True)
        (temporary / "backup.txt").write_text("user backup\n")
    elif workspace_state == "non_repo":
        (clone_dir / ".git").mkdir(parents=True)
        (clone_dir / ".git" / "config").write_text("incomplete repository\n")
        (clone_dir / "untracked.txt").write_text("keep me\n")
        temporary.mkdir()
        (temporary / "partial-clone.txt").write_text("keep this too\n")

    host_store = HostStore(db_uri)
    fake = _AgentSandboxFakeLauncher(host_store)
    fake.can_resume = True
    host = host_store.register_managed_host(
        host_id=uuid.uuid4().hex,
        name="managed-workspace-wake",
        user_id=_OWNER,
        token="old-token",
        provider="agent_sandbox",
        sandbox_id="sb-workspace-wake",
        token_expires_at=now_epoch() + 60,
    )
    captured: dict[str, Any] = {}

    def _start(sandbox_id: str, **kwargs: Any) -> str:
        captured.update(kwargs)
        command = _render_workspace_prep_command(
            str(workspace),
            kwargs["repos"],
            kwargs["server_url"],
            kwargs["host_id"],
        )
        git_command = (
            'if [ "$1" = "-C" ]; then return 128; fi; '
            'test ! -e "${@: -1}"; mkdir -p "${@: -1}/.git"; '
            'printf "ref: refs/heads/release/test\\n" > "${@: -1}/.git/HEAD"; '
            'printf "cloned\\n" > "${@: -1}/tracked.txt"'
        )
        if workspace_state in {
            "persistent",
            "gitfile",
            "dangling_gitfile",
            "malformed_head",
            "non_repo",
        }:
            git_command = 'command git "$@"'
        elif workspace_state == "malformed_gitfile":
            # Model a Git version that accepts this malformed shape so the
            # renderer's deterministic validation, not local Git, decides.
            git_command = 'if [ "$1" = "-C" ]; then return 0; fi; command git "$@"'
        elif workspace_state in {"clone_failure", "unowned_tmp"}:
            git_command += '; printf "clone failed\\n" >&2; return 1'
        script = (
            'python3() { if [ "$1" = "-c" ]; then printf "credentials\\n" >> "$CALL_LOG"; '
            'else command python3 "$@"; fi; }\n'
            'git() { printf "git %s\\n" "$*" >> "$CALL_LOG"; ' + git_command + "; }\n" + command[2]
        )
        subprocess.run(["bash", "-c", script], check=True, capture_output=True, text=True)
        return _EntrypointFakeLauncher.start_host(fake, sandbox_id, **kwargs)

    monkeypatch.setattr(fake, "start_host", _start)
    failure_messages = {
        "gitfile": "has no Git checkout and is not an empty directory; refusing to overwrite it",
        "non_repo": "has no Git checkout and is not an empty directory; refusing to overwrite it",
        "clone_failure": "clone failed",
        "unowned_tmp": "is not owned by workspace prep; refusing to remove it",
    }
    failed = workspace_state in failure_messages or broken_gitfile or malformed_head
    if failed:
        with pytest.raises(HTTPException) as exc:
            await resume_managed_host(
                host.host_id,
                host_store,
                _injected_config(fake),
                repos=[repo] if repo is not None else [],
            )
        assert exc.value.status_code == 502
        cause = exc.value.__cause__
        assert isinstance(cause, subprocess.CalledProcessError)
        assert cause.returncode != 0
        failure_key = "non_repo" if broken_gitfile or malformed_head else workspace_state
        assert failure_messages[failure_key] in cause.stderr
    else:
        await resume_managed_host(
            host.host_id,
            host_store,
            _injected_config(fake),
            repos=[repo] if repo is not None else [],
        )

    assert fake.resumed == ["sb-workspace-wake"]
    assert host_store.is_online(host.host_id) is not failed
    assert workspace.is_dir()
    calls = call_log.read_text().splitlines() if call_log.exists() else []
    git_dir_probe = f"git -C {clone_dir} rev-parse --absolute-git-dir"
    checkout_probe = f"git -C {clone_dir} rev-parse --show-prefix"
    credential_calls = [call for call in calls if call == "credentials"]
    clone_calls = [call for call in calls if call.startswith("git clone ")]
    probe_calls = [call for call in calls if call in {git_dir_probe, checkout_probe}]
    if workspace_state in {"ephemeral", "empty", "stale_tmp", "clone_failure"}:
        assert repo is not None
        assert credential_calls == ["credentials"]
        assert clone_calls == [
            f"git clone --branch release/test --single-branch -- {repo.url} {staged_clone}",
        ]
        assert probe_calls == []
        if workspace_state == "clone_failure":
            assert not clone_dir.exists()
            assert (staged_clone / ".git" / "HEAD").is_file()
            assert ownership_marker.is_file()
        else:
            assert (clone_dir / ".git" / "HEAD").read_text() == "ref: refs/heads/release/test\n"
            assert (clone_dir / "tracked.txt").read_text() == "cloned\n"
            assert not (clone_dir / "partial-clone.txt").exists()
            assert not temporary.exists()
    elif workspace_state == "persistent":
        assert credential_calls == []
        assert clone_calls == []
        assert probe_calls == [git_dir_probe, checkout_probe]
        assert _git("branch", "--show-current") == before_branch == "local-work\n"
        assert _git("rev-parse", "HEAD") == before_head
        assert _git("status", "--porcelain") == before_status
        assert index_path.read_bytes() == before_index
        assert config_path.read_bytes() == before_config
        assert (clone_dir / "staged.txt").read_text() == "staged change\n"
        assert (clone_dir / "unstaged.txt").read_text() == "unstaged change\n"
        assert (clone_dir / "untracked.txt").read_text() == "keep me\n"
    elif workspace_state == "gitfile":
        assert credential_calls == []
        assert clone_calls == []
        assert probe_calls == [git_dir_probe]
        assert _git("branch", "--show-current") == before_branch == "local-work\n"
        assert _git("rev-parse", "HEAD") == before_head
        assert _git("status", "--porcelain") == before_status
        assert index_path.read_bytes() == before_index
        assert config_path.read_bytes() == before_config
        assert (clone_dir / ".git").read_bytes() == before_gitfile
        assert (clone_dir / "staged.txt").read_text() == "staged change\n"
        assert (clone_dir / "unstaged.txt").read_text() == "unstaged change\n"
        assert (clone_dir / "untracked.txt").read_text() == "keep me\n"
    elif broken_gitfile:
        assert credential_calls == []
        assert clone_calls == []
        assert probe_calls == ([] if workspace_state == "malformed_gitfile" else [git_dir_probe])
        assert {
            path: path.read_bytes() for path in workspace.rglob("*") if path.is_file()
        } == before_files
    elif malformed_head:
        assert credential_calls == []
        assert clone_calls == []
        assert probe_calls == [git_dir_probe]
        assert {
            path: path.read_bytes() for path in workspace.rglob("*") if path.is_file()
        } == before_files
    elif workspace_state == "unowned_tmp":
        assert credential_calls == []
        assert clone_calls == []
        assert probe_calls == []
        assert not clone_dir.exists()
        assert (temporary / "backup.txt").read_text() == "user backup\n"
        assert list(temporary.iterdir()) == [temporary / "backup.txt"]
    elif workspace_state == "non_repo":
        assert credential_calls == []
        assert clone_calls == []
        assert probe_calls == [git_dir_probe]
        assert (clone_dir / ".git" / "config").read_text() == "incomplete repository\n"
        assert (clone_dir / "untracked.txt").read_text() == "keep me\n"
        assert (temporary / "partial-clone.txt").read_text() == "keep this too\n"
        assert set(clone_dir.iterdir()) == {clone_dir / ".git", clone_dir / "untracked.txt"}
        assert list((clone_dir / ".git").iterdir()) == [clone_dir / ".git" / "config"]
    else:
        assert calls == []
        assert list(workspace.iterdir()) == []
    assert captured["repos"] == ([repo] if repo is not None else [])


@pytest.mark.parametrize("raw_repo", [None, "https://github.com/org/repo.git#release/test", "bad"])
async def test_run_managed_wake_forwards_recorded_repo(
    monkeypatch: pytest.MonkeyPatch, raw_repo: str | None
) -> None:
    """The session's saved URL supplies wake prep, as it does for a fresh generation."""
    from omnigent.server.routes._sessions import orchestration

    captured: dict[str, object] = {}

    async def _resume(*args: object, **kwargs: object) -> None:
        captured.update(kwargs)

    monkeypatch.setattr("omnigent.server.managed_hosts.resume_managed_host", _resume)
    conv = SimpleNamespace(
        inference_snapshot=None,
        labels={MANAGED_REPO_LABEL_KEY: raw_repo} if raw_repo is not None else {},
        host_id="host_1",
    )
    tracker = ManagedLaunchTracker()
    tracker.begin("conv_1")
    await orchestration._run_managed_wake(
        session_id="conv_1",
        conv=conv,
        sandbox_config=SimpleNamespace(configs=()),
        tracker=tracker,
        conversation_store=SimpleNamespace(get_conversation=lambda _sid: conv),
        host_store=SimpleNamespace(),
        host_registry=None,
        tunnel_registry=None,
    )
    assert captured["repos"] == (
        [parse_repo_workspace(raw_repo)] if raw_repo is not None and raw_repo != "bad" else []
    )
    assert captured["session_id"] == "conv_1"
    assert tracker.get("conv_1") is None


@pytest.mark.parametrize(
    ("resume_preserves_host", "hint"),
    [
        (False, "Sign the sandbox host in again, then retry."),
        (False, None),
        (True, "Sign the sandbox host in again, then retry."),
    ],
)
async def test_wake_rendezvous_reports_sandbox_host_that_cannot_register(
    db_uri: str, monkeypatch: pytest.MonkeyPatch, resume_preserves_host: bool, hint: str | None
) -> None:
    """A message waiting on a wake whose host cannot register is not told it is provisioning."""
    from omnigent.errors import OmnigentError
    from omnigent.server.routes._sessions import orchestration
    from omnigent.server.routes._sessions.helpers import _await_settled_managed_launch
    from tests._helpers.polling import poll_until_async

    host_store = HostStore(db_uri)
    host_signs_in = threading.Event()
    host_signs_in.set()

    def _register(invocation: HostStartInvocation) -> None:
        if host_signs_in.is_set():
            host_store.upsert_on_connect(
                host_id=invocation.host_id, name=invocation.host_name, user_id=_OWNER
            )

    fake = _IsloFakeLauncher(
        on_host_start=_register, can_resume=True, resume_preserves_host=resume_preserves_host
    )
    monkeypatch.setattr(fake, "host_online_failure_hint", lambda _sandbox_id: hint)
    config = _injected_config(fake)
    first = await launch_managed_host(config=config, owner=_OWNER, host_store=host_store)
    # The sandbox keeps running, but its host has lost the login it registers with.
    host_signs_in.clear()
    host_store.set_offline(first.host_id)
    monkeypatch.setattr("omnigent.server.managed_hosts.MANAGED_HOST_ONLINE_TIMEOUT_S", 60)
    monkeypatch.setattr("omnigent.server.managed_hosts.MANAGED_LAUNCH_RENDEZVOUS_TIMEOUT_S", 0.5)
    tracker = ManagedLaunchTracker()
    tracker.begin("conv-wake")
    state = tracker.get("conv-wake")
    assert state is not None
    conv = SimpleNamespace(inference_snapshot=None, labels={}, host_id=first.host_id)
    conversations = SimpleNamespace(get_conversation=lambda _sid: conv)
    with pytest.raises(OmnigentError, match="still provisioning"):
        await _await_settled_managed_launch(state, conv, conversations)

    wake = asyncio.create_task(
        orchestration._run_managed_wake(
            session_id="conv-wake",
            conv=conv,
            sandbox_config=config,
            tracker=tracker,
            conversation_store=conversations,
            host_store=host_store,
            host_registry=None,
            tunnel_registry=None,
        )
    )
    try:
        await poll_until_async(
            lambda: fake.resumed if resume_preserves_host else len(fake.host_starts) == 2
        )
        with pytest.raises(OmnigentError) as error:
            await _await_settled_managed_launch(state, conv, conversations)
    finally:
        wake.cancel()
        with pytest.raises(asyncio.CancelledError):
            await wake
    assert fake.resumed == ["sb-fake-1"]
    assert state.host_online_failure_hint is None
    unconnected = "The host in the session's managed sandbox has not connected to the server"
    assert error.value.message == (
        f"{unconnected} — {hint}" if hint else f"{unconnected} yet; try again shortly"
    )


async def test_host_resume_supported_requires_resumable_matching_launcher(db_uri: str) -> None:
    """The wake gate requires matching provider, sandbox id, and ``can_resume``."""
    host_store = HostStore(db_uri)
    host = host_store.register_managed_host(
        host_id="292a6322075a34e482fde44975da10f3",
        name="managed-resume-gate",
        user_id=_OWNER,
        token="tok-resume-gate",
        provider="islo",
        sandbox_id="sb-resume-gate",
        token_expires_at=now_epoch() + 3600,
    )

    resumable = _IsloFakeLauncher(can_resume=True)
    assert host_resume_supported(host, _injected_config(resumable)) is True

    non_resumable = _IsloFakeLauncher(can_resume=False)
    assert host_resume_supported(host, _injected_config(non_resumable)) is False

    mismatched = FakeSandboxLauncher(can_resume=True)  # provider "modal"
    assert host_resume_supported(host, _injected_config(mismatched)) is False

    no_sandbox = host_store.register_managed_host(
        host_id="0c3d744a455047df9a3c0acf432d08dd",
        name="managed-resume-no-sandbox",
        user_id=_OWNER,
        token="tok-resume-no-sandbox",
        provider="islo",
        sandbox_id="sb-temp",
        token_expires_at=now_epoch() + 3600,
    )
    no_sandbox.sandbox_id = None
    assert host_resume_supported(no_sandbox, _injected_config(resumable)) is False


@pytest.mark.parametrize("session_hook", [False, True], ids=["legacy", "session-aware"])
async def test_resume_managed_host_wakes_same_sandbox_and_refreshes_token(
    db_uri: str, monkeypatch: pytest.MonkeyPatch, session_hook: bool
) -> None:
    """A resumable managed host wakes in place under the same sandbox id."""
    host_store = HostStore(db_uri)

    class _WorkspaceObservingIsloFake(_IsloFakeLauncher):
        def __init__(self, **kwargs: Any) -> None:
            super().__init__(**kwargs)
            self.started_workspaces: list[str] = []

        def start_host(self, *args: Any, **kwargs: Any) -> str:
            workspace = super().start_host(*args, **kwargs)
            self.started_workspaces.append(workspace)
            return workspace

    def _register(invocation: HostStartInvocation) -> None:
        """Simulate the sandbox host reconnecting over the tunnel."""
        host_store.upsert_on_connect(
            host_id=invocation.host_id,
            name=invocation.host_name,
            user_id=_OWNER,
        )

    fake = _WorkspaceObservingIsloFake(on_host_start=_register, can_resume=True)
    config = _injected_config(fake)
    first = await launch_managed_host(config=config, owner=_OWNER, host_store=host_store)
    host = host_store.get_host(first.host_id)
    assert host is not None
    assert host.sandbox_provider == "islo"
    assert host.sandbox_id == "sb-fake-1"
    first_token = fake.host_starts[0].token

    host_store.set_offline(first.host_id)
    assert host_resume_supported(host_store.get_host(first.host_id), config) is True
    session_ids: list[str] = []
    if session_hook:
        monkeypatch.setattr(fake, "set_session_id", session_ids.append, raising=False)

    await resume_managed_host(
        first.host_id,
        host_store,
        config,
        session_id="session-wake",
        repos=[parse_repo_workspace("https://github.com/org/repo.git#main")],
    )

    assert session_ids == (["session-wake"] if session_hook else [])
    assert fake.resumed == ["sb-fake-1"]
    assert fake.started_workspaces == ["/root/workspace", "/root/workspace"]
    assert len(fake.provisioned_names) == 1
    woke = host_store.get_host(first.host_id)
    assert woke is not None
    assert woke.status == "online"
    assert woke.sandbox_provider == "islo"
    assert woke.sandbox_id == "sb-fake-1"
    second_token = fake.host_starts[1].token
    assert second_token != first_token
    assert host_store.resolve_launch_token(fake.host_starts[0].host_id, first_token) is None
    resolved = host_store.resolve_launch_token(fake.host_starts[1].host_id, second_token)
    assert resolved is not None and resolved.host_id == first.host_id


async def test_resume_managed_host_forwards_on_stage(db_uri: str) -> None:
    """A wake reports launch-pipeline stages through ``on_stage``.

    Parity with the fresh-launch path (``_register_and_start_host``): base
    ``start_host`` emits ``"starting"`` before it execs the host, so a wake
    with an observer must surface at least that stage rather than leaving the
    caller on a single frozen ``"provisioning"`` band for the whole resume.
    """
    host_store = HostStore(db_uri)

    def _register(invocation: HostStartInvocation) -> None:
        host_store.upsert_on_connect(
            host_id=invocation.host_id,
            name=invocation.host_name,
            user_id=_OWNER,
        )

    fake = _IsloFakeLauncher(on_host_start=_register, can_resume=True)
    config = _injected_config(fake)
    first = await launch_managed_host(config=config, owner=_OWNER, host_store=host_store)
    host_store.set_offline(first.host_id)

    stages: list[str] = []
    await resume_managed_host(first.host_id, host_store, config, on_stage=stages.append)

    assert fake.resumed == ["sb-fake-1"]
    assert "starting" in stages


async def test_resume_threads_agent_name_to_classifying_start_host(db_uri: str) -> None:
    """
    A wake re-stamps the runner's classifier.

    The resume rebuilds the runner from scratch under the same sandbox id, so a
    classifier the first launch stamped is NOT carried over by the provider. If
    the wake omits it, the woken runner comes back unclassified, the admission
    policy that selects on the label stops matching, and the runner silently
    loses the credential the label exists to attract.
    """
    host_store = HostStore(db_uri)

    def _register(invocation: HostStartInvocation) -> None:
        host_store.upsert_on_connect(
            host_id=invocation.host_id, name=invocation.host_name, user_id=_OWNER
        )

    fake = _ClassifyingFakeSandboxLauncher(on_host_start=_register, can_resume=True)
    config = _injected_config(fake)
    first = await launch_managed_host(
        config=config, owner=_OWNER, host_store=host_store, agent_name="code-reviewer"
    )
    host_store.set_offline(first.host_id)

    await resume_managed_host(first.host_id, host_store, config, agent_name="code-reviewer")

    assert fake.resumed == ["sb-fake-1"]
    assert fake.agent_names == ["code-reviewer", "code-reviewer"]


async def test_resume_never_passes_agent_name_to_a_non_classifying_launcher(
    db_uri: str,
) -> None:
    """
    The wake gates on the capability, not on the value.

    An exec-model launcher has no ``agent_name`` keyword, so a wake that reached
    it with one would raise ``TypeError`` and 502. The wake succeeding proves the
    keyword was omitted.
    """
    host_store = HostStore(db_uri)

    def _register(invocation: HostStartInvocation) -> None:
        host_store.upsert_on_connect(
            host_id=invocation.host_id, name=invocation.host_name, user_id=_OWNER
        )

    fake = _IsloFakeLauncher(on_host_start=_register, can_resume=True)
    config = _injected_config(fake)
    first = await launch_managed_host(config=config, owner=_OWNER, host_store=host_store)
    host_store.set_offline(first.host_id)

    await resume_managed_host(first.host_id, host_store, config, agent_name="code-reviewer")

    assert fake.resumed == ["sb-fake-1"]
    assert host_store.get_host(first.host_id) is not None


async def test_resume_without_a_classifier_leaves_the_woken_runner_unstamped(
    db_uri: str,
) -> None:
    """No resolved name means the classifying launcher is told nothing to stamp."""
    host_store = HostStore(db_uri)

    def _register(invocation: HostStartInvocation) -> None:
        host_store.upsert_on_connect(
            host_id=invocation.host_id, name=invocation.host_name, user_id=_OWNER
        )

    fake = _ClassifyingFakeSandboxLauncher(on_host_start=_register, can_resume=True)
    config = _injected_config(fake)
    first = await launch_managed_host(config=config, owner=_OWNER, host_store=host_store)
    host_store.set_offline(first.host_id)

    await resume_managed_host(first.host_id, host_store, config)

    assert fake.agent_names == [None, None]


@pytest.mark.parametrize("single_flight", [False, True], ids=["default", "lease-enabled"])
async def test_resume_managed_host_force_wakes_fresh_online_row(
    db_uri: str, single_flight: bool
) -> None:
    """A local missing-tunnel wake can bypass stale cross-replica DB freshness."""
    host_store = HostStore(db_uri)

    def _register(invocation: HostStartInvocation) -> None:
        host_store.upsert_on_connect(
            host_id=invocation.host_id,
            name=invocation.host_name,
            user_id=_OWNER,
            managed_token=invocation.token,
        )

    host_store.register_managed_host(
        host_id="62d4405ba38711fe34bebfeb5a7adaf2",
        name="managed-resume-force",
        user_id=_OWNER,
        token="tok-resume-force",
        provider="islo",
        sandbox_id="sb-resume-force",
        token_expires_at=now_epoch() + 3600,
    )
    host_store.upsert_on_connect(
        host_id="62d4405ba38711fe34bebfeb5a7adaf2",
        name="managed-resume-force",
        user_id=_OWNER,
    )
    assert host_store.is_online("62d4405ba38711fe34bebfeb5a7adaf2") is True
    fake = _IsloFakeLauncher(on_host_start=_register, can_resume=True)

    features = {Feature.MANAGED_RESUME_SINGLE_FLIGHT} if single_flight else set()
    with serving_features(features):
        await resume_managed_host(
            "62d4405ba38711fe34bebfeb5a7adaf2", host_store, _injected_config(fake), force=True
        )

    assert fake.resumed == ["sb-resume-force"]
    assert len(fake.host_starts) == 1
    assert (
        host_store.resolve_launch_token("62d4405ba38711fe34bebfeb5a7adaf2", "tok-resume-force")
        is None
    )
    resolved = host_store.resolve_launch_token(
        "62d4405ba38711fe34bebfeb5a7adaf2", fake.host_starts[0].token
    )
    assert resolved is not None and resolved.host_id == "62d4405ba38711fe34bebfeb5a7adaf2"


class _StatusIsloFake(_IsloFakeLauncher):
    """Islo fake whose provider status is scripted, and whose resume can be held open."""

    def __init__(self, *, running: bool | Exception | None, **kwargs: Any) -> None:
        super().__init__(**kwargs)
        self.running = running
        self.status_calls = 0
        self.resume_entered = threading.Event()
        self.resume_gate: threading.Event | None = None

    def is_running(self, sandbox_id: str) -> bool | None:
        del sandbox_id
        self.status_calls += 1
        if isinstance(self.running, Exception):
            raise self.running
        return self.running

    def resume(self, sandbox_id: str) -> None:
        self.resume_entered.set()
        if self.resume_gate is not None:
            assert self.resume_gate.wait(10)
        super().resume(sandbox_id)


@pytest.fixture
def resume_single_flight() -> Iterator[set[Feature]]:
    """Serve ``managed_resume_single_flight`` on; discard it from the set to turn it off live."""
    with serving_features({Feature.MANAGED_RESUME_SINGLE_FLIGHT}) as active:
        yield active


def _register_sleeping_host(host_store: HostStore, host_id: str, *, online: bool = False) -> Host:
    """A managed Islo host whose row reads offline, as after an idle stop, or *online*.

    The row is written a second early, so any heartbeat the test causes is newer.
    """
    import omnigent.stores.host_store as hosts

    observed_at = now_epoch() - 1
    with pytest.MonkeyPatch.context() as clock:
        clock.setattr(hosts, "now_epoch", lambda: observed_at)
        host_store.register_managed_host(
            host_id=host_id,
            name="managed-resume-" + host_id[:6],
            user_id=_OWNER,
            token="tok-" + host_id[:6],
            provider="islo",
            sandbox_id="sb-" + host_id[:6],
            token_expires_at=now_epoch() + 3600,
        )
        if online:
            host_store.upsert_on_connect(
                host_id=host_id, name="managed-resume-" + host_id[:6], user_id=_OWNER
            )
    host = host_store.get_host(host_id)
    assert host is not None and host_store.is_online(host_id) is online
    return host


def _connect_on_start(host_store: HostStore) -> Callable[[HostStartInvocation], None]:
    """Simulate a started host reconnecting over the tunnel with its new token."""

    def _register(invocation: HostStartInvocation) -> None:
        host_store.upsert_on_connect(
            host_id=invocation.host_id,
            name=invocation.host_name,
            user_id=_OWNER,
            managed_token=invocation.token,
        )

    return _register


def _record_host_reads(monkeypatch: pytest.MonkeyPatch, host_store: HostStore) -> list[float]:
    """Record when *host_store* reads a host row, as a wake waiting on another replica does."""
    reads: list[float] = []
    original = host_store.get_host

    def _read(host_id: str, *, include_deleted: bool = False) -> Host | None:
        reads.append(time.monotonic())
        return original(host_id, include_deleted=include_deleted)

    monkeypatch.setattr(host_store, "get_host", _read)
    return reads


@pytest.mark.parametrize(
    ("running", "row_online", "resumed"),
    [
        # Automatic recovery requires a confirmed stopped sandbox, even with a stale row.
        (True, True, False),
        (True, False, False),
        # A confirmed stop permits recovery despite a still-fresh heartbeat.
        (False, True, True),
        (None, True, False),
        (click.ClickException("status lookup failed"), True, False),
    ],
    ids=[
        "running-online-skips",
        "running-offline-skips",
        "fresh-row-stopped-resumes",
        "unknown-defers",
        "lookup-error-defers",
    ],
)
@pytest.mark.parametrize("single_flight", [False, True], ids=["legacy", "coordinated"])
async def test_requestless_resume_requires_a_confirmed_stop_when_coordinated(
    db_uri: str,
    running: bool | Exception | None,
    row_online: bool,
    resumed: bool,
    single_flight: bool,
    resume_single_flight: set[Feature],
) -> None:
    """Automatic recovery preserves running or unknown hosts only while coordination is on."""
    if not single_flight:
        resume_single_flight.discard(Feature.MANAGED_RESUME_SINGLE_FLIGHT)
        resumed = True
    host_store = HostStore(db_uri)
    host = _register_sleeping_host(
        host_store, "7a1c0e44b2d94f6a8e3b5c7d9f1a2b3c", online=row_online
    )
    fake = _StatusIsloFake(
        running=running, on_host_start=_connect_on_start(host_store), can_resume=True
    )

    await resume_managed_host(
        host.host_id, host_store, _injected_config(fake), force=True, skip_if_running=True
    )

    # A resume re-arms the row for the token its restarted host presents; a skip keeps
    # the sleeping host's token.
    original = "tok-" + host.host_id[:6]
    assert (host_store.resolve_launch_token(host.host_id, original) is None) is resumed
    if resumed:
        (started,) = fake.host_starts
        assert host_store.resolve_launch_token(host.host_id, started.token) is not None
        assert host_store.is_online(host.host_id) is True
    # The wake finished its lease, so the next wake can claim it.
    current = host_store.get_host(host.host_id)
    assert current is not None
    assert host_store.claim_managed_recovery(current, "next", lease=MANAGED_RESUME_LEASE) is True


@pytest.mark.parametrize(
    ("caller", "single_flight"),
    [
        ("request-joins-wake", True),
        ("timer-starts-wake", True),
        ("timer-starts-wake", False),
        ("timer-after-tunnel-teardown", True),
    ],
    ids=[
        "request-joins-wake",
        "timer-starts-wake-on",
        "timer-starts-wake-off",
        "timer-after-tunnel-teardown",
    ],
)
async def test_waking_a_running_host_with_no_live_tunnel_here_resumes_it(
    db_uri: str,
    monkeypatch: pytest.MonkeyPatch,
    resume_single_flight: set[Feature],
    caller: str,
    single_flight: bool,
) -> None:
    """A wake resumes a running host this replica has no live tunnel to, as with the flag off.

    A timer's wake that finds this replica's stale tunnel resumes it, even once the tunnel's
    own teardown has removed it: that tunnel's heartbeats kept the row online. A side chat's
    request that joins a timer's wake that skipped a host live elsewhere still gets it
    resumed; recovery passes no request on, so its routing key doesn't guard the source's wake.
    """
    from starlette.requests import Request

    from omnigent.errors import ErrorCode, OmnigentError
    from omnigent.host.frames import HostHelloFrame
    from omnigent.server.host_registry import HostRegistry
    from omnigent.server.routes import sessions as sessions_module
    from omnigent.server.routes._sessions import orchestration
    from omnigent.stores.conversation_store import (
        SIDE_CHAT_LABEL_KEY,
        SIDE_CHAT_SOURCE_LABEL_KEY,
    )

    if not single_flight:
        resume_single_flight.discard(Feature.MANAGED_RESUME_SINGLE_FLIGHT)
    monkeypatch.setattr(sessions_module, "_HOST_RELAUNCH_RUNNER_CONNECT_TIMEOUT_S", 0.2)
    host_store = HostStore(db_uri)
    conv_store = SqlAlchemyConversationStore(db_uri)
    host = _register_sleeping_host(host_store, "6d8f0a2c4e1b4d3f5a7c9e1b3d5f7a9c", online=True)
    registry = HostRegistry()

    def _connect_tunnel() -> None:
        registry.register(
            host.host_id,
            SimpleNamespace(),  # type: ignore[arg-type]
            HostHelloFrame(version="0.1.0", frame_protocol_version=1, name=host.name),
            owner=_OWNER,
        )

    if caller in ("timer-starts-wake", "timer-after-tunnel-teardown"):
        # The row is still fresh, but this replica's tunnel to the host has gone silent.
        _connect_tunnel()
        tunnel = registry.get(host.host_id)
        assert tunnel is not None
        tunnel.last_frame_at = time.time() - 3600
    source = conv_store.create_conversation(
        agent_id=None, host_id=host.host_id, workspace="/root/workspace"
    )
    conv_store.set_runner_id(source.id, "runner-gone")
    side_chat = conv_store.fork_conversation(
        source.id,
        extra_labels={SIDE_CHAT_LABEL_KEY: "1", SIDE_CHAT_SOURCE_LABEL_KEY: source.id},
    )
    fake = _StatusIsloFake(
        running=True, on_host_start=_connect_on_start(host_store), can_resume=True
    )
    started = record_background_tasks(conv_store, monkeypatch)
    app_state = SimpleNamespace(
        host_store=host_store,
        sandbox_config=_injected_config(fake),
        managed_launches=ManagedLaunchTracker(),
        host_registry=registry,
        tunnel_registry=None,
    )
    timer = orchestration.ensure_runner_connected(
        session_id=source.id,
        conv=source,
        app_state=app_state,
        conversation_store=conv_store,
        runner_router=None,
        unattended=True,
    )
    requestless: asyncio.Task[object] | None = None
    release = threading.Event()
    if caller == "timer-after-tunnel-teardown":
        loop = asyncio.get_running_loop()
        report_running = fake.is_running
        changed = threading.Event()

        def _change_tunnel() -> None:
            registry.deregister(host.host_id)
            changed.set()

        def _status_while_tunnel_changes(sandbox_id: str) -> bool | None:
            # The tunnel closes while recovery awaits the provider's status.
            if not changed.is_set():
                loop.call_soon_threadsafe(_change_tunnel)
                assert changed.wait(5)
            return report_running(sandbox_id)

        fake.is_running = _status_while_tunnel_changes  # type: ignore[method-assign]
    if caller == "request-joins-wake":
        status_calls = 0
        held = threading.Event()
        report_status = fake.is_running

        def _hold_resume_decision(sandbox_id: str) -> bool | None:
            nonlocal status_calls
            status_calls += 1
            if status_calls == 2:
                # With no tunnel here, the timer's wake skips the host the row shows live
                # elsewhere; its skip check waits until the request has joined it.
                held.set()
                assert release.wait(10)
            return report_status(sandbox_id)

        fake.is_running = _hold_resume_decision  # type: ignore[method-assign]
        requestless = asyncio.create_task(timer)
        assert await asyncio.to_thread(held.wait, 10)
        host_reads = _record_host_reads(monkeypatch, host_store)
        waker = orchestration._recover_side_chat_runner_via_source(
            side_chat,
            request=Request({"type": "http", "method": "POST", "path": "/", "headers": []}),
            app_state=app_state,
            conversation_store=conv_store,
            runner_router=None,
            user_id=None,
            permission_store=None,
        )
    else:
        waker = timer
    recovery = asyncio.create_task(waker)
    if requestless is not None:
        # The request reads the host in its stale-tunnel check, then again as it joins the wake.
        await poll_until_async(lambda: len(host_reads) >= 2, timeout_s=5)
        release.set()
    # Without a local tunnel, the caller is sent elsewhere with the flag on or off.
    with pytest.raises(OmnigentError) as exc:
        await asyncio.wait_for(recovery, 10)
    assert exc.value.code == ErrorCode.WRONG_REPLICA
    if requestless is not None:
        await asyncio.gather(requestless, return_exceptions=True)
    await asyncio.gather(*list(orchestration._managed_launch_tasks))

    assert host_store.is_online(host.host_id) is True
    original = "tok-" + host.host_id[:6]
    # Each wake, the joined one too, ran in a task the conversation store started.
    assert {task.get_coro().__name__ for task in started} == {"_run_managed_wake"}
    assert fake.resumed == [host.sandbox_id]
    (started,) = fake.host_starts
    assert host_store.resolve_launch_token(host.host_id, original) is None
    assert host_store.resolve_launch_token(host.host_id, started.token) is not None


@pytest.mark.usefixtures("resume_single_flight")
async def test_timer_preserves_a_host_that_connects_during_its_status_check(
    db_uri: str,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A timer keeps a host that connects during its status check without restarting it."""
    from omnigent.host.frames import HostHelloFrame
    from omnigent.server.host_registry import HostConnection, HostRegistry
    from omnigent.server.routes import sessions as sessions_module
    from omnigent.server.routes._sessions import orchestration

    monkeypatch.setattr(sessions_module, "_HOST_RELAUNCH_RUNNER_CONNECT_TIMEOUT_S", 0.2)
    host_store = HostStore(db_uri)
    conv_store = SqlAlchemyConversationStore(db_uri)
    host = _register_sleeping_host(host_store, "6d8f0a2c4e1b4d3f5a7c9e1b3d5f7a9c", online=True)
    registry = HostRegistry()
    connected_tunnel: HostConnection | None = None
    connected = threading.Event()
    loop = asyncio.get_running_loop()

    def connect() -> None:
        nonlocal connected_tunnel
        connected_tunnel = registry.register(
            host.host_id,
            SimpleNamespace(),  # type: ignore[arg-type]
            HostHelloFrame(version="0.1.0", frame_protocol_version=1, name=host.name),
            owner=_OWNER,
        )
        connected.set()

    class ReconnectingProvider(_StatusIsloFake):
        def is_running(self, sandbox_id: str) -> bool | None:
            if not connected.is_set():
                loop.call_soon_threadsafe(connect)
                assert connected.wait(5)
            return super().is_running(sandbox_id)

    fake = ReconnectingProvider(
        running=True, on_host_start=_connect_on_start(host_store), can_resume=True
    )
    source = conv_store.create_conversation(
        agent_id=None, host_id=host.host_id, workspace="/root/workspace"
    )
    conv_store.set_runner_id(source.id, "runner-gone")
    started = record_background_tasks(conv_store, monkeypatch)
    app_state = SimpleNamespace(
        host_store=host_store,
        sandbox_config=_injected_config(fake),
        managed_launches=ManagedLaunchTracker(),
        host_registry=registry,
        tunnel_registry=None,
    )

    runner_client, recovered = await asyncio.wait_for(
        orchestration.ensure_runner_connected(
            session_id=source.id,
            conv=source,
            app_state=app_state,
            conversation_store=conv_store,
            runner_router=None,
            unattended=True,
        ),
        10,
    )
    await asyncio.gather(*list(orchestration._managed_launch_tasks))

    # The fake host tunnel never brings up a runner within the 0.2 s wait.
    assert runner_client is None
    assert recovered.id == source.id
    assert connected_tunnel is not None
    assert registry.get(host.host_id) is connected_tunnel
    assert host_store.is_online(host.host_id) is True
    assert started == []
    assert fake.resumed == []
    assert fake.host_starts == []
    original = "tok-" + host.host_id[:6]
    assert host_store.resolve_launch_token(host.host_id, original) is not None


@pytest.mark.parametrize(
    ("winner_fails", "row_online", "loser_skip_if_running"),
    [
        # A request's forced wake leaves a host the winner just woke alone.
        (False, False, False),
        # A paused sandbox can keep a fresh row; when the winner fails, that row is no
        # sign of a wake, so the waiting wake resumes the host itself.
        (True, True, True),
    ],
    ids=["winner-wakes-request-loser-stays", "winner-fails-loser-resumes"],
)
@pytest.mark.usefixtures("resume_single_flight")
async def test_two_replicas_waking_one_host_resume_it_once(
    db_uri: str,
    monkeypatch: pytest.MonkeyPatch,
    winner_fails: bool,
    row_online: bool,
    loser_skip_if_running: bool,
) -> None:
    """Two replicas waking one host share its resume lease: the second waits for the first."""
    import omnigent.server.managed_hosts as managed

    monkeypatch.setattr(managed, "MANAGED_HOST_ONLINE_TIMEOUT_S", 1.0)
    monkeypatch.setattr(managed, "_ONLINE_POLL_INTERVAL_S", 0.05)
    first_store = HostStore(db_uri)
    second_store = HostStore(db_uri)
    host = _register_sleeping_host(
        first_store, "3e5f7a9b1c2d4e6f8a0b2c4d6e8f0a1b", online=row_online
    )
    winner = _StatusIsloFake(
        running=False,
        on_host_start=_connect_on_start(first_store),
        can_resume=True,
        fail_on_resume=winner_fails,
    )
    winner.resume_gate = threading.Event()
    loser = _StatusIsloFake(
        running=False, on_host_start=_connect_on_start(second_store), can_resume=True
    )

    first = asyncio.create_task(
        resume_managed_host(
            host.host_id, first_store, _injected_config(winner), force=True, skip_if_running=True
        )
    )
    assert await asyncio.to_thread(winner.resume_entered.wait, 10)
    # The other replica has its own process-local resume lock.
    monkeypatch.setattr(managed, "_resume_locks", {})
    managed._resume_tasks.clear()
    host_reads = _record_host_reads(monkeypatch, second_store)
    second = asyncio.create_task(
        resume_managed_host(
            host.host_id,
            second_store,
            _injected_config(loser),
            force=True,
            skip_if_running=loser_skip_if_running,
        )
    )
    # It reads the host for its claim, then again as it waits for the first replica's resume.
    await poll_until_async(lambda: len(host_reads) >= 2, timeout_s=5)
    assert not second.done()
    winner.resume_gate.set()
    if winner_fails:
        with pytest.raises(HTTPException):
            await first
    else:
        await first
    await asyncio.wait_for(second, 10)

    assert winner.resumed == ([] if winner_fails else [host.sandbox_id])
    assert loser.resumed == ([host.sandbox_id] if winner_fails else [])
    # Exactly one host started, and the token it was given is the one the row accepts.
    (started,) = [*winner.host_starts, *loser.host_starts]
    assert first_store.resolve_launch_token(host.host_id, started.token) is not None
    assert first_store.is_online(host.host_id) is True


@pytest.mark.parametrize(
    ("poll_interval_s", "rendezvous_s"),
    [
        # The waiting wake's next poll comes after the flip: its wait ends there.
        (0.5, None),
        # The shared deadline passes before that poll.
        (30.0, 1.0),
    ],
    ids=["off-during-wait", "off-at-deadline"],
)
async def test_turning_single_flight_off_mid_resume_stops_renewals_and_further_claims(
    db_uri: str,
    monkeypatch: pytest.MonkeyPatch,
    resume_single_flight: set[Feature],
    poll_interval_s: float,
    rendezvous_s: float | None,
) -> None:
    """Off mid-resume, the winner stops renewing but drains; a waiting wake resumes unleased.

    The waiting wake stops polling at its next poll, or at the shared deadline if that comes first.
    """
    import omnigent.server.managed_hosts as managed

    monkeypatch.setattr(managed, "MANAGED_HOST_ONLINE_TIMEOUT_S", 5.0)
    monkeypatch.setattr(managed, "_ONLINE_POLL_INTERVAL_S", poll_interval_s)
    if rendezvous_s is not None:
        monkeypatch.setattr(managed, "MANAGED_LAUNCH_RENDEZVOUS_TIMEOUT_S", rendezvous_s)
    monkeypatch.setattr(managed, "_MANAGED_RECOVERY_HEARTBEAT_S", 0.05)
    first_store = HostStore(db_uri)
    second_store = HostStore(db_uri)
    host = _register_sleeping_host(first_store, "7c9e1a3b5d2f4c6e8a0b2d4f6a8c0e1b")
    host_reads = _record_host_reads(monkeypatch, second_store)
    contender_waiting = threading.Event()
    # Whether single-flight was on at each of the winner's lease renewals.
    renewals: list[bool] = []
    # How many host reads the waiting wake had made when single-flight turned off.
    reads_at_flip: list[int] = []
    original_update = first_store.update_managed_recovery

    def _update(host_id: str, token: str, **kwargs: Any) -> bool:
        updated = original_update(host_id, token, **kwargs)
        if not kwargs.get("finished"):
            renewals.append(Feature.MANAGED_RESUME_SINGLE_FLIGHT in resume_single_flight)
            if contender_waiting.is_set() and not reads_at_flip:
                # Turn it off between two renewals, while the other replica waits.
                resume_single_flight.discard(Feature.MANAGED_RESUME_SINGLE_FLIGHT)
                reads_at_flip.append(len(host_reads))
        return updated

    monkeypatch.setattr(first_store, "update_managed_recovery", _update)
    winner = _StatusIsloFake(
        running=False, on_host_start=_connect_on_start(first_store), can_resume=True
    )
    winner.resume_gate = threading.Event()
    loser = _StatusIsloFake(
        running=False, on_host_start=_connect_on_start(second_store), can_resume=True
    )
    first = asyncio.create_task(
        resume_managed_host(host.host_id, first_store, _injected_config(winner), force=True)
    )
    assert await asyncio.to_thread(winner.resume_entered.wait, 10)
    monkeypatch.setattr(managed, "_resume_locks", {})
    managed._resume_tasks.clear()
    second = asyncio.create_task(
        resume_managed_host(host.host_id, second_store, _injected_config(loser), force=True)
    )
    # Its claim's host read, then its wait's first poll.
    await poll_until_async(lambda: len(host_reads) >= 2, timeout_s=5)
    contender_waiting.set()
    await poll_until_async(lambda: bool(reads_at_flip), timeout_s=5)

    # The waiting wake polls no more and resumes without the lease, rather than failing at
    # the deadline: it reads the host once to resume it and once to see it registered.
    await asyncio.wait_for(second, 10)
    assert len(host_reads) - reads_at_flip[0] == 2
    (started,) = loser.host_starts
    assert loser.resumed == [host.sandbox_id]
    assert first_store.resolve_launch_token(host.host_id, started.token) is not None
    # The winner renewed only while it was on, drains its resume, and finishes its lease.
    winner.resume_gate.set()
    await asyncio.wait_for(first, 10)
    assert renewals and all(renewals)
    assert (winner.resumed, winner.host_starts) == ([host.sandbox_id], [])
    current = second_store.get_host(host.host_id)
    assert current is not None
    assert second_store.claim_managed_recovery(current, "next", lease=MANAGED_RESUME_LEASE)


@pytest.mark.usefixtures("resume_single_flight")
async def test_cancelled_resume_keeps_its_lease_until_the_provider_call_returns(
    db_uri: str,
) -> None:
    """Another replica can't claim a resume whose provider call outlives its cancelled wake."""
    first_store = HostStore(db_uri)
    second_store = HostStore(db_uri)
    host = _register_sleeping_host(first_store, "4c6e8a0b2d4f4a6c8e0a2c4e6a8c0e2a")
    fake = _StatusIsloFake(
        running=False, on_host_start=_connect_on_start(first_store), can_resume=True
    )
    fake.resume_gate = threading.Event()
    wake = asyncio.create_task(
        resume_managed_host(host.host_id, first_store, _injected_config(fake), force=True)
    )
    assert await asyncio.to_thread(fake.resume_entered.wait, 10)

    wake.cancel()
    done, _ = await asyncio.wait({wake}, timeout=0.5)
    assert not done
    assert second_store.claim_managed_recovery(host, "other", lease=MANAGED_RESUME_LEASE) is False
    fake.resume_gate.set()
    with pytest.raises(asyncio.CancelledError):
        await wake

    assert fake.resumed == [host.sandbox_id]
    current = second_store.get_host(host.host_id)
    assert current is not None
    assert second_store.claim_managed_recovery(current, "other", lease=MANAGED_RESUME_LEASE)


@pytest.mark.usefixtures("resume_single_flight")
async def test_wake_cancelled_during_its_claim_leaves_no_held_lease(
    db_uri: str, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A claim that commits after its wake is cancelled is finished; another replica can claim."""
    first_store = HostStore(db_uri)
    second_store = HostStore(db_uri)
    host = _register_sleeping_host(first_store, "6b8d0f2a4c6e4b8d0f2a4c6e8b0d2f4a")
    entered, gate, committed = threading.Event(), threading.Event(), threading.Event()
    original_claim = first_store.claim_managed_recovery

    def _blocked_claim(read: Host, token: str, *, lease: str) -> bool:
        entered.set()
        assert gate.wait(10)
        try:
            return original_claim(read, token, lease=lease)
        finally:
            committed.set()

    monkeypatch.setattr(first_store, "claim_managed_recovery", _blocked_claim)
    fake = _StatusIsloFake(running=False, can_resume=True)
    wake = asyncio.create_task(
        resume_managed_host(host.host_id, first_store, _injected_config(fake), force=True)
    )
    assert await asyncio.to_thread(entered.wait, 10)

    wake.cancel()
    gate.set()
    with pytest.raises(asyncio.CancelledError):
        await wake
    assert await asyncio.to_thread(committed.wait, 10)

    assert fake.resumed == []
    assert second_store.claim_managed_recovery(host, "other", lease=MANAGED_RESUME_LEASE)


@pytest.mark.usefixtures("resume_single_flight")
async def test_resume_claim_on_a_replaced_sandbox_retires_only_the_old_one(
    db_uri: str, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A generation replaced before the claim is retired; the host's new sandbox is left alone."""
    host_store = HostStore(db_uri)
    host = _register_sleeping_host(host_store, "5d4c3b2a1f0e4d9c8b7a6f5e4d3c2b1a")
    old_sandbox = host.sandbox_id
    assert old_sandbox is not None
    original_claim = host_store.claim_managed_recovery

    def _replace_before_claim(read: Host, token: str, *, lease: str) -> bool:
        assert host_store.detach_stale_managed_sandbox(
            read.host_id, sandbox_id=old_sandbox, expected_updated_at=read.updated_at
        )
        assert host_store.bind_sandbox(read.host_id, provider="islo", sandbox_id="sb-new")
        return original_claim(read, token, lease=lease)

    monkeypatch.setattr(host_store, "claim_managed_recovery", _replace_before_claim)
    fake = _StatusIsloFake(running=False, can_resume=True)

    await resume_managed_host(
        host.host_id, host_store, _injected_config(fake), force=True, skip_if_running=True
    )

    assert fake.resumed == []
    assert fake.terminated == [old_sandbox]
    current = host_store.get_host(host.host_id)
    assert current is not None and current.sandbox_id == "sb-new"


@pytest.mark.parametrize(
    "gives_up",
    [None, "claims", "deadline"],
    ids=["winner-registers-ready", "claims-exhausted-fails", "deadline-fails"],
)
@pytest.mark.usefixtures("resume_single_flight")
async def test_wake_that_loses_the_claim_settles_by_whether_the_winners_host_registers(
    db_uri: str, monkeypatch: pytest.MonkeyPatch, gives_up: str | None
) -> None:
    """A losing wake waits out a slow winner, and fails if the host never heartbeats."""
    import omnigent.server.managed_hosts as managed
    from omnigent.server.routes import sessions as sessions_module
    from omnigent.server.routes._sessions import orchestration

    # The winner's resume outlasts the loser's reconnect poll.
    monkeypatch.setattr(sessions_module, "_HOST_RELAUNCH_RUNNER_CONNECT_TIMEOUT_S", 0.2)
    monkeypatch.setattr(managed, "_ONLINE_POLL_INTERVAL_S", 0.05)
    if gives_up == "claims":
        # Each online wait gives up at once, so the wake makes all its claims.
        monkeypatch.setattr(managed, "MANAGED_HOST_ONLINE_TIMEOUT_S", 0.0)
    elif gives_up == "deadline":
        monkeypatch.setattr(managed, "MANAGED_LAUNCH_RENDEZVOUS_TIMEOUT_S", 0.0)
    host_store = HostStore(db_uri)
    conv_store = SqlAlchemyConversationStore(db_uri)
    # A paused sandbox keeps a fresh online row, which isn't a sign of the winner's resume.
    host = _register_sleeping_host(
        host_store, "2b4d6f8a0c1e4a3c5e7a9c1e3a5c7e9b", online=gives_up is not None
    )
    conv = conv_store.create_conversation(
        agent_id=None, host_id=host.host_id, workspace="/root/workspace"
    )
    winner = HostStore(db_uri)
    assert winner.claim_managed_recovery(host, "winner", lease=MANAGED_RESUME_LEASE) is True
    fake = _StatusIsloFake(running=False, can_resume=True)
    tracker = ManagedLaunchTracker()
    tracker.begin(conv.id)
    launch = tracker.get(conv.id)
    assert launch is not None
    host_reads = _record_host_reads(monkeypatch, host_store)

    wake = asyncio.create_task(
        orchestration._run_managed_wake(
            session_id=conv.id,
            conv=conv,
            sandbox_config=_injected_config(fake),
            tracker=tracker,
            conversation_store=conv_store,
            host_store=host_store,
            host_registry=SimpleNamespace(get=lambda _host_id: None),
            tunnel_registry=None,
            skip_if_running=True,
        )
    )
    if gives_up is None:
        # Its host reads span longer than the reconnect poll, so the wait outlasted it.
        await poll_until_async(
            lambda: len(host_reads) >= 2 and host_reads[-1] - host_reads[0] >= 0.5, timeout_s=5
        )
        assert not wake.done()
        # The winner's host registers on its replica, and its resume finishes.
        winner.upsert_on_connect(host_id=host.host_id, name=host.name, user_id=_OWNER)
        assert winner.update_managed_recovery(
            host.host_id, "winner", finished=True, lease=MANAGED_RESUME_LEASE
        )
    await asyncio.wait_for(wake, 10)

    assert launch.settled.is_set() and fake.resumed == []
    assert (launch.error is None) is (gives_up is None)
    if gives_up == "claims":
        # One read per claim, including the forced wake's baseline under the lock.
        assert len(host_reads) == managed._RESUME_CLAIM_ATTEMPTS


@pytest.mark.usefixtures("resume_single_flight")
async def test_wake_that_loses_the_claim_leaves_a_host_that_registers_after_its_wait_alone(
    db_uri: str, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A forced wake whose wait gave up just before the winner's host registered doesn't resume."""
    import omnigent.server.managed_hosts as managed

    # The online wait gives up without a read, so the wake's next host read follows it.
    monkeypatch.setattr(managed, "MANAGED_HOST_ONLINE_TIMEOUT_S", 0.0)
    host_store = HostStore(db_uri)
    host = _register_sleeping_host(host_store, "4c6e8a0b2d1f4e3a5c7e9b1d3f5a7c9e")
    winner = HostStore(db_uri)
    assert winner.claim_managed_recovery(host, "winner", lease=MANAGED_RESUME_LEASE) is True
    original_read = host_store.get_host
    reads = 0

    def _read(host_id: str, *, include_deleted: bool = False) -> Host | None:
        nonlocal reads
        reads += 1
        if reads == 2:
            # The winner's host registers on its replica, and its resume finishes.
            winner.upsert_on_connect(host_id=host_id, name=host.name, user_id=_OWNER)
            assert winner.update_managed_recovery(
                host_id, "winner", finished=True, lease=MANAGED_RESUME_LEASE
            )
        return original_read(host_id, include_deleted=include_deleted)

    monkeypatch.setattr(host_store, "get_host", _read)
    fake = _StatusIsloFake(running=False, can_resume=True)

    await resume_managed_host(host.host_id, host_store, _injected_config(fake), force=True)

    assert (reads, fake.resumed) == (2, [])


@pytest.mark.usefixtures("resume_single_flight")
async def test_forced_wake_that_claims_after_another_replica_recovered_leaves_the_host(
    db_uri: str, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A host another replica recovers between this wake's read and its claim is not restarted."""
    host_store = HostStore(db_uri)
    host = _register_sleeping_host(host_store, "6e8a0c2e4b1d4f3a5c7e9a1c3e5b7d9f")
    other_replica = HostStore(db_uri)
    original_claim = host_store.claim_managed_recovery

    def claim(claimed: Host, token: str, *, lease: str) -> bool:
        # The other replica's wake registers the host and finishes before this claim lands.
        other_replica.upsert_on_connect(host_id=claimed.host_id, name=host.name, user_id=_OWNER)
        return original_claim(claimed, token, lease=lease)

    monkeypatch.setattr(host_store, "claim_managed_recovery", claim)
    fake = _StatusIsloFake(running=False, can_resume=True)

    await resume_managed_host(host.host_id, host_store, _injected_config(fake), force=True)

    assert fake.resumed == []
    assert host_store.resolve_launch_token(host.host_id, "tok-" + host.host_id[:6]) is not None


async def test_single_flight_is_read_at_each_resume_and_off_resumes_as_before(
    db_uri: str, resume_single_flight: set[Feature]
) -> None:
    """On, a request-less wake leaves a running sandbox whose host is live alone. Turned off
    before the next wake, that wake forces the resume as before, with no status call or lease."""
    host_store = HostStore(db_uri)
    host = _register_sleeping_host(host_store, "8a0c2e4a6c8e4a0c2e4a6c8e0a2c4e6a", online=True)
    fake = _StatusIsloFake(
        running=True, on_host_start=_connect_on_start(host_store), can_resume=True
    )
    config = _injected_config(fake)
    original = "tok-" + host.host_id[:6]

    await resume_managed_host(host.host_id, host_store, config, force=True, skip_if_running=True)
    # Left alone: the sleeping host's token still works.
    assert host_store.resolve_launch_token(host.host_id, original) is not None
    assert fake.status_calls == 1

    resume_single_flight.discard(Feature.MANAGED_RESUME_SINGLE_FLIGHT)
    with recorded_statements(db_uri) as statements:
        await resume_managed_host(
            host.host_id, host_store, config, force=True, skip_if_running=True
        )

    # Resumed: the row now accepts only the restarted host's token, and that host registered.
    (started,) = fake.host_starts
    assert host_store.resolve_launch_token(host.host_id, original) is None
    assert host_store.resolve_launch_token(host.host_id, started.token) is not None
    assert host_store.is_online(host.host_id) is True
    assert fake.status_calls == 1
    assert [sql for sql in statements if "preferences" in sql] == []


async def test_resume_managed_host_noops_for_non_resumable_provider(db_uri: str) -> None:
    """Non-resumable providers fall through without mutating the host row."""
    host_store = HostStore(db_uri)
    host_store.register_managed_host(
        host_id="249d058fbcde7b2ce941479cdb8c82d7",
        name="managed-resume-noop",
        user_id=_OWNER,
        token="tok-resume-noop",
        provider="modal",
        sandbox_id="sb-resume-noop",
        token_expires_at=now_epoch() + 3600,
    )
    fake = FakeSandboxLauncher(can_resume=False)

    await resume_managed_host(
        "249d058fbcde7b2ce941479cdb8c82d7", host_store, _injected_config(fake)
    )

    assert fake.resumed == []
    assert fake.host_starts == []
    host = host_store.get_host("249d058fbcde7b2ce941479cdb8c82d7")
    assert host is not None
    assert host.status == "offline"
    assert host.sandbox_id == "sb-resume-noop"
    assert (
        host_store.resolve_launch_token("249d058fbcde7b2ce941479cdb8c82d7", "tok-resume-noop")
        is not None
    )


async def test_resume_managed_host_failure_preserves_existing_row_and_token(db_uri: str) -> None:
    """A failed provider resume leaves the dormant generation unchanged."""
    host_store = HostStore(db_uri)
    host_store.register_managed_host(
        host_id="efbef7dede7be6577770cbb1287992f2",
        name="managed-resume-fail",
        user_id=_OWNER,
        token="tok-resume-fail",
        provider="islo",
        sandbox_id="sb-resume-fail",
        token_expires_at=now_epoch() + 3600,
    )
    fake = _IsloFakeLauncher(can_resume=True, fail_on_resume=True)

    with pytest.raises(HTTPException) as exc:
        await resume_managed_host(
            "efbef7dede7be6577770cbb1287992f2", host_store, _injected_config(fake)
        )

    assert exc.value.status_code == 502
    assert "managed host wake failed" in exc.value.detail
    assert fake.host_starts == []
    host = host_store.get_host("efbef7dede7be6577770cbb1287992f2")
    assert host is not None
    assert host.status == "offline"
    assert host.sandbox_id == "sb-resume-fail"
    assert (
        host_store.resolve_launch_token("efbef7dede7be6577770cbb1287992f2", "tok-resume-fail")
        is not None
    )


async def test_resume_managed_host_propagates_gone_and_preserves_existing_row(
    db_uri: str,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Definitive sandbox loss is delegated without deleting the host identity."""
    host_store = HostStore(db_uri)
    host = host_store.register_managed_host(
        host_id="f359cf76dbd54c8e97568b436688292b",
        name="managed-resume-gone",
        user_id=_OWNER,
        token="tok-resume-gone",
        provider="islo",
        sandbox_id="sb-resume-gone",
        token_expires_at=now_epoch() + 3600,
    )
    host_store.set_offline(host.host_id)
    fake = _IsloFakeLauncher(can_resume=True)

    def _gone(_sandbox_id: str) -> None:
        raise SandboxGoneError("sandbox no longer exists")

    monkeypatch.setattr(fake, "resume", _gone)

    with pytest.raises(SandboxGoneError, match="no longer exists"):
        await resume_managed_host(host.host_id, host_store, _injected_config(fake))

    preserved = host_store.get_host(host.host_id)
    assert preserved is not None
    assert preserved.status == "offline"
    assert preserved.sandbox_id == "sb-resume-gone"
    assert host_store.resolve_launch_token(host.host_id, "tok-resume-gone") is not None
    assert fake.host_starts == []


async def test_resume_managed_host_does_not_resume_detached_generation(
    db_uri: str,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A reaper detach that wins the CAS cleans up the resumed stale generation."""
    host_store = HostStore(db_uri)
    host_id = "ade43acaaaf44af59388dc2109a8557f"
    host_store.register_managed_host(
        host_id=host_id,
        name="managed-resume-race",
        user_id=_OWNER,
        token="tok-resume-race",
        provider="islo",
        sandbox_id="sb-resume-race",
        token_expires_at=now_epoch() + 3600,
    )
    original_rearm = host_store.rearm_managed_host

    def _detach_before_rearm(
        requested_host_id: str,
        *,
        sandbox_id: str,
        expected_updated_at: int,
        token: str,
        token_expires_at: int,
    ) -> Host | None:
        assert host_store.detach_stale_managed_sandbox(
            requested_host_id,
            sandbox_id=sandbox_id,
            expected_updated_at=expected_updated_at,
        )
        return original_rearm(
            requested_host_id,
            sandbox_id=sandbox_id,
            expected_updated_at=expected_updated_at,
            token=token,
            token_expires_at=token_expires_at,
        )

    monkeypatch.setattr(host_store, "rearm_managed_host", _detach_before_rearm)
    fake = _IsloFakeLauncher(can_resume=True)

    await resume_managed_host(host_id, host_store, _injected_config(fake))

    assert fake.resumed == ["sb-resume-race"]
    assert fake.terminated == ["sb-resume-race"]
    detached = host_store.get_host(host_id)
    assert detached is not None
    assert detached.sandbox_id is None
    assert detached.terminating_sandbox_id is None


async def test_resume_managed_host_does_not_recreate_deleted_host(
    db_uri: str,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A wake that loses to full teardown cleans up the resumed sandbox."""
    host_store = HostStore(db_uri)
    host = host_store.register_managed_host(
        host_id="463013d3d38d4096b2404962c48479b1",
        name="managed-deleted-resume",
        user_id=_OWNER,
        token="deleted-resume-token",
        provider="islo",
        sandbox_id="sb-deleted-resume",
        token_expires_at=now_epoch() + 3600,
    )
    host_store.set_offline(host.host_id)
    fake = _IsloFakeLauncher(can_resume=True)

    def _resume(sandbox_id: str) -> None:
        fake.resumed.append(sandbox_id)
        host_store.delete_host(host.host_id)

    monkeypatch.setattr(fake, "resume", _resume)

    with pytest.raises(HTTPException) as exc:
        await resume_managed_host(host.host_id, host_store, _injected_config(fake))

    assert exc.value.status_code == 502
    assert "no longer exists" in exc.value.detail
    assert fake.terminated == ["sb-deleted-resume"]
    assert fake.host_starts == []
    assert host_store.get_host(host.host_id) is None


class _LambdaFakeLauncher(FakeSandboxLauncher):
    """A host-preserving resumable fake under the lambda_microvm provider name."""

    provider: ClassVar[str] = "lambda_microvm"

    def __init__(self, **kwargs: Any) -> None:
        super().__init__(can_resume=True, resume_preserves_host=True, **kwargs)


async def test_resume_preserves_host_keeps_token_and_skips_restart(db_uri: str) -> None:
    """
    A snapshot-preserving provider (Lambda MicroVMs) thaws the whole guest, so
    the wake resumes the sandbox, keeps the launch token the thawed host still
    holds, and never restarts the host.
    """
    host_store = HostStore(db_uri)
    fake = _LambdaFakeLauncher(on_host_start=_registering_host(host_store))
    config = _injected_config(fake)
    first = await launch_managed_host(config=config, owner=_OWNER, host_store=host_store)
    first_token = fake.host_starts[0].token
    host_store.set_offline(first.host_id)

    # The thawed host reconnects on its own with its original token.
    def _resume_then_reconnect(sandbox_id: str) -> None:
        fake.resumed.append(sandbox_id)
        assert host_store.resolve_launch_token(first.host_id, first_token) is not None
        host_store.upsert_on_connect(
            host_id=first.host_id, name="managed-x", user_id=_OWNER, managed_token=first_token
        )

    fake.resume = _resume_then_reconnect  # type: ignore[method-assign]

    await resume_managed_host(first.host_id, host_store, config)

    assert fake.resumed == ["sb-fake-1"]
    assert len(fake.host_starts) == 1
    woke = host_store.get_host(first.host_id)
    assert woke is not None
    assert woke.status == "online"
    assert host_store.resolve_launch_token(first.host_id, first_token) is not None


@pytest.mark.parametrize("stale", [False, True])
@pytest.mark.parametrize("heartbeat", [False, True])
async def test_lambda_forced_wake_preserves_existing_tunnel_liveness(
    db_uri: str, monkeypatch: pytest.MonkeyPatch, stale: bool, heartbeat: bool
) -> None:
    """Exercise the real launcher and SQL claim with only AWS's response stubbed."""
    import boto3
    from botocore.stub import Stubber

    import omnigent.server.managed_hosts as managed
    import omnigent.stores.host_store as hosts
    from omnigent.onboarding.sandboxes.lambda_microvm import LambdaMicroVMSandboxLauncher

    store = HostStore(db_uri)
    host_id = uuid.uuid4().hex
    token = "existing-host-token"
    observed_at = now_epoch() - (hosts.HOST_LIVENESS_TTL_S + 1 if stale else 1)
    with monkeypatch.context() as clock:
        clock.setattr(hosts, "now_epoch", lambda: observed_at)
        store.register_managed_host(
            host_id=host_id,
            name="running-host",
            user_id=_OWNER,
            token=token,
            provider="lambda_microvm",
            sandbox_id="microvm-running",
            token_expires_at=now_epoch() + 3600,
        )
        store.upsert_on_connect(
            host_id=host_id,
            name="running-host",
            user_id=_OWNER,
            managed_token=token,
        )
    launcher = LambdaMicroVMSandboxLauncher(
        image_identifier="arn:aws:lambda:us-east-1:123456789012:microvm-image:test",
        execution_role_arn="arn:aws:iam::123456789012:role/test",
    )
    client = boto3.client(
        "lambda-microvms",
        region_name="us-east-1",
        aws_access_key_id="test",
        aws_secret_access_key="test",
    )
    launcher._client = client
    config = ManagedSandboxDeployment.single(
        ManagedSandboxConfig(
            server_url="https://srv.example.com",
            launcher_factory=lambda: launcher,
            token_ttl_s=3600,
        )
    )
    monkeypatch.setattr(managed, "MANAGED_HOST_ONLINE_TIMEOUT_S", 0.05)
    monkeypatch.setattr(managed, "_ONLINE_POLL_INTERVAL_S", 0.005)

    def after_resume(**kwargs: Any) -> None:
        # The claim has completed. A host on another replica keeps heartbeating
        # over its existing authenticated tunnel; no reconnect is forced.
        claimed = store.get_host(host_id)
        assert claimed is not None and claimed.updated_at == observed_at
        assert claimed.status == "online"
        if heartbeat:
            store.heartbeat(host_id, managed_token=token, token_ttl_s=3600)

    client.meta.events.register("after-call.*.ResumeMicrovm", after_resume)
    with Stubber(client) as stub:
        stub.add_client_error(
            "resume_microvm",
            service_error_code="ConflictException",
            service_message="MicroVM is already running",
            http_status_code=409,
            expected_params={"microvmIdentifier": "microvm-running"},
        )
        if heartbeat:
            await resume_managed_host(host_id, store, config, force=True)
        else:
            with pytest.raises(HTTPException, match="did not come online") as caught:
                await resume_managed_host(host_id, store, config, force=True)
            assert caught.value.status_code == 502
        stub.assert_no_pending_responses()
    current = store.get_host(host_id)
    assert current is not None and current.status == "online"
    assert current.sandbox_id == "microvm-running"
    assert current.updated_at > observed_at if heartbeat else current.updated_at == observed_at
    assert store.resolve_launch_token(host_id, token) is not None


@pytest.mark.parametrize("value", [None, "1", "1800", "0", "1801", "nan", "1.5"])
async def test_managed_online_timeout_environment(
    monkeypatch: pytest.MonkeyPatch, value: str | None
) -> None:
    import omnigent.server.managed_hosts as managed

    name = "OMNIGENT_MANAGED_HOST_ONLINE_TIMEOUT_S"
    monkeypatch.delenv(name, raising=False)
    if value is not None:
        monkeypatch.setenv(name, value)
    if value in {"0", "1801", "nan", "1.5"}:
        with pytest.raises(ValueError, match=name):
            managed._managed_host_online_timeout_s()
    else:
        assert managed._managed_host_online_timeout_s() == (120 if value is None else int(value))


async def test_managed_online_timeout_is_applied_at_startup(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setenv("OMNIGENT_MANAGED_HOST_ONLINE_TIMEOUT_S", "600")
    result = subprocess.run(
        [
            sys.executable,
            "-c",
            "from omnigent.server.managed_hosts import "
            "MANAGED_HOST_ONLINE_TIMEOUT_S, MANAGED_LAUNCH_RENDEZVOUS_TIMEOUT_S; "
            "print(MANAGED_HOST_ONLINE_TIMEOUT_S, MANAGED_LAUNCH_RENDEZVOUS_TIMEOUT_S)",
        ],
        check=True,
        capture_output=True,
        text=True,
    )
    assert result.stdout.strip() == "600 720"


async def test_resume_preserving_host_claims_before_asking_the_provider(
    db_uri: str, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A generation the reaper detached first is never resumed, only released."""
    host_store = HostStore(db_uri)
    host = host_store.register_managed_host(
        host_id="9b1e3c5a7d9f4b2e8c6a4e2c0a8f6d4b",
        name="managed-preserve-race",
        user_id=_OWNER,
        token="tok-preserve-race",
        provider="lambda_microvm",
        sandbox_id="microvm-race",
        token_expires_at=now_epoch() + 3600,
    )
    original_claim = host_store.claim_managed_host_resume

    def _detach_before_claim(
        requested_host_id: str, *, sandbox_id: str, expected_updated_at: int
    ) -> Host | None:
        assert host_store.detach_stale_managed_sandbox(
            requested_host_id, sandbox_id=sandbox_id, expected_updated_at=expected_updated_at
        )
        return original_claim(
            requested_host_id, sandbox_id=sandbox_id, expected_updated_at=expected_updated_at
        )

    monkeypatch.setattr(host_store, "claim_managed_host_resume", _detach_before_claim)
    fake = _LambdaFakeLauncher()

    await resume_managed_host(host.host_id, host_store, _injected_config(fake))

    assert fake.resumed == []
    assert fake.terminated == ["microvm-race"]
    assert fake.host_starts == []


async def test_resume_preserving_host_propagates_gone(db_uri: str) -> None:
    """A VM past its lifetime surfaces as SandboxGoneError so the caller relaunches."""
    host_store = HostStore(db_uri)
    host = host_store.register_managed_host(
        host_id="1f3e5d7c9b2a4f6e8d0c2b4a6f8e0d2c",
        name="managed-preserve-gone",
        user_id=_OWNER,
        token="tok-preserve-gone",
        provider="lambda_microvm",
        sandbox_id="microvm-gone",
        token_expires_at=now_epoch() + 3600,
    )
    fake = _LambdaFakeLauncher()

    def _gone(sandbox_id: str) -> None:
        raise SandboxGoneError(f"Lambda MicroVM '{sandbox_id}' no longer exists")

    fake.resume = _gone  # type: ignore[method-assign]

    with pytest.raises(SandboxGoneError):
        await resume_managed_host(host.host_id, host_store, _injected_config(fake))

    kept = host_store.get_host(host.host_id)
    assert kept is not None and kept.sandbox_id == "microvm-gone"
    assert fake.host_starts == []


# ── terminate_managed_host ──────────────────────────────────


async def test_terminate_managed_host_terminates_and_deletes_row(db_uri: str) -> None:
    """
    Cleanup terminates the provider sandbox and deletes the host row —
    one operation that removes the host from the picker AND revokes
    its launch token.
    """
    fake = FakeSandboxLauncher()
    host_store = HostStore(db_uri)
    host = host_store.register_managed_host(
        host_id="62a91eb065624754c6a6dfb5869dd7e8",
        name="managed-term1",
        user_id=_OWNER,
        token="tok-term-1",
        provider="modal",
        sandbox_id="sb-term-1",
        token_expires_at=now_epoch() + 3600,
    )

    await terminate_managed_host(host, host_store, _injected_config(fake))

    assert fake.terminated == ["sb-term-1"]
    assert host_store.get_host("62a91eb065624754c6a6dfb5869dd7e8") is None
    assert (
        host_store.resolve_launch_token("62a91eb065624754c6a6dfb5869dd7e8", "tok-term-1") is None
    )


class _LogCapturingFakeLauncher(FakeSandboxLauncher):
    """Fake launcher that records log captures in order with terminates."""

    def __init__(
        self,
        *,
        capture_error: Exception | None = None,
        capture_blocks: threading.Event | None = None,
    ) -> None:
        super().__init__()
        self.events: list[tuple[str, str]] = []
        self._capture_error = capture_error
        self._capture_blocks = capture_blocks

    def capture_logs(self, sandbox_id: str) -> str | None:
        self.events.append(("capture", sandbox_id))
        if self._capture_blocks is not None:
            self._capture_blocks.wait()
        if self._capture_error is not None:
            raise self._capture_error
        return "## /tmp/omnigent-host.log\nhost exiting (fatal_connect)"

    def terminate(self, sandbox_id: str) -> None:
        self.events.append(("terminate", sandbox_id))
        super().terminate(sandbox_id)


def _register_capture_host(host_store: HostStore, host_id: str) -> Host:
    return host_store.register_managed_host(
        host_id=host_id,
        name="managed-capture",
        user_id=_OWNER,
        token="tok-capture",
        provider="modal",
        sandbox_id="sb-capture",
        token_expires_at=now_epoch() + 3600,
    )


async def test_terminate_managed_host_capture_logs_logs_before_terminating(
    db_uri: str, caplog: pytest.LogCaptureFixture
) -> None:
    """An opted-in teardown logs the sandbox's log tails, then terminates it."""
    fake = _LogCapturingFakeLauncher()
    host_store = HostStore(db_uri)
    host = _register_capture_host(host_store, "0f7c1e9a2b3d4c5e8f9a0b1c2d3e4f5a")

    with caplog.at_level(logging.ERROR, logger="omnigent.server.managed_hosts"):
        await terminate_managed_host(host, host_store, _injected_config(fake), capture_logs=True)

    assert fake.events == [("capture", "sb-capture"), ("terminate", "sb-capture")]
    assert "Managed sandbox sb-capture logs before teardown" in caplog.text
    assert "host exiting (fatal_connect)" in caplog.text
    assert host_store.get_host(host.host_id) is None


async def test_terminate_managed_host_skips_log_capture_by_default(db_uri: str) -> None:
    """Teardown without ``capture_logs`` never reads the sandbox's logs."""
    fake = _LogCapturingFakeLauncher()
    host_store = HostStore(db_uri)
    host = _register_capture_host(host_store, "1a2b3c4d5e6f40718293a4b5c6d7e8f9")

    await terminate_managed_host(host, host_store, _injected_config(fake))

    assert fake.events == [("terminate", "sb-capture")]


async def test_terminate_managed_host_terminates_when_log_capture_fails(db_uri: str) -> None:
    """A failed log read is only diagnostics; the sandbox is still terminated."""
    fake = _LogCapturingFakeLauncher(capture_error=click.ClickException("exec failed"))
    host_store = HostStore(db_uri)
    host = _register_capture_host(host_store, "2b3c4d5e6f7a48129304b5c6d7e8f9a0")

    await terminate_managed_host(host, host_store, _injected_config(fake), capture_logs=True)

    assert fake.events == [("capture", "sb-capture"), ("terminate", "sb-capture")]
    assert host_store.get_host(host.host_id) is None


async def test_terminate_managed_host_terminates_when_log_capture_hangs(
    db_uri: str, monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture
) -> None:
    """A capture that never returns times out and the sandbox is still terminated."""
    monkeypatch.setattr("omnigent.server.managed_hosts.SANDBOX_LOG_CAPTURE_TIMEOUT_S", 0.05)
    release = threading.Event()
    fake = _LogCapturingFakeLauncher(capture_blocks=release)
    host_store = HostStore(db_uri)
    host = _register_capture_host(host_store, "4d5e6f7a8b9c40d1a2b3c4d5e6f7a8b9")

    try:
        with caplog.at_level(logging.WARNING, logger="omnigent.server.managed_hosts"):
            await terminate_managed_host(
                host, host_store, _injected_config(fake), capture_logs=True
            )
    finally:
        release.set()

    assert fake.events == [("capture", "sb-capture"), ("terminate", "sb-capture")]
    assert "Timed out after 0.05s capturing logs from managed sandbox sb-capture" in caplog.text
    assert host_store.get_host(host.host_id) is None


async def test_terminate_managed_host_cleans_active_and_pending_generations(db_uri: str) -> None:
    """Full host teardown best-effort terminates both persisted sandbox ids."""
    fake = FakeSandboxLauncher()
    host_store = HostStore(db_uri)
    host_id = "b63810fdd86a4f04988b3e53a930ad08"
    original = host_store.register_managed_host(
        host_id=host_id,
        name="managed-term-both",
        user_id=_OWNER,
        token="tok-term-old",
        provider="modal",
        sandbox_id="sb-term-old",
        token_expires_at=now_epoch() + 3600,
    )
    assert host_store.detach_stale_managed_sandbox(
        host_id,
        sandbox_id="sb-term-old",
        expected_updated_at=original.updated_at,
    )
    replaced = host_store.replace_managed_host_sandbox(
        host_id=host_id,
        user_id=_OWNER,
        token="tok-term-new",
        provider="modal",
        sandbox_id="sb-term-new",
        token_expires_at=now_epoch() + 3600,
    )
    assert replaced is not None
    host = host_store.get_host(host_id)
    assert host is not None

    await terminate_managed_host(host, host_store, _injected_config(fake))

    assert fake.terminated == ["sb-term-new", "sb-term-old"]
    assert host_store.get_host(host_id) is None


async def test_terminate_managed_host_targets_latest_registered_generation(db_uri: str) -> None:
    """A stale teardown snapshot removes and terminates the current generation."""
    fake = FakeSandboxLauncher()
    host_store = HostStore(db_uri)
    stale = host_store.register_managed_host(
        host_id="5233b41530ed474f9860ecf3acfc9131",
        name="managed-term-current",
        user_id=_OWNER,
        token="tok-term-old",
        provider="modal",
        sandbox_id="sb-term-old",
        token_expires_at=now_epoch() + 3600,
    )
    updated = host_store.replace_managed_host_sandbox(
        host_id=stale.host_id,
        user_id=stale.user_id,
        token="tok-term-new",
        provider="modal",
        sandbox_id="sb-term-new",
        token_expires_at=now_epoch() + 3600,
    )
    assert updated is not None

    await terminate_managed_host(stale, host_store, _injected_config(fake))

    assert fake.terminated == ["sb-term-new"]
    assert host_store.get_host(stale.host_id) is None


async def test_terminate_managed_host_deletes_row_before_provider_call(
    db_uri: str,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Provider teardown runs only after the host can no longer be relaunched."""
    fake = FakeSandboxLauncher()
    host_store = HostStore(db_uri)
    host = host_store.register_managed_host(
        host_id="af48b60a7afb4c0696709403116c30c6",
        name="managed-delete-first",
        user_id=_OWNER,
        token="tok-delete-first",
        provider="modal",
        sandbox_id="sb-delete-first",
        token_expires_at=now_epoch() + 3600,
    )

    def _terminate(sandbox_id: str) -> None:
        assert host_store.get_host(host.host_id) is None
        fake.terminated.append(sandbox_id)

    monkeypatch.setattr(fake, "terminate", _terminate)

    await terminate_managed_host(host, host_store, _injected_config(fake))

    assert fake.terminated == ["sb-delete-first"]


async def test_terminate_managed_host_retries_tombstone_after_terminate_fails(
    db_uri: str, monkeypatch: pytest.MonkeyPatch
) -> None:
    """
    A provider failure does not block logical deletion, and the persisted
    sandbox id is retried by the existing reaper.
    """
    fake = FakeSandboxLauncher()
    original_terminate = fake.terminate

    def _explode(sandbox_id: str) -> None:
        """Simulate a provider API failure during termination."""
        raise click.ClickException("provider unavailable")

    monkeypatch.setattr(fake, "terminate", _explode)
    host_store = HostStore(db_uri)
    host = host_store.register_managed_host(
        host_id="057e7fa3f1cdb40c0ec393a3d42affc7",
        name="managed-term2",
        user_id=_OWNER,
        token="tok-term-2",
        provider="modal",
        sandbox_id="sb-term-2",
        token_expires_at=now_epoch() + 3600,
    )

    await terminate_managed_host(host, host_store, _injected_config(fake))

    assert host_store.get_host("057e7fa3f1cdb40c0ec393a3d42affc7") is None
    assert (
        host_store.resolve_launch_token("057e7fa3f1cdb40c0ec393a3d42affc7", "tok-term-2") is None
    )
    tombstones = [
        host
        for _, host in host_store.list_current_managed_sandbox_hosts_page(
            after=None,
            limit=10,
        )
    ]
    assert len(tombstones) == 1
    assert tombstones[0].deleted_at is not None
    assert tombstones[0].sandbox_id == "sb-term-2"

    monkeypatch.setattr(fake, "terminate", original_terminate)
    reaper = ManagedSandboxReaper(
        host_store=host_store,
        sandbox_config=_injected_config(fake),
    )
    assert await reaper.sweep_once() == 1
    assert fake.terminated == ["sb-term-2"]
    assert host_store.list_current_managed_sandbox_hosts_page(after=None, limit=10) == []
    assert host_store.list_terminating_managed_sandbox_hosts_page(after=None, limit=10) == []


async def test_terminate_managed_host_retains_only_failed_generation(
    db_uri: str, monkeypatch: pytest.MonkeyPatch
) -> None:
    fake = FakeSandboxLauncher()
    original_terminate = fake.terminate
    host_store = HostStore(db_uri)
    host_id = "9e50e018919e494886b984df0bbec12b"
    original = host_store.register_managed_host(
        host_id=host_id,
        name="managed-term-partial",
        user_id=_OWNER,
        token="tok-term-old-partial",
        provider="modal",
        sandbox_id="sb-term-old-partial",
        token_expires_at=now_epoch() + 3600,
    )
    assert host_store.detach_stale_managed_sandbox(
        host_id,
        sandbox_id="sb-term-old-partial",
        expected_updated_at=original.updated_at,
    )
    host = host_store.replace_managed_host_sandbox(
        host_id=host_id,
        user_id=_OWNER,
        token="tok-term-new-partial",
        provider="modal",
        sandbox_id="sb-term-new-partial",
        token_expires_at=now_epoch() + 3600,
    )
    assert host is not None
    attempts: list[str] = []

    def _terminate(sandbox_id: str) -> None:
        attempts.append(sandbox_id)
        if sandbox_id == "sb-term-new-partial":
            raise click.ClickException("provider unavailable")
        original_terminate(sandbox_id)

    monkeypatch.setattr(fake, "terminate", _terminate)
    await terminate_managed_host(host, host_store, _injected_config(fake))

    assert attempts == ["sb-term-new-partial", "sb-term-old-partial"]
    tombstones = [
        host
        for _, host in host_store.list_current_managed_sandbox_hosts_page(
            after=None,
            limit=10,
        )
    ]
    assert len(tombstones) == 1
    assert tombstones[0].sandbox_id == "sb-term-new-partial"
    assert tombstones[0].terminating_sandbox_id is None

    monkeypatch.setattr(fake, "terminate", original_terminate)
    reaper = ManagedSandboxReaper(
        host_store=host_store,
        sandbox_config=_injected_config(fake),
    )
    assert await reaper.sweep_once() == 1
    assert fake.terminated == ["sb-term-old-partial", "sb-term-new-partial"]
    assert host_store.list_current_managed_sandbox_hosts_page(after=None, limit=10) == []
    assert host_store.list_terminating_managed_sandbox_hosts_page(after=None, limit=10) == []


async def test_terminate_managed_host_skips_mismatched_provider(db_uri: str) -> None:
    """
    A config change between launch and teardown must not aim the new provider's
    terminate at a stale sandbox id. The host becomes invisible and its cleanup
    tombstone remains available if that provider is configured again later.
    """
    fake = FakeSandboxLauncher()  # provider "modal"
    host_store = HostStore(db_uri)
    host = host_store.register_managed_host(
        host_id="487212fd2b157b6ab6a6d6d3ef06ce5b",
        name="managed-term3",
        user_id=_OWNER,
        token="tok-term-3",
        # Row launched under a provider the current config doesn't run.
        provider="acme-cloud",
        sandbox_id="sb-term-3",
        token_expires_at=now_epoch() + 3600,
    )

    await terminate_managed_host(host, host_store, _injected_config(fake))
    # No cross-provider terminate was attempted.
    assert fake.terminated == []
    assert host_store.get_host("487212fd2b157b6ab6a6d6d3ef06ce5b") is None
    assert (
        host_store.resolve_launch_token("487212fd2b157b6ab6a6d6d3ef06ce5b", "tok-term-3") is None
    )

    # config=None behaves the same: host hidden, cleanup retained.
    host2 = host_store.register_managed_host(
        host_id="b114bf90a8fd155ce6007c3bb262aa79",
        name="managed-term4",
        user_id=_OWNER,
        token="tok-term-4",
        provider="modal",
        sandbox_id="sb-term-4",
        token_expires_at=now_epoch() + 3600,
    )
    await terminate_managed_host(host2, host_store, None)
    assert host_store.get_host("b114bf90a8fd155ce6007c3bb262aa79") is None


def test_parse_modal_secrets_thread_to_launcher(monkeypatch: pytest.MonkeyPatch) -> None:
    """
    ``sandbox.modal.secrets`` names reach the launcher constructor —
    the path that injects the deployment's harness LLM credentials
    into every managed sandbox.
    """
    cfg = parse_sandbox_config(
        {
            "provider": "modal",
            "server_url": "https://s.example.com",
            "modal": {"secrets": ["omnigent-llm", "gateway-extras"]},
        }
    )
    assert cfg is not None
    cfg = cfg.default
    fake = FakeSandboxLauncher()
    install_fake_modal_launcher(monkeypatch, fake)
    assert cfg.launcher_factory() is fake
    assert fake.secrets == ["omnigent-llm", "gateway-extras"]
    # secrets without image: the official-image default still applies.
    assert fake.image is None


@pytest.mark.parametrize(
    "secrets",
    [
        "omnigent-llm",  # scalar, not a list
        ["omnigent-llm", 7],  # non-string entry
        ["  "],  # empty name
    ],
)
def test_parse_modal_secrets_malformed_fails_loud(secrets: object) -> None:
    """A present-but-malformed secrets value stops startup with the key named."""
    with pytest.raises(ValueError, match=r"sandbox\.modal\.secrets"):
        parse_sandbox_config(
            {
                "provider": "modal",
                "server_url": "https://s.example.com",
                "modal": {"secrets": secrets},
            }
        )


# ── multi-provider sandbox config ──────────────────────────────────────


def test_parse_multi_provider_offers_every_provider() -> None:
    """
    A ``providers:`` list configures several providers side by side, each
    carrying its own provider name and TTL.
    """
    config = parse_sandbox_config(
        {
            "server_url": "https://s.example.com",
            "providers": [{"provider": "modal"}, {"provider": "daytona"}],
        }
    )
    assert config is not None
    assert config.default.provider == "modal"
    assert config.default.token_ttl_s == MODAL_MANAGED_TOKEN_TTL_S
    assert config.managed_launch_supported is True
    assert config.launchable_providers() == ("modal", "daytona")
    # Each entry carries its own provider name and TTL, not the first's.
    assert [entry.provider for entry in config.offered()] == ["modal", "daytona"]
    assert config.offered()[1].token_ttl_s == DAYTONA_MANAGED_TOKEN_TTL_S


def test_parse_single_provider_still_offers_itself() -> None:
    """
    The scalar shape wraps into a one-provider deployment that reads
    through the plural accessors.
    """
    config = parse_sandbox_config({"provider": "modal", "server_url": "https://s.example.com"})
    assert config is not None
    entry = config.default
    assert config.offered() == (entry,)
    assert config.launchable_providers() == ("modal",)
    assert config.for_provider(None) is entry
    assert config.for_provider("modal") is entry
    assert config.for_provider("daytona") is None


def test_deployment_rejects_empty_configs() -> None:
    """
    The 'never empty' invariant the accessors rely on is enforced at
    construction, so a direct constructor can't slip past the parser's
    non-empty check and later IndexError inside ``default``.
    """
    with pytest.raises(ValueError, match="at least one provider config"):
        ManagedSandboxDeployment(configs=())


def test_parse_multi_provider_shares_top_level_keys() -> None:
    """
    Shared server, host, and token settings apply to every entry.
    """
    host_config: dict[str, object] = {"telemetry": {"enabled": False}}
    config = parse_sandbox_config(
        {
            "server_url": "https://s.example.com",
            "host_config": host_config,
            "token_ttl_s": 3600,
            "providers": [{"provider": "modal"}, {"provider": "e2b"}],
        }
    )
    assert config is not None
    for entry in config.offered():
        assert entry.server_url == "https://s.example.com"
        assert entry.host_config == host_config
        assert entry.token_ttl_s == 3600


def test_parse_multi_provider_token_ttl_overrides_shared_value() -> None:
    config = parse_sandbox_config(
        {
            "server_url": "https://s.example.com",
            "token_ttl_s": 3600,
            "providers": [
                {"provider": "modal", "token_ttl_s": 600},
                {"provider": "daytona", "token_ttl_s": None},
                {"provider": "blaxel", "token_ttl_s": None, "blaxel": {"ttl": "24h"}},
            ],
        }
    )
    assert config is not None
    assert [entry.token_ttl_s for entry in config.offered()] == [
        600,
        DAYTONA_MANAGED_TOKEN_TTL_S,
        blaxel_managed_token_ttl_s("24h"),
    ]


def test_parse_multi_provider_validates_provider_blocks() -> None:
    """
    A per-provider block inside an entry validates as it does in the
    scalar shape: a malformed value fails startup, not a launch.
    """
    with pytest.raises(ValueError, match=re.escape("sandbox.modal.image")):
        parse_sandbox_config(
            {
                "server_url": "https://s.example.com",
                "providers": [{"provider": "modal", "modal": {"image": 17}}],
            }
        )


def test_parse_multi_provider_excludes_staged_providers_from_choices() -> None:
    """
    A staged provider (lakebox parses, then rejects at launch) stays
    configurable but is never offered as a choice.
    """
    config = parse_sandbox_config(
        {
            "server_url": "https://s.example.com",
            "providers": [{"provider": "modal"}, {"provider": "lakebox"}],
        }
    )
    assert config is not None
    assert config.launchable_providers() == ("modal",)
    # Still resolvable by name, so a host launched on it can be torn down.
    assert config.for_provider("lakebox") is not None


def test_parse_multi_provider_default_skips_leading_staged_provider() -> None:
    """
    A staged provider (parse-but-reject) listed first is never the
    default: the default is the first launch-capable entry, so the
    default launcher and ``managed_launch_supported`` agree.
    """
    config = parse_sandbox_config(
        {
            "server_url": "https://s.example.com",
            "providers": [{"provider": "lakebox"}, {"provider": "modal"}],
        }
    )
    assert config is not None
    assert config.managed_launch_supported is True
    # lakebox is first in configured order but cannot launch, so modal
    # backs a provider-less request.
    assert config.default.provider == "modal"
    assert config.for_provider(None) is config.default


def test_parse_multi_provider_default_falls_back_when_none_launchable() -> None:
    """
    A deployment of only staged providers still resolves a default (the
    first entry), rather than raising — teardown of a host launched
    before support was pulled must still find a config.
    """
    config = parse_sandbox_config(
        {
            "server_url": "https://s.example.com",
            "providers": [{"provider": "lakebox"}],
        }
    )
    assert config is not None
    assert config.managed_launch_supported is False
    assert config.default.provider == "lakebox"


@pytest.mark.parametrize(
    ("raw", "message"),
    [
        (
            {
                "server_url": "https://s.example.com",
                "provider": "modal",
                "providers": [{"provider": "e2b"}],
            },
            "not both",
        ),
        ({"server_url": "https://s.example.com", "providers": []}, "non-empty list"),
        ({"server_url": "https://s.example.com", "providers": "modal"}, "non-empty list"),
        ({"server_url": "https://s.example.com", "providers": ["modal"]}, "must be a mapping"),
        (
            {
                "server_url": "https://s.example.com",
                "providers": [{"provider": "modal"}, {"provider": "modal"}],
            },
            "more than once",
        ),
        (
            {
                "server_url": "https://s.example.com",
                "providers": [{"provider": "nope"}],
            },
            "must be one of",
        ),
    ],
)
def test_parse_multi_provider_invalid_fails_loud(raw: dict[str, object], message: str) -> None:
    """Malformed multi-provider config stops startup with the reason named."""
    with pytest.raises(ValueError, match=message):
        parse_sandbox_config(raw)


async def test_launch_uses_requested_provider(db_uri: str) -> None:
    """
    A create naming a provider launches on that provider, and the choice
    lands on the host row so teardown dispatches back to it.
    """
    host_store = HostStore(db_uri)

    class _AlphaLauncher(FakeSandboxLauncher):
        provider: ClassVar[str] = "alpha"

    class _BetaLauncher(FakeSandboxLauncher):
        provider: ClassVar[str] = "beta"

    def _register(invocation: HostStartInvocation) -> None:
        """Simulate the sandbox host connecting over the tunnel."""
        host_store.upsert_on_connect(
            host_id=invocation.host_id,
            name=invocation.host_name,
            user_id=_OWNER,
        )

    alpha = _AlphaLauncher(on_host_start=_register)
    beta = _BetaLauncher(on_host_start=_register)
    config = ManagedSandboxDeployment(
        configs=(
            ManagedSandboxConfig(
                server_url="https://srv.example.com",
                launcher_factory=lambda: alpha,
                token_ttl_s=3600,
                provider="alpha",
            ),
            ManagedSandboxConfig(
                server_url="https://srv.example.com",
                launcher_factory=lambda: beta,
                token_ttl_s=7200,
                provider="beta",
            ),
        ),
    )

    result = await launch_managed_host(
        config=config, owner=_OWNER, host_store=host_store, provider="beta"
    )

    # Only the requested provider ran.
    assert beta.provisioned_names == ["managed-" + result.host_id[:8]]
    assert alpha.provisioned_names == []
    host = host_store.get_host(result.host_id)
    assert host is not None
    assert host.sandbox_provider == "beta"
    # Resolved by the row, so the same provider's terminate runs.
    await terminate_managed_host(host, host_store, config)
    assert beta.terminated == ["sb-fake-1"]
    assert alpha.terminated == []


async def test_launch_defaults_to_first_provider(db_uri: str) -> None:
    """
    A create naming no provider takes the first configured one.
    """
    host_store = HostStore(db_uri)

    class _AlphaLauncher(FakeSandboxLauncher):
        provider: ClassVar[str] = "alpha"

    def _register(invocation: HostStartInvocation) -> None:
        """Simulate the sandbox host connecting over the tunnel."""
        host_store.upsert_on_connect(
            host_id=invocation.host_id,
            name=invocation.host_name,
            user_id=_OWNER,
        )

    alpha = _AlphaLauncher(on_host_start=_register)
    config = ManagedSandboxDeployment(
        configs=(
            ManagedSandboxConfig(
                server_url="https://srv.example.com",
                launcher_factory=lambda: alpha,
                token_ttl_s=3600,
                provider="alpha",
            ),
        ),
    )

    result = await launch_managed_host(config=config, owner=_OWNER, host_store=host_store)
    host = host_store.get_host(result.host_id)
    assert host is not None
    assert host.sandbox_provider == "alpha"


@pytest.mark.parametrize(
    ("server_url", "host_config", "enabled", "expected"),
    [
        ("https://srv.example.com", None, False, None),
        ("https://srv.example.com", None, True, {"host": {"slice_key_enabled": True}}),
        ("https://ws.example.com/api/2.0/omnigent", None, True, None),
        (
            "https://ws.example.com/api/2.0/omnigent",
            None,
            False,
            {"host": {"slice_key_enabled": False}},
        ),
        # An explicit deployment value that contradicts the launch is overwritten,
        # whichever way the URL's default points.
        (
            "https://ws.example.com/api/2.0/omnigent",
            {"host": {"slice_key_enabled": False}},
            True,
            {"host": {"slice_key_enabled": True}},
        ),
        (
            "https://srv.example.com",
            {"host": {"slice_key_enabled": True}},
            False,
            {"host": {"slice_key_enabled": False}},
        ),
        # One that already agrees with the launch is passed through unchanged.
        (
            "https://srv.example.com",
            {"host": {"slice_key_enabled": True}},
            True,
            {"host": {"slice_key_enabled": True}},
        ),
    ],
)
def test_host_slice_key_is_injected_only_to_override_the_hosts_default(
    server_url: str,
    host_config: dict[str, object] | None,
    enabled: bool,
    expected: dict[str, object] | None,
) -> None:
    """
    A host keys by default only on the workspace mount, so a launch adds the
    setting only to change what the host would otherwise do, leaving legacy
    launchers an unchanged call; an explicit deployment value never wins over
    the launch's decision.
    """
    from omnigent.server.managed_hosts import _with_host_slice_key

    assert _with_host_slice_key(host_config, enabled, server_url) == expected


def test_host_slice_key_keeps_the_deployments_host_section() -> None:
    """The setting joins an operator's ``host`` section without mutating it."""
    from omnigent.server.managed_hosts import _with_host_slice_key

    config = {"host": {"name": "kept"}, "runner": {"idle_timeout_s": 60}}

    assert _with_host_slice_key(config, True, "https://srv.example.com") == {
        "host": {"name": "kept", "slice_key_enabled": True},
        "runner": {"idle_timeout_s": 60},
    }
    assert config["host"] == {"name": "kept"}


async def test_launch_unknown_provider_rejects_before_provisioning(db_uri: str) -> None:
    """
    An unoffered provider is a 400 naming the available ones, with
    nothing provisioned.
    """
    host_store = HostStore(db_uri)
    config = parse_sandbox_config(
        {
            "server_url": "https://s.example.com",
            "providers": [{"provider": "modal"}, {"provider": "daytona"}],
        }
    )
    assert config is not None
    with pytest.raises(HTTPException) as exc:
        await launch_managed_host(
            config=config, owner=_OWNER, host_store=host_store, provider="nope"
        )
    assert exc.value.status_code == 400
    assert "nope" in exc.value.detail
    assert "modal, daytona" in exc.value.detail
    assert host_store.list_hosts(_OWNER) == []


async def test_teardown_never_crosses_providers(db_uri: str) -> None:
    """
    A host is never torn down by another provider's launcher, even when
    both are configured.
    """
    host_store = HostStore(db_uri)

    class _AlphaLauncher(FakeSandboxLauncher):
        provider: ClassVar[str] = "alpha"

    class _BetaLauncher(FakeSandboxLauncher):
        provider: ClassVar[str] = "beta"

    alpha = _AlphaLauncher()
    beta = _BetaLauncher()
    config = ManagedSandboxDeployment(
        configs=(
            ManagedSandboxConfig(
                server_url="https://srv.example.com",
                launcher_factory=lambda: alpha,
                token_ttl_s=3600,
                provider="alpha",
            ),
            ManagedSandboxConfig(
                server_url="https://srv.example.com",
                launcher_factory=lambda: beta,
                token_ttl_s=3600,
                provider="beta",
            ),
        ),
    )
    # A row recorded against the SECOND provider.
    beta_host_id = uuid.uuid4().hex
    host_store.register_managed_host(
        host_id=beta_host_id,
        name="managed-beta",
        user_id=_OWNER,
        token="tok",
        provider="beta",
        sandbox_id="sb-beta",
        token_expires_at=now_epoch() + 3600,
    )
    host = host_store.get_host(beta_host_id)
    assert host is not None

    await terminate_managed_host(host, host_store, config)
    assert beta.terminated == ["sb-beta"]
    assert alpha.terminated == []


async def test_info_lists_every_offered_provider(db_uri: str, tmp_path: Path) -> None:
    """
    ``GET /v1/info`` reports every launch-capable provider, while
    ``sandbox_provider`` keeps naming the first for older bundles.
    """
    config = parse_sandbox_config(
        {
            "server_url": "https://s.example.com",
            "providers": [{"provider": "modal"}, {"provider": "e2b"}, {"provider": "lakebox"}],
        }
    )
    app = _capability_probe_app(db_uri, tmp_path, config)
    async with AsyncClient(transport=ASGITransport(app=app), base_url="http://test") as client:
        resp = await client.get("/v1/info")
    assert resp.status_code == 200, resp.text
    body = resp.json()
    assert body["managed_sandboxes_enabled"] is True
    assert body["sandbox_provider"] == "modal"
    # Staged lakebox is configurable but never offered as a choice.
    assert body["sandbox_providers"] == ["modal", "e2b"]


async def test_info_lists_single_provider(db_uri: str, tmp_path: Path) -> None:
    """
    A single-provider server reports its one provider in the list too, so
    the picker can render from the list alone.
    """
    config = parse_sandbox_config({"provider": "modal", "server_url": "https://s.example.com"})
    app = _capability_probe_app(db_uri, tmp_path, config)
    async with AsyncClient(transport=ASGITransport(app=app), base_url="http://test") as client:
        resp = await client.get("/v1/info")
    assert resp.status_code == 200, resp.text
    body = resp.json()
    assert body["sandbox_provider"] == "modal"
    assert body["sandbox_providers"] == ["modal"]


# ── resolve_managed_agent_label (built-in gate) ─────────────


def test_resolve_agent_label_stamps_genuine_builtin(db_uri: str) -> None:
    """A genuine built-in (session_id None, deterministic id) is classified by name."""
    store = SqlAlchemyAgentStore(db_uri)
    store.create(builtin_agent_id("code-reviewer"), "code-reviewer", "bundle/loc")
    resolved = resolve_managed_agent_label(
        store, builtin_agent_id("code-reviewer"), session_id="conv_1"
    )
    assert resolved == "code-reviewer"


def test_resolve_agent_label_omits_ordinary_template(db_uri: str) -> None:
    """
    A user-registered template gets a RANDOM id, so it never matches
    builtin_agent_id(name) — it is not classified even under a built-in's name.
    """
    store = SqlAlchemyAgentStore(db_uri)
    agent_id = generate_agent_id()
    store.create(agent_id, "code-reviewer", "bundle/loc")
    assert resolve_managed_agent_label(store, agent_id, session_id="conv_1") is None


def test_resolve_agent_label_omits_session_scoped_impostor() -> None:
    """
    The anti-spoof: a SESSION-SCOPED agent named like a built-in is omitted even
    when its id collides with the deterministic built-in id — session_id being
    set fails the gate, so it cannot self-attract the credential.
    """
    impostor = Agent(
        id=builtin_agent_id("code-reviewer"),
        created_at=now_epoch(),
        name="code-reviewer",
        bundle_location="bundle/loc",
        session_id="conv_owner",
    )
    store = _StubAgentStore({impostor.id: impostor})
    assert resolve_managed_agent_label(store, impostor.id, session_id="conv_1") is None


def test_resolve_agent_label_omits_unknown_id(db_uri: str) -> None:
    """An id that resolves to no agent yields None (never stamps the raw id)."""
    store = SqlAlchemyAgentStore(db_uri)
    assert resolve_managed_agent_label(store, generate_agent_id(), session_id="conv_1") is None


def test_resolve_agent_label_omits_when_session_has_no_agent(db_uri: str) -> None:
    """A session with no bound agent yields None."""
    store = SqlAlchemyAgentStore(db_uri)
    assert resolve_managed_agent_label(store, None, session_id="conv_1") is None


def test_resolve_agent_label_survives_store_error() -> None:
    """A store error degrades to None (label is an optimization, never fails create)."""
    store = _StubAgentStore(error=True)
    assert resolve_managed_agent_label(store, generate_agent_id(), session_id="conv_1") is None


# ── relaunch re-derivation (claim-then-resolve) ─────────────


async def test_kick_managed_relaunch_defers_the_classifier_to_the_launch_task(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """
    The relaunch hands the agent store and the bound agent id to the launch task
    rather than resolving the classifier itself, and reads the store not at all —
    so the claim-to-task region stays synchronous and only the winning caller
    ever pays for the read.
    """
    from omnigent.server.routes._sessions import orchestration

    captured: dict[str, object] = {}

    async def _capture(**kwargs: object) -> None:
        captured.update(kwargs)

    monkeypatch.setattr(orchestration, "_run_managed_launch", _capture)

    tracker = ManagedLaunchTracker()
    builtin = Agent(
        id=builtin_agent_id("code-reviewer"),
        created_at=now_epoch(),
        name="code-reviewer",
        bundle_location="bundle/loc",
        session_id=None,
    )

    reads: list[str] = []

    class _RecordingStore(_StubAgentStore):
        def get(self, agent_id: str) -> Agent | None:
            reads.append(agent_id)
            return super().get(agent_id)

    store = _RecordingStore({builtin.id: builtin})
    conv = SimpleNamespace(labels={}, host_id="host_1", agent_id=builtin.id)
    before = set(orchestration._managed_launch_tasks)
    orchestration._kick_managed_relaunch(
        session_id="conv_1",
        conv=conv,
        host=SimpleNamespace(user_id=_OWNER, sandbox_provider="modal"),
        sandbox_config=SimpleNamespace(configs=()),
        tracker=tracker,
        conversation_store=_task_starting_store(),
        host_store=SimpleNamespace(),
        app_state=SimpleNamespace(agent_store=store),
    )
    scheduled = set(orchestration._managed_launch_tasks) - before
    assert scheduled, "the claim was taken but no task was scheduled to settle it"
    await asyncio.gather(*scheduled)
    assert reads == [], "the kick must not read the agent store; the launch task does"
    assert captured["agent_store"] is store
    assert captured["agent_id"] == builtin.id


async def test_relaunch_claim_and_launch_task_are_one_synchronous_step(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """
    Claiming the single-flight entry and scheduling the task that settles it must
    stay in one uninterrupted synchronous step.

    An ``await`` between them is cancellable — a request timeout or a shutdown
    drain there leaves the entry claimed but unsettled with nothing scheduled to
    settle it, and that state does not heal:
    :func:`_maybe_relaunch_managed_sandbox` skips the re-kick whenever an
    unsettled entry exists, so every later message on the session waits out the
    full rendezvous timeout and then fails for the remaining life of the process.

    Keeping the function synchronous is what forecloses the window, so that is
    what this asserts — a later change back to ``async def`` reopens it.
    """
    import inspect

    from omnigent.server.routes._sessions import orchestration

    assert not inspect.iscoroutinefunction(orchestration._kick_managed_relaunch), (
        "_kick_managed_relaunch must stay synchronous: an await between "
        "tracker.begin and create_task is cancellable and leaks the claim"
    )

    async def _noop(**kwargs: object) -> None:
        return None

    monkeypatch.setattr(orchestration, "_run_managed_launch", _noop)

    tracker = ManagedLaunchTracker()
    conv = SimpleNamespace(labels={}, host_id="host_1", agent_id=builtin_agent_id("code-reviewer"))
    before = set(orchestration._managed_launch_tasks)
    orchestration._kick_managed_relaunch(
        session_id="conv_1",
        conv=conv,
        host=SimpleNamespace(user_id=_OWNER, sandbox_provider="modal"),
        sandbox_config=SimpleNamespace(configs=()),
        tracker=tracker,
        conversation_store=_task_starting_store(),
        host_store=SimpleNamespace(),
        app_state=SimpleNamespace(agent_store=_StubAgentStore()),
    )
    scheduled = set(orchestration._managed_launch_tasks) - before
    assert scheduled, "the claim was taken but no task was scheduled to settle it"
    assert tracker.get("conv_1") is not None
    await asyncio.gather(*scheduled)


async def test_kick_managed_relaunch_without_agent_store_threads_none(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """No agent store on app.state (a stripped app) degrades the relaunch to an
    unclassified runner rather than raising — a fail-safe deny, never a spurious
    label."""
    from omnigent.server.routes._sessions import orchestration

    captured: dict[str, object] = {}

    async def _capture(**kwargs: object) -> None:
        captured.update(kwargs)

    monkeypatch.setattr(orchestration, "_run_managed_launch", _capture)

    conv = SimpleNamespace(labels={}, host_id="host_1", agent_id=builtin_agent_id("code-reviewer"))
    before = set(orchestration._managed_launch_tasks)
    orchestration._kick_managed_relaunch(
        session_id="conv_1",
        conv=conv,
        host=SimpleNamespace(user_id=_OWNER, sandbox_provider="modal"),
        sandbox_config=SimpleNamespace(configs=()),
        tracker=ManagedLaunchTracker(),
        conversation_store=_task_starting_store(),
        host_store=SimpleNamespace(),
        app_state=SimpleNamespace(),
    )
    scheduled = set(orchestration._managed_launch_tasks) - before
    await asyncio.gather(*scheduled)
    assert captured["agent_store"] is None


@pytest.mark.parametrize(
    ("agent_kwargs", "expected"),
    [
        pytest.param({}, None, id="no-store-no-id"),
        pytest.param({"agent_id": builtin_agent_id("code-reviewer")}, None, id="id-without-store"),
    ],
)
async def test_run_managed_launch_leaves_the_runner_unclassified(
    monkeypatch: pytest.MonkeyPatch,
    agent_kwargs: dict[str, object],
    expected: str | None,
) -> None:
    """Without both an agent store and a bound agent id there is nothing to
    resolve, and the launch proceeds with an unclassified runner rather than
    raising — the same fail-safe the gate itself applies."""
    from omnigent.server.routes._sessions import orchestration

    captured: dict[str, object] = {}

    async def _provision(**kwargs: object) -> None:
        captured.update(kwargs)
        return

    monkeypatch.setattr(orchestration, "_provision_managed_sandbox", _provision)

    await orchestration._run_managed_launch(
        session_id="conv_1",
        owner=_OWNER,
        sandbox_config=SimpleNamespace(configs=()),
        repos=[],
        tracker=ManagedLaunchTracker(),
        conversation_store=SimpleNamespace(get_conversation=lambda _sid: None),
        host_store=SimpleNamespace(),
        host_registry=None,
        tunnel_registry=None,
        **agent_kwargs,
    )
    assert captured["agent_name"] is expected


async def test_run_managed_launch_resolves_the_classifier_on_its_own_task(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """
    The launch task resolves the bound agent through the built-in gate and passes
    the name down to the provision step.

    This is where the read belongs: the task already owns the single-flight claim,
    so the request path never awaits between claiming and spawning, and a losing
    concurrent message never reaches this function at all.
    """
    from omnigent.server.routes._sessions import orchestration

    captured: dict[str, object] = {}

    async def _provision(**kwargs: object) -> None:
        captured.update(kwargs)
        return

    monkeypatch.setattr(orchestration, "_provision_managed_sandbox", _provision)

    builtin = Agent(
        id=builtin_agent_id("code-reviewer"),
        created_at=now_epoch(),
        name="code-reviewer",
        bundle_location="bundle/loc",
        session_id=None,
    )
    await orchestration._run_managed_launch(
        session_id="conv_1",
        owner=_OWNER,
        sandbox_config=SimpleNamespace(configs=()),
        repos=[],
        tracker=ManagedLaunchTracker(),
        conversation_store=SimpleNamespace(get_conversation=lambda _sid: None),
        host_store=SimpleNamespace(),
        host_registry=None,
        tunnel_registry=None,
        agent_store=_StubAgentStore({builtin.id: builtin}),
        agent_id=builtin.id,
    )
    assert captured["agent_name"] == "code-reviewer"


async def test_run_managed_launch_omits_the_classifier_for_a_session_scoped_impostor(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A session-scoped agent named after a built-in resolves to no classifier
    even now that the resolve runs on the launch task — the gate travels with the
    read, so moving it did not weaken the anti-spoof property."""
    from omnigent.server.routes._sessions import orchestration

    captured: dict[str, object] = {}

    async def _provision(**kwargs: object) -> None:
        captured.update(kwargs)
        return

    monkeypatch.setattr(orchestration, "_provision_managed_sandbox", _provision)

    impostor = Agent(
        id=builtin_agent_id("code-reviewer"),
        created_at=now_epoch(),
        name="code-reviewer",
        bundle_location="bundle/loc",
        session_id="conv_1",
    )
    await orchestration._run_managed_launch(
        session_id="conv_1",
        owner=_OWNER,
        sandbox_config=SimpleNamespace(configs=()),
        repos=[],
        tracker=ManagedLaunchTracker(),
        conversation_store=SimpleNamespace(get_conversation=lambda _sid: None),
        host_store=SimpleNamespace(),
        host_registry=None,
        tunnel_registry=None,
        agent_store=_StubAgentStore({impostor.id: impostor}),
        agent_id=impostor.id,
    )
    assert captured["agent_name"] is None


async def test_kick_managed_wake_defers_the_classifier_to_the_wake_task(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """
    The wake hands the agent store and the bound agent id to the wake task rather
    than resolving the classifier itself, matching the relaunch path: the
    claim-to-task region stays synchronous and only the winning caller pays for
    the read.
    """
    from omnigent.server.routes._sessions import orchestration

    captured: dict[str, object] = {}

    async def _capture(**kwargs: object) -> None:
        captured.update(kwargs)

    monkeypatch.setattr(orchestration, "_run_managed_wake", _capture)

    builtin = Agent(
        id=builtin_agent_id("code-reviewer"),
        created_at=now_epoch(),
        name="code-reviewer",
        bundle_location="bundle/loc",
        session_id=None,
    )

    reads: list[str] = []

    class _RecordingStore(_StubAgentStore):
        def get(self, agent_id: str) -> Agent | None:
            reads.append(agent_id)
            return super().get(agent_id)

    store = _RecordingStore({builtin.id: builtin})
    conv = SimpleNamespace(labels={}, host_id="host_1", agent_id=builtin.id, project_id=None)
    before = set(orchestration._managed_launch_tasks)
    orchestration._kick_managed_wake_impl(
        session_id="conv_1",
        conv=conv,
        sandbox_config=SimpleNamespace(configs=()),
        tracker=ManagedLaunchTracker(),
        conversation_store=_task_starting_store(),
        host_store=SimpleNamespace(),
        app_state=SimpleNamespace(agent_store=store),
    )
    scheduled = set(orchestration._managed_launch_tasks) - before
    assert scheduled, "the claim was taken but no task was scheduled to settle it"
    await asyncio.gather(*scheduled)
    assert reads == [], "the kick must not read the agent store; the wake task does"
    assert captured["agent_store"] is store
    assert captured["agent_id"] == builtin.id


async def test_relaunch_and_wake_seed_the_launch_status_with_the_host_provider(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """
    A relaunch and a wake seed ``provisioning`` with the host's provider, so the
    launch's stage rows name it even on a replica that never cached the launch.
    """
    from omnigent.server.routes._sessions import orchestration

    async def _noop(**kwargs: object) -> None:
        return None

    published: list[tuple[str, str, str | None]] = []
    monkeypatch.setattr(orchestration, "_run_managed_launch", _noop)
    monkeypatch.setattr(orchestration, "_run_managed_wake", _noop)
    monkeypatch.setattr(
        orchestration,
        "_publish_sandbox_status",
        lambda session_id, stage, error=None, *, provider=None: published.append(
            (session_id, stage, provider)
        ),
    )
    shared = {
        "sandbox_config": SimpleNamespace(configs=()),
        "conversation_store": _task_starting_store(),
        "host_store": SimpleNamespace(),
        "app_state": SimpleNamespace(agent_store=_StubAgentStore()),
    }
    before = set(orchestration._managed_launch_tasks)
    orchestration._kick_managed_relaunch(
        session_id="conv_relaunch",
        conv=SimpleNamespace(labels={}, host_id="host_1", agent_id=None),
        host=SimpleNamespace(user_id=_OWNER, sandbox_provider="arclet"),
        tracker=ManagedLaunchTracker(),
        **shared,
    )
    orchestration._kick_managed_wake_impl(
        session_id="conv_wake",
        conv=SimpleNamespace(labels={}, host_id="host_2", agent_id=None, project_id=None),
        tracker=ManagedLaunchTracker(),
        provider="arclet",
        **shared,
    )
    await asyncio.gather(*(set(orchestration._managed_launch_tasks) - before))
    assert published == [
        ("conv_relaunch", "provisioning", "arclet"),
        ("conv_wake", "provisioning", "arclet"),
    ]


def test_launch_stage_rows_name_the_provider(caplog: pytest.LogCaptureFixture) -> None:
    """
    Each launch-stage debug row names the provider, and later stages and a failure
    keep the one the launch started with.
    """
    from omnigent.server.routes._sessions import helpers
    from omnigent.server.routes._sessions.common import _session_sandbox_status_cache

    session_id = "conv_provider_rows"
    try:
        with caplog.at_level(logging.INFO):
            helpers._publish_sandbox_status_impl(
                session_id, "provisioning", provider="test-sandbox"
            )
            helpers._publish_sandbox_status_impl(session_id, "starting")
            helpers._publish_sandbox_status_impl(session_id, "failed", "host never connected")
    finally:
        _session_sandbox_status_cache.pop(session_id, None)
    rows = [
        (record.event_name, record.attributes)
        for record in caplog.records
        if getattr(record, "event_name", None) in {"sandbox_launch_stage", "sandbox_launch_failed"}
    ]
    assert rows == [
        (
            "sandbox_launch_stage",
            {"stage": "provisioning", "provider": "test-sandbox", "error": None},
        ),
        ("sandbox_launch_stage", {"stage": "starting", "provider": "test-sandbox", "error": None}),
        (
            "sandbox_launch_failed",
            {"stage": "starting", "provider": "test-sandbox", "error": "host never connected"},
        ),
    ]


async def test_run_managed_wake_re_stamps_the_woken_runner(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """
    The wake task resolves the bound agent through the built-in gate and forwards
    the name into the resume, so the rebuilt runner carries its classifier again.
    """
    from omnigent.server.routes._sessions import orchestration

    captured: dict[str, object] = {}

    async def _resume(*args: object, **kwargs: object) -> None:
        captured.update(kwargs)

    monkeypatch.setattr("omnigent.server.managed_hosts.resume_managed_host", _resume)

    builtin = Agent(
        id=builtin_agent_id("code-reviewer"),
        created_at=now_epoch(),
        name="code-reviewer",
        bundle_location="bundle/loc",
        session_id=None,
    )
    conv = SimpleNamespace(
        inference_snapshot=None, labels={}, host_id="host_1", agent_id=builtin.id
    )
    await orchestration._run_managed_wake(
        session_id="conv_1",
        conv=conv,
        sandbox_config=SimpleNamespace(configs=()),
        tracker=ManagedLaunchTracker(),
        conversation_store=SimpleNamespace(get_conversation=lambda _sid: None),
        host_store=SimpleNamespace(),
        host_registry=None,
        tunnel_registry=None,
        agent_store=_StubAgentStore({builtin.id: builtin}),
        agent_id=builtin.id,
    )
    assert captured["agent_name"] == "code-reviewer"


async def test_run_managed_wake_omits_the_classifier_for_a_session_scoped_impostor(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """
    A session-scoped agent named after a built-in resolves to no classifier on
    the wake path too, so a wake cannot be used to obtain a label the initial
    launch would have refused.
    """
    from omnigent.server.routes._sessions import orchestration

    captured: dict[str, object] = {}

    async def _resume(*args: object, **kwargs: object) -> None:
        captured.update(kwargs)

    monkeypatch.setattr("omnigent.server.managed_hosts.resume_managed_host", _resume)

    impostor = Agent(
        id="9f2c1b7e4a5d4c8fa1b2c3d4e5f60718",
        created_at=now_epoch(),
        name="code-reviewer",
        bundle_location="bundle/loc",
        session_id="conv_1",
    )
    conv = SimpleNamespace(
        inference_snapshot=None, labels={}, host_id="host_1", agent_id=impostor.id
    )
    await orchestration._run_managed_wake(
        session_id="conv_1",
        conv=conv,
        sandbox_config=SimpleNamespace(configs=()),
        tracker=ManagedLaunchTracker(),
        conversation_store=SimpleNamespace(get_conversation=lambda _sid: None),
        host_store=SimpleNamespace(),
        host_registry=None,
        tunnel_registry=None,
        agent_store=_StubAgentStore({impostor.id: impostor}),
        agent_id=impostor.id,
    )
    assert captured["agent_name"] is None


async def test_run_managed_wake_recreates_a_definitively_gone_sandbox(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A gone wake reuses the host identity and create-time session metadata."""
    from omnigent.server.routes._sessions import orchestration

    async def _resume(*args: object, **kwargs: object) -> None:
        raise SandboxGoneError("sandbox no longer exists")

    captured: dict[str, object] = {}

    async def _launch(**kwargs: object) -> None:
        captured.update(kwargs)

    monkeypatch.setattr("omnigent.server.managed_hosts.resume_managed_host", _resume)
    monkeypatch.setattr(orchestration, "_run_managed_launch", _launch)

    builtin = Agent(
        id=builtin_agent_id("code-reviewer"),
        created_at=now_epoch(),
        name="code-reviewer",
        bundle_location="bundle/loc",
        session_id=None,
    )
    agent_store = _StubAgentStore({builtin.id: builtin})
    host = SimpleNamespace(host_id="host_1", user_id=_OWNER)
    host_store = SimpleNamespace(get_host=lambda _host_id: host)
    sandbox_config = SimpleNamespace(configs=())
    conversation_store = SimpleNamespace()
    host_registry = SimpleNamespace()
    tunnel_registry = SimpleNamespace()
    conv = SimpleNamespace(
        inference_snapshot=None,
        labels={MANAGED_REPO_LABEL_KEY: "https://github.com/omnigent-ai/omnigent#main"},
        host_id=host.host_id,
        agent_id=builtin.id,
    )

    await orchestration._run_managed_wake(
        session_id="conv_1",
        conv=conv,
        sandbox_config=sandbox_config,
        tracker=ManagedLaunchTracker(),
        conversation_store=conversation_store,
        host_store=host_store,
        host_registry=host_registry,
        tunnel_registry=tunnel_registry,
        agent_store=agent_store,
        agent_id=builtin.id,
    )

    assert captured["session_id"] == "conv_1"
    assert captured["owner"] == _OWNER
    assert captured["sandbox_config"] is sandbox_config
    assert captured["conversation_store"] is conversation_store
    assert captured["host_store"] is host_store
    assert captured["host_registry"] is host_registry
    assert captured["tunnel_registry"] is tunnel_registry
    assert captured["relaunch_host"] is host
    assert captured["agent_store"] is agent_store
    assert captured["agent_id"] == builtin.id
    repos = captured["repos"]
    assert isinstance(repos, list)
    assert len(repos) == 1
    assert isinstance(repos[0], RepoWorkspace)
    assert repos[0].url == "https://github.com/omnigent-ai/omnigent"
    assert repos[0].branch == "main"
    assert repos[0].repo_name == "omnigent"


async def test_recreated_sandbox_records_and_publishes_workspace_reset_notice(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Each fresh generation records and publishes one visible reset notice."""
    from omnigent.server.routes._sessions import orchestration

    appended: list[object] = []
    surfaced: list[object] = []

    class _ConversationStore:
        def set_host_id(self, session_id: str, host_id: str, workspace: str) -> object:
            assert session_id == "conv_1"
            assert host_id == "host_1"
            assert workspace == "/root/workspace/omnigent"
            return SimpleNamespace(
                id=session_id,
                host_id=host_id,
                workspace=workspace,
                labels={},
                terminal_launch_args=None,
            )

        def append(
            self,
            session_id: str,
            items: list[object],
            *,
            delivery_claim: DeliveryClaim | None = None,
        ) -> list[object]:
            assert session_id == "conv_1"
            appended.extend(items)
            return items

    published: list[tuple[str, str, str | None]] = []
    monkeypatch.setattr(
        orchestration,
        "_publish_sandbox_status",
        lambda session_id, stage, detail=None: published.append((session_id, stage, detail)),
    )
    monkeypatch.setattr(
        orchestration,
        "_publish_external_conversation_item",
        lambda session_id, item: surfaced.append(item),
    )
    tracker = ManagedLaunchTracker()
    tracker.begin("conv_1")

    await orchestration._bind_and_launch_managed_runner(
        session_id="conv_1",
        managed=ManagedHostLaunch(
            host_id="host_1",
            workspace="/root/workspace/omnigent",
        ),
        sandbox_config=SimpleNamespace(configs=()),
        tracker=tracker,
        conversation_store=_ConversationStore(),
        host_store=SimpleNamespace(),
        host_registry=None,
        tunnel_registry=None,
        relaunch_host=SimpleNamespace(host_id="host_1"),
    )

    assert tracker.get("conv_1") is None
    assert [item.type for item in appended] == ["error"]
    [visible] = appended
    assert visible.data.code == "managed_sandbox_workspace_reset"
    assert visible.data.level == "info"
    assert surfaced == [visible]
    assert published[-1] == ("conv_1", "ready", None)


async def test_concurrent_relaunch_messages_kick_a_single_launch(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """
    Two messages racing to relaunch the same dead sandbox kick exactly ONE
    launch: the check→begin region carries no ``await``, so the loser
    rendezvouses on the winner's entry instead of double-launching a second Pod.
    """
    from omnigent.server.routes._sessions import orchestration

    monkeypatch.setattr(orchestration, "host_resume_supported", lambda *a, **k: False)

    calls: list[dict[str, object]] = []
    tracker = ManagedLaunchTracker()

    # The racing message has to reach its tracker check while the winner's claim
    # is still UNSETTLED, because an unsettled claim is what it must rendezvous
    # on. Both callers await asyncio.to_thread twice before that check, and an
    # executor hop takes an unpredictable number of event-loop turns to deliver,
    # so holding the winner open for a fixed number of turns does not establish
    # the ordering: on a loaded machine the racer arrives after the claim
    # settled, takes the retry branch, and kicks a second launch. That retry is
    # intended behaviour and is guarded in production by the is_online check
    # above, which this test stubs False forever — so a fixed-turn hold made the
    # test fail for a reason unrelated to the invariant.
    #
    # Hold until the racer has demonstrably checked instead. Four reads are the
    # whole exchange: the winner checks, re-reads after the routing guard and again
    # after kicking, and the racer checks once and rendezvouses.
    raced = asyncio.Event()
    reads = 0
    tracker_get = tracker.get

    def _counting_get(session_id: str) -> ManagedLaunch | None:
        nonlocal reads
        reads += 1
        if reads >= 4:
            raced.set()
        return tracker_get(session_id)

    monkeypatch.setattr(tracker, "get", _counting_get)

    async def _capture(**kwargs: object) -> None:
        calls.append(kwargs)
        tracker_arg = kwargs["tracker"]
        session_arg = kwargs["session_id"]
        assert isinstance(tracker_arg, ManagedLaunchTracker)
        assert isinstance(session_arg, str)
        # Unbounded on purpose. Any duration here would be a second timing
        # assumption, and this test exists because the first one was wrong; the
        # suite's own timeout is the backstop if a refactor stops the racer
        # reaching its check.
        await raced.wait()
        # Settle so the message rendezvous (_await_settled_managed_launch) returns.
        tracker_arg.finish(session_arg)

    monkeypatch.setattr(orchestration, "_run_managed_launch", _capture)

    builtin = Agent(
        id=builtin_agent_id("code-reviewer"),
        created_at=now_epoch(),
        name="code-reviewer",
        bundle_location="bundle/loc",
        session_id=None,
    )
    dead_host = SimpleNamespace(
        sandbox_provider="modal", user_id=_OWNER, status="offline", updated_at=0
    )
    app_state = SimpleNamespace(
        host_store=SimpleNamespace(get_host=lambda _hid: dead_host, is_online=lambda _hid: False),
        sandbox_config=SimpleNamespace(configs=()),
        managed_launches=tracker,
        agent_store=_StubAgentStore({builtin.id: builtin}),
        host_registry=None,
        tunnel_registry=None,
    )
    conv = SimpleNamespace(labels={}, host_id="host_1", agent_id=builtin.id)

    engaged = await asyncio.gather(
        *(
            orchestration._maybe_relaunch_managed_sandbox(
                session_id="conv_1",
                conv=conv,
                app_state=app_state,
                conversation_store=_task_starting_store(),
            )
            for _ in range(2)
        )
    )
    # Drain any relaunch task the winner scheduled.
    await asyncio.gather(*list(orchestration._managed_launch_tasks))
    assert engaged == [True, True]
    assert len(calls) == 1
    assert calls[0]["agent_id"] == builtin.id


async def test_unattended_relaunch_backs_off_after_failed_launches(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """
    An automation does not relaunch a sandbox whose launches keep failing.

    Each failure doubles the wait an unattended caller must sit out; a user's
    message still relaunches at once, and a success clears the streak.
    """
    from omnigent.errors import OmnigentError
    from omnigent.server.routes._sessions import orchestration

    monkeypatch.setattr(orchestration, "host_resume_supported", lambda *a, **k: False)
    now = [1000.0]
    tracker = ManagedLaunchTracker(clock=lambda: now[0])
    outcomes = ["fail", "fail", "fail", "succeed", "fail"]
    launches: list[str] = []

    async def _launch(**kwargs: object) -> None:
        session_id = str(kwargs["session_id"])
        outcome = outcomes[len(launches)]
        launches.append(outcome)
        if outcome == "fail":
            tracker.fail(session_id, "managed host did not come online within 720s")
        else:
            tracker.finish(session_id)

    monkeypatch.setattr(orchestration, "_run_managed_launch", _launch)
    dead_host = SimpleNamespace(
        sandbox_provider="modal", user_id=_OWNER, status="offline", updated_at=0
    )
    app_state = SimpleNamespace(
        host_store=SimpleNamespace(get_host=lambda _hid: dead_host, is_online=lambda _hid: False),
        sandbox_config=SimpleNamespace(configs=()),
        managed_launches=tracker,
        agent_store=None,
        host_registry=None,
        tunnel_registry=None,
    )
    conv = SimpleNamespace(labels={}, host_id="host_1", agent_id=None)

    async def _relaunch(*, unattended: bool) -> bool:
        try:
            return await orchestration._maybe_relaunch_managed_sandbox(
                session_id="conv_1",
                conv=conv,
                app_state=app_state,
                conversation_store=_task_starting_store(),
                unattended=unattended,
            )
        finally:
            await asyncio.gather(*list(orchestration._managed_launch_tasks))

    with pytest.raises(OmnigentError, match="failed to launch"):
        await _relaunch(unattended=True)
    with pytest.raises(OmnigentError, match=r"1 time\(s\) in a row.*another 15 min"):
        await _relaunch(unattended=True)
    assert launches == ["fail"]

    # A user's message is not held back, and its failure doubles the wait.
    with pytest.raises(OmnigentError, match="failed to launch"):
        await _relaunch(unattended=False)
    now[0] += 15 * 60 + 1
    with pytest.raises(OmnigentError, match=r"2 time\(s\) in a row.*another 15 min"):
        await _relaunch(unattended=True)
    assert launches == ["fail", "fail"]

    # Once the wait passes, an automation tries again; a success clears the streak.
    now[0] += 15 * 60
    with pytest.raises(OmnigentError, match="failed to launch"):
        await _relaunch(unattended=True)
    now[0] += 60 * 60 + 1
    assert await _relaunch(unattended=True) is True
    with pytest.raises(OmnigentError, match="failed to launch"):
        await _relaunch(unattended=True)
    with pytest.raises(OmnigentError, match=r"1 time\(s\) in a row"):
        await _relaunch(unattended=True)
    assert launches == ["fail", "fail", "fail", "succeed", "fail"]
    # The wait never grows past four hours however long the sandbox stays broken.
    assert [unattended_relaunch_backoff_s(n) for n in (4, 5, 6, 50)] == [
        7200.0,
        14400.0,
        14400.0,
        14400.0,
    ]


@pytest.mark.usefixtures("shared_launch_failure_streaks")
async def test_unattended_wake_joins_a_repair_begun_while_it_reads_the_backoff(
    db_uri: str, monkeypatch: pytest.MonkeyPatch
) -> None:
    """An automation backing off joins a person's repair launch that began while it read
    the saved launch state, instead of being refused."""
    from omnigent.server.routes._sessions import orchestration

    monkeypatch.setattr(orchestration, "host_resume_supported", lambda *a, **k: False)
    store = SqlAlchemyConversationStore(db_uri)
    session_id = store.create_conversation().id
    held = _HeldStreakStore(store)
    held.release.set()
    tracker = ManagedLaunchTracker(streak_store=held)
    _fail_launch(tracker, session_id)
    await poll_until_async(lambda: not tracker._streak_saves)
    assert tracker.unattended_backoff(session_id) is not None

    provider_started = asyncio.Event()
    provider_done = asyncio.Event()
    launches: list[str] = []

    async def _launch(**kwargs: object) -> None:
        # The provider boundary: the repair stays in flight until released.
        launches.append(str(kwargs["session_id"]))
        provider_started.set()
        await provider_done.wait()
        tracker.finish(session_id)

    monkeypatch.setattr(orchestration, "_run_managed_launch", _launch)
    dead_host = SimpleNamespace(
        sandbox_provider="modal", user_id=_OWNER, status="offline", updated_at=0
    )
    app_state = SimpleNamespace(
        host_store=SimpleNamespace(get_host=lambda _hid: dead_host, is_online=lambda _hid: False),
        sandbox_config=SimpleNamespace(configs=()),
        managed_launches=tracker,
        agent_store=None,
        host_registry=None,
        tunnel_registry=None,
    )
    conv = SimpleNamespace(labels={}, host_id="host_1", agent_id=None)

    def _relaunch(*, unattended: bool) -> asyncio.Task[bool]:
        return asyncio.create_task(
            orchestration._maybe_relaunch_managed_sandbox(
                session_id=session_id,
                conv=conv,
                app_state=app_state,
                conversation_store=_task_starting_store(),
                unattended=unattended,
            )
        )

    held.release.clear()
    automation = _relaunch(unattended=True)
    await asyncio.sleep(0.05)
    repair = _relaunch(unattended=False)
    await asyncio.wait_for(provider_started.wait(), 10)
    held.release.set()
    # The automation waits on the repair in flight rather than failing.
    await asyncio.sleep(0.1)  # custom-lint: disable=sleep-then-assert -- proves it stays parked
    assert not automation.done()
    provider_done.set()
    assert await asyncio.wait_for(automation, 10) is True
    assert await asyncio.wait_for(repair, 10) is True
    await asyncio.gather(*list(orchestration._managed_launch_tasks))
    assert launches == [session_id]


@pytest.fixture
def shared_launch_failure_streaks() -> Iterator[None]:
    """Turn on saving managed-launch failure streaks on the session."""
    with serving_features({Feature.SHARED_LAUNCH_FAILURE_STREAKS}):
        yield


def _streak_save_tasks() -> list[asyncio.Task[object]]:
    return [
        task
        for task in asyncio.all_tasks()
        if task.get_name().startswith("managed-launch-streak-save:") and not task.done()
    ]


def _saved_launch_failures(store: SqlAlchemyConversationStore, session_id: str) -> str | None:
    from omnigent.server.managed_hosts import MANAGED_LAUNCH_FAILURES_LABEL_KEY

    key = MANAGED_LAUNCH_FAILURES_LABEL_KEY
    return store.get_labels(session_id, (key,)).get(key)


def _saved_failure_count(store: SqlAlchemyConversationStore, session_id: str) -> int | None:
    """The saved failure count, ``0`` after a success, ``None`` with nothing saved."""
    import json

    saved = _saved_launch_failures(store, session_id)
    return None if saved is None else int(json.loads(saved)["failures"])


class _HeldStreakStore:
    """A real store whose label reads wait for *release*, to land saves out of order."""

    def __init__(self, store: SqlAlchemyConversationStore) -> None:
        self._store = store
        self.release = threading.Event()

    def get_labels(self, conversation_id: str, keys: tuple[str, ...]) -> dict[str, str]:
        assert self.release.wait(10)
        return self._store.get_labels(conversation_id, keys)

    def replace_label_if(
        self,
        conversation_id: str,
        key: str,
        *,
        expected: str | None,
        value: str | None,
        require_conversation: bool = False,
    ) -> bool:
        return self._store.replace_label_if(
            conversation_id,
            key,
            expected=expected,
            value=value,
            require_conversation=require_conversation,
        )


def _fail_launch(tracker: ManagedLaunchTracker, session_id: str) -> None:
    tracker.begin(session_id)
    tracker.fail(session_id, "managed host did not come online within 120s")


@pytest.mark.usefixtures("shared_launch_failure_streaks")
async def test_launch_failure_streak_is_shared_through_the_session(db_uri: str) -> None:
    """
    Replicas and restarted servers continue a session's failure streak from its label.

    Each tracker stands for one server process, with its own monotonic clock; they
    share the database and the wall clock.
    """
    store = SqlAlchemyConversationStore(db_uri)
    session_id = store.create_conversation().id
    wall = [1_700_000_000.0]
    first = ManagedLaunchTracker(
        clock=lambda: 50.0 + wall[0], wall_clock=lambda: wall[0], streak_store=store
    )
    second = ManagedLaunchTracker(
        clock=lambda: wall[0] - 9_000.0, wall_clock=lambda: wall[0], streak_store=store
    )

    _fail_launch(first, session_id)
    await poll_until_async(
        lambda: '"failures":1' in (_saved_launch_failures(store, session_id) or "")
    )
    _fail_launch(first, session_id)
    await poll_until_async(
        lambda: '"failures":2' in (_saved_launch_failures(store, session_id) or "")
    )

    # A process that never saw those launches backs off for the second failure's wait.
    wall[0] += 60
    backoff = await second.load_unattended_backoff(session_id)
    assert backoff is not None
    streak, seconds_left = backoff
    assert streak.failures == 2
    assert "did not come online" in streak.error
    assert seconds_left == pytest.approx(30 * 60 - 60)

    # Its own failure continues the count.
    _fail_launch(second, session_id)
    await poll_until_async(
        lambda: '"failures":3' in (_saved_launch_failures(store, session_id) or "")
    )
    # A process holding an older count still counts its failure after the saved ones.
    _fail_launch(first, session_id)
    await poll_until_async(
        lambda: '"failures":4' in (_saved_launch_failures(store, session_id) or "")
    )
    backoff = await first.load_unattended_backoff(session_id)
    assert backoff is not None
    assert backoff[0].failures == 4

    # A success anywhere clears the saved streak, so a restarted process starts fresh.
    second.begin(session_id)
    second.finish(session_id)
    await poll_until_async(lambda: _saved_failure_count(store, session_id) == 0)
    restarted = ManagedLaunchTracker(wall_clock=lambda: wall[0], streak_store=store)
    assert await restarted.load_unattended_backoff(session_id) is None


@pytest.mark.usefixtures("shared_launch_failure_streaks")
async def test_clearing_a_launch_failure_streak_keeps_a_later_failure_saved_elsewhere(
    db_uri: str,
) -> None:
    """Clears from successes that land after another replica saved a newer failure,
    even one less than a millisecond newer, leave it."""
    store = SqlAlchemyConversationStore(db_uri)
    session_id = store.create_conversation().id
    succeeded = ManagedLaunchTracker(wall_clock=lambda: 1_700_000_000.0, streak_store=store)
    failed = ManagedLaunchTracker(wall_clock=lambda: 1_700_000_100.0, streak_store=store)
    _fail_launch(failed, session_id)
    await poll_until_async(lambda: _saved_launch_failures(store, session_id) is not None)

    for _ in range(3):
        succeeded.begin(session_id)
        succeeded.finish(session_id)
    await poll_until_async(lambda: not succeeded._streak_saves)
    assert _saved_failure_count(store, session_id) == 1
    restarted = ManagedLaunchTracker(wall_clock=lambda: 1_700_000_150.0, streak_store=store)
    backoff = await restarted.load_unattended_backoff(session_id)
    assert backoff is not None
    assert backoff[0].failures == 1

    # A success after that failure clears it.
    later = ManagedLaunchTracker(wall_clock=lambda: 1_700_000_200.0, streak_store=store)
    later.begin(session_id)
    later.finish(session_id)
    await poll_until_async(lambda: _saved_failure_count(store, session_id) == 0)

    # A failure 0.1 ms after a success, saved first, still counts once the success lands.
    held = _HeldStreakStore(store)
    close_success = ManagedLaunchTracker(wall_clock=lambda: 1_700_000_300.0001, streak_store=held)
    close_success.begin(session_id)
    close_success.finish(session_id)
    await asyncio.sleep(0)
    close_failure = ManagedLaunchTracker(wall_clock=lambda: 1_700_000_300.0002, streak_store=store)
    _fail_launch(close_failure, session_id)
    await poll_until_async(lambda: _saved_failure_count(store, session_id) == 1)
    held.release.set()
    await poll_until_async(lambda: not close_success._streak_saves)
    assert _saved_failure_count(store, session_id) == 1


@pytest.mark.usefixtures("shared_launch_failure_streaks")
async def test_success_on_another_replica_resets_a_warm_failure_streak(db_uri: str) -> None:
    """A replica holding a streak drops it once another replica's launch succeeds, and
    its next failure counts from one."""
    store = SqlAlchemyConversationStore(db_uri)
    session_id = store.create_conversation().id
    wall = [1_700_000_000.0]
    warm = ManagedLaunchTracker(
        clock=lambda: wall[0], wall_clock=lambda: wall[0], streak_store=store
    )
    other = ManagedLaunchTracker(
        clock=lambda: wall[0], wall_clock=lambda: wall[0], streak_store=store
    )
    _fail_launch(warm, session_id)
    _fail_launch(warm, session_id)
    await poll_until_async(
        lambda: '"failures":2' in (_saved_launch_failures(store, session_id) or "")
    )
    await poll_until_async(lambda: not warm._streak_saves)

    wall[0] += 60
    other.begin(session_id)
    other.finish(session_id)
    await poll_until_async(lambda: _saved_failure_count(store, session_id) == 0)

    assert await warm.load_unattended_backoff(session_id) is None

    # Its next failure is the first since that success, even without a read before it.
    _fail_launch(warm, session_id)
    await poll_until_async(lambda: not warm._streak_saves)
    assert '"failures":1' in (_saved_launch_failures(store, session_id) or "")
    backoff = await warm.load_unattended_backoff(session_id)
    assert backoff is not None
    assert backoff[0].failures == 1
    assert backoff[1] == pytest.approx(15 * 60)


@pytest.mark.usefixtures("shared_launch_failure_streaks")
async def test_failure_after_a_remote_success_does_not_republish_a_stale_streak(
    db_uri: str,
) -> None:
    """A warm replica that fails right after another replica cleared the streak saves a
    count of one, not its stale count plus one."""
    store = SqlAlchemyConversationStore(db_uri)
    session_id = store.create_conversation().id
    wall = [1_700_000_000.0]
    warm = ManagedLaunchTracker(
        clock=lambda: wall[0], wall_clock=lambda: wall[0], streak_store=store
    )
    other = ManagedLaunchTracker(
        clock=lambda: wall[0], wall_clock=lambda: wall[0], streak_store=store
    )
    for _ in range(3):
        _fail_launch(warm, session_id)
    await poll_until_async(lambda: not warm._streak_saves)
    assert '"failures":3' in (_saved_launch_failures(store, session_id) or "")

    wall[0] += 60
    other.begin(session_id)
    other.finish(session_id)
    await poll_until_async(lambda: _saved_failure_count(store, session_id) == 0)

    wall[0] += 60
    _fail_launch(warm, session_id)
    await poll_until_async(lambda: not warm._streak_saves)
    assert '"failures":1' in (_saved_launch_failures(store, session_id) or "")


@pytest.mark.usefixtures("shared_launch_failure_streaks")
async def test_failure_saved_after_a_later_success_elsewhere_does_not_count(db_uri: str) -> None:
    """A failure whose save lands after another replica saved a later success is dropped."""
    store = SqlAlchemyConversationStore(db_uri)
    session_id = store.create_conversation().id
    held = _HeldStreakStore(store)
    slow = ManagedLaunchTracker(wall_clock=lambda: 1_700_000_000.0, streak_store=held)
    fast = ManagedLaunchTracker(wall_clock=lambda: 1_700_000_100.0, streak_store=store)

    _fail_launch(slow, session_id)
    fast.begin(session_id)
    fast.finish(session_id)
    await poll_until_async(lambda: _saved_failure_count(store, session_id) == 0)
    held.release.set()
    await poll_until_async(lambda: not slow._streak_saves)

    assert _saved_failure_count(store, session_id) == 0
    assert await slow.load_unattended_backoff(session_id) is None
    restarted = ManagedLaunchTracker(wall_clock=lambda: 1_700_000_200.0, streak_store=store)
    assert await restarted.load_unattended_backoff(session_id) is None


@pytest.mark.usefixtures("shared_launch_failure_streaks")
async def test_live_host_seen_after_a_saved_failure_does_not_hold_back(db_uri: str) -> None:
    """A host seen online after the saved failure means a later launch succeeded, even
    before that success is saved."""
    store = SqlAlchemyConversationStore(db_uri)
    session_id = store.create_conversation().id
    wall = [1_700_000_000.0]
    failed = ManagedLaunchTracker(
        clock=lambda: wall[0], wall_clock=lambda: wall[0], streak_store=store
    )
    _fail_launch(failed, session_id)
    await poll_until_async(lambda: _saved_failure_count(store, session_id) == 1)

    wall[0] += 30
    other = ManagedLaunchTracker(
        clock=lambda: wall[0], wall_clock=lambda: wall[0], streak_store=store
    )
    held_back = await other.load_unattended_backoff(session_id, host_seen_at=wall[0] - 60)
    assert held_back is not None
    assert held_back[0].failures == 1
    assert await other.load_unattended_backoff(session_id, host_seen_at=wall[0] - 5) is None


@pytest.mark.usefixtures("shared_launch_failure_streaks")
async def test_launch_failure_save_merges_with_competing_saves(db_uri: str) -> None:
    """A save that loses its conditional write to another replica's save merges with it
    and counts its failure after the other's."""
    import json

    class RacingStore(_HeldStreakStore):
        """Lets another replica save a failure between each read and write, twice."""

        races = 2

        def get_labels(self, conversation_id: str, keys: tuple[str, ...]) -> dict[str, str]:
            labels = super().get_labels(conversation_id, keys)
            if self.races:
                self.races -= 1
                (key,) = keys
                current = labels.get(key)
                count = 0 if current is None else int(json.loads(current)["failures"])
                competing = json.dumps(
                    {
                        "failures": count + 1,
                        "reset_at": 0,
                        "recent": [1_699_999_000 + i for i in range(count + 1)],
                        "error": "another replica",
                    }
                )
                assert self._store.replace_label_if(
                    conversation_id, key, expected=current, value=competing
                )
            return labels

    store = SqlAlchemyConversationStore(db_uri)
    session_id = store.create_conversation().id
    racing = RacingStore(store)
    racing.release.set()
    tracker = ManagedLaunchTracker(wall_clock=lambda: 1_700_000_000.0, streak_store=racing)
    _fail_launch(tracker, session_id)
    await poll_until_async(lambda: not tracker._streak_saves)

    assert racing.races == 0
    assert _saved_failure_count(store, session_id) == 3
    backoff = await tracker.load_unattended_backoff(session_id)
    assert backoff is not None
    assert backoff[0].failures == 3
    assert "did not come online" in backoff[0].error


@pytest.mark.usefixtures("shared_launch_failure_streaks")
async def test_late_saved_success_drops_failures_before_it(db_uri: str) -> None:
    """A success whose save lands after a later failure was saved elsewhere still drops
    the failures before it, so the later failure counts as the first."""
    store = SqlAlchemyConversationStore(db_uri)
    session_id = store.create_conversation().id
    early = ManagedLaunchTracker(wall_clock=lambda: 1_700_000_000.0, streak_store=store)
    _fail_launch(early, session_id)
    await poll_until_async(lambda: _saved_failure_count(store, session_id) == 1)

    held = _HeldStreakStore(store)
    succeeded = ManagedLaunchTracker(wall_clock=lambda: 1_700_000_100.0, streak_store=held)
    succeeded.begin(session_id)
    succeeded.finish(session_id)
    late = ManagedLaunchTracker(wall_clock=lambda: 1_700_000_200.0, streak_store=store)
    _fail_launch(late, session_id)
    await poll_until_async(lambda: _saved_failure_count(store, session_id) == 2)

    held.release.set()
    await poll_until_async(lambda: not succeeded._streak_saves)
    assert _saved_failure_count(store, session_id) == 1
    backoff = await late.load_unattended_backoff(session_id)
    assert backoff is not None
    assert backoff[0].failures == 1


@pytest.mark.usefixtures("shared_launch_failure_streaks")
async def test_draining_launch_failure_saves_waits_for_a_pending_save(db_uri: str) -> None:
    """Shutdown waits for a save still in flight instead of dropping the failure."""
    store = SqlAlchemyConversationStore(db_uri)
    session_id = store.create_conversation().id
    held = _HeldStreakStore(store)
    tracker = ManagedLaunchTracker(streak_store=held)
    _fail_launch(tracker, session_id)
    threading.Timer(0.2, held.release.set).start()

    await tracker.drain_streak_saves()

    assert _saved_failure_count(store, session_id) == 1


@pytest.mark.usefixtures("shared_launch_failure_streaks")
async def test_saved_launch_failure_streak_past_its_wait_does_not_hold_back(db_uri: str) -> None:
    """A saved streak whose wait ran out lets an automation try again, and its next
    failure waits longer."""
    store = SqlAlchemyConversationStore(db_uri)
    session_id = store.create_conversation().id
    wall = [1_700_000_000.0]
    before = ManagedLaunchTracker(wall_clock=lambda: wall[0], streak_store=store)
    _fail_launch(before, session_id)
    await poll_until_async(lambda: _saved_launch_failures(store, session_id) is not None)

    wall[0] += 15 * 60 + 1
    after = ManagedLaunchTracker(
        clock=lambda: wall[0], wall_clock=lambda: wall[0], streak_store=store
    )
    assert await after.load_unattended_backoff(session_id) is None
    _fail_launch(after, session_id)
    await poll_until_async(
        lambda: '"failures":2' in (_saved_launch_failures(store, session_id) or "")
    )
    backoff = await after.load_unattended_backoff(session_id)
    assert backoff is not None
    assert backoff[1] == pytest.approx(30 * 60)


@pytest.mark.usefixtures("shared_launch_failure_streaks")
async def test_saved_launch_failure_streak_fits_a_label_and_is_server_owned(db_uri: str) -> None:
    """A long failure detail is cut to fit the label, which clients can't write or clear."""
    from omnigent.chrome_browser_desktop_binding import server_owned_label
    from omnigent.db.db_models import LABEL_VALUE_MAX_LEN
    from omnigent.server.managed_hosts import MANAGED_LAUNCH_FAILURES_LABEL_KEY

    assert server_owned_label(MANAGED_LAUNCH_FAILURES_LABEL_KEY)
    store = SqlAlchemyConversationStore(db_uri)
    session_id = store.create_conversation().id
    tracker = ManagedLaunchTracker(streak_store=store)
    tracker.begin(session_id)
    tracker.fail(session_id, '"\\\u00e9' * 400)
    await poll_until_async(lambda: _saved_launch_failures(store, session_id) is not None)
    saved = _saved_launch_failures(store, session_id)
    assert saved is not None
    assert len(saved) <= LABEL_VALUE_MAX_LEN

    restarted = ManagedLaunchTracker(streak_store=store)
    backoff = await restarted.load_unattended_backoff(session_id)
    assert backoff is not None
    assert backoff[0].failures == 1


@pytest.mark.usefixtures("shared_launch_failure_streaks")
async def test_unreadable_saved_launch_failure_streak_is_ignored(db_uri: str) -> None:
    """A label this server can't parse neither holds the session back nor stops a save."""
    from omnigent.server.managed_hosts import MANAGED_LAUNCH_FAILURES_LABEL_KEY

    store = SqlAlchemyConversationStore(db_uri)
    session_id = store.create_conversation().id
    store.set_labels(session_id, {MANAGED_LAUNCH_FAILURES_LABEL_KEY: "not json"})
    tracker = ManagedLaunchTracker(streak_store=store)
    assert await tracker.load_unattended_backoff(session_id) is None
    _fail_launch(tracker, session_id)
    await poll_until_async(
        lambda: '"failures":1' in (_saved_launch_failures(store, session_id) or "")
    )


# ── Gensee sandbox provider ─────────────────────────────────


@pytest.mark.usefixtures("shared_launch_failure_streaks")
async def test_deleting_a_session_leaves_no_saved_launch_streak(db_uri: str) -> None:
    """A deleted session's launch outcomes are never saved, even by a save already
    writing when the deletion runs, so no label outlives the session."""
    from omnigent.server.managed_hosts import MANAGED_LAUNCH_FAILURES_LABEL_KEY

    store = SqlAlchemyConversationStore(db_uri)
    key = MANAGED_LAUNCH_FAILURES_LABEL_KEY

    class HeldWriteStore(_HeldStreakStore):
        """Holds each conditional write until *release*, as a slow database would."""

        def __init__(self, store: SqlAlchemyConversationStore) -> None:
            super().__init__(store)
            self.writing = threading.Event()

        def get_labels(self, conversation_id: str, keys: tuple[str, ...]) -> dict[str, str]:
            return self._store.get_labels(conversation_id, keys)

        def replace_label_if(
            self,
            conversation_id: str,
            key: str,
            *,
            expected: str | None,
            value: str | None,
            require_conversation: bool = False,
        ) -> bool:
            if value is not None:
                self.writing.set()
                assert self.release.wait(10)
            return super().replace_label_if(
                conversation_id,
                key,
                expected=expected,
                value=value,
                require_conversation=require_conversation,
            )

    # A launch still running when its session is deleted settles later as a success.
    session_id = store.create_conversation().id
    tracker = ManagedLaunchTracker(streak_store=store)
    tracker.begin(session_id)
    with tracker.deleting(session_id):
        assert await store.delete_conversation(session_id)
    tracker.forget(session_id)
    tracker.finish(session_id)
    assert _streak_save_tasks() == []
    assert store.get_labels(session_id, (key,)) == {}

    # A failure's save is mid-write when the session is deleted.
    session_id = store.create_conversation().id
    held = HeldWriteStore(store)
    tracker = ManagedLaunchTracker(streak_store=held)
    _fail_launch(tracker, session_id)
    assert await asyncio.to_thread(held.writing.wait, 10)
    with tracker.deleting(session_id):
        assert await store.delete_conversation(session_id)
        held.release.set()
        await poll_until_async(lambda: not _streak_save_tasks())
    tracker.forget(session_id)
    assert store.get_labels(session_id, (key,)) == {}

    # Another replica deletes the session while this one's launches run; they settle
    # after, as a failure and as a success.
    deleting_replica = ManagedLaunchTracker(streak_store=store)
    launching_replica = ManagedLaunchTracker(streak_store=store)
    failed_id = store.create_conversation().id
    succeeded_id = store.create_conversation().id
    for session_id in (failed_id, succeeded_id):
        launching_replica.begin(session_id)
        with deleting_replica.deleting(session_id):
            assert await store.delete_conversation(session_id)
        deleting_replica.forget(session_id)
    launching_replica.fail(failed_id, "managed host did not come online within 120s")
    launching_replica.finish(succeeded_id)
    await launching_replica.drain_streak_saves()
    for session_id in (failed_id, succeeded_id):
        assert store.get_conversation(session_id) is None
        assert store.get_labels(session_id, (key,)) == {}
    assert launching_replica._unsaved == {}


@pytest.mark.usefixtures("shared_launch_failure_streaks")
async def test_late_saved_success_does_not_lengthen_the_wait_of_failures_after_it(
    db_uri: str,
) -> None:
    """A success saved after five later failures leaves exactly those counted, so the
    wait is the fourth failure's, not the capped one."""
    store = SqlAlchemyConversationStore(db_uri)
    session_id = store.create_conversation().id
    wall = [1_700_000_010.0]
    failing = ManagedLaunchTracker(wall_clock=lambda: wall[0], streak_store=store)
    for _ in range(5):
        _fail_launch(failing, session_id)
        await poll_until_async(lambda: not failing._streak_saves)
        wall[0] += 10.0
    assert _saved_failure_count(store, session_id) == 5

    # Its launch succeeded between the first and second failures; its save lands now.
    succeeded = ManagedLaunchTracker(wall_clock=lambda: 1_700_000_015.0, streak_store=store)
    succeeded.begin(session_id)
    succeeded.finish(session_id)
    await poll_until_async(lambda: not succeeded._streak_saves)

    assert _saved_failure_count(store, session_id) == 4
    restarted = ManagedLaunchTracker(wall_clock=lambda: wall[0], streak_store=store)
    backoff = await restarted.load_unattended_backoff(session_id)
    assert backoff is not None
    assert backoff[0].failures == 4
    assert unattended_relaunch_backoff_s(4) < unattended_relaunch_backoff_s(5)


@pytest.mark.usefixtures("shared_launch_failure_streaks")
async def test_launch_outcomes_during_a_stalled_save_share_one_bounded_save(
    db_uri: str,
) -> None:
    """While the store stalls, a session's further outcomes start no more saves and keep
    a bounded history; the one save then writes them all."""
    from omnigent.server import managed_hosts

    store = SqlAlchemyConversationStore(db_uri)
    session_id = store.create_conversation().id
    held = _HeldStreakStore(store)
    wall = [1_700_000_000.0]
    tracker = ManagedLaunchTracker(wall_clock=lambda: wall[0], streak_store=held)
    tracker.begin(session_id)
    tracker.finish(session_id)
    for _ in range(50):
        wall[0] += 1.0
        _fail_launch(tracker, session_id)
    await asyncio.sleep(0)

    assert len(_streak_save_tasks()) == 1
    unsaved = tracker._unsaved[session_id]
    assert unsaved.failures == 50
    assert len(unsaved.failed_at) == managed_hosts._PERSISTED_STREAK_RECENT_FAILURES

    held.release.set()
    await poll_until_async(lambda: not tracker._streak_saves)
    assert _saved_failure_count(store, session_id) == 50
    assert session_id not in tracker._unsaved


@pytest.mark.usefixtures("shared_launch_failure_streaks")
async def test_turning_saving_on_keeps_a_backoff_counted_while_it_was_off(
    db_uri: str,
) -> None:
    """Failures counted with saving off keep their backoff once it's turned on, over no
    label or an older one, and are saved with the next failure, unless a later success
    was saved."""
    store = SqlAlchemyConversationStore(db_uri)
    wall = [1_700_000_000.0]
    tracker = ManagedLaunchTracker(wall_clock=lambda: wall[0], streak_store=store)
    unlabelled, stale, reset = (store.create_conversation().id for _ in range(3))

    _fail_launch(tracker, stale)
    await poll_until_async(lambda: not tracker._streak_saves)
    assert _saved_failure_count(store, stale) == 1
    wall[0] += 10.0
    with serving_features(set()):
        for session_id in (unlabelled, unlabelled, unlabelled, stale, stale, reset):
            _fail_launch(tracker, session_id)

    for session_id in (unlabelled, stale):
        backoff = await tracker.load_unattended_backoff(session_id)
        assert backoff is not None
        assert backoff[0].failures == 3

    # The next failure is saved on top of them, here and for every replica.
    wall[0] += 10.0
    for session_id in (unlabelled, stale):
        _fail_launch(tracker, session_id)
    await poll_until_async(lambda: not tracker._streak_saves)
    fresh = ManagedLaunchTracker(wall_clock=lambda: wall[0], streak_store=store)
    for session_id in (unlabelled, stale):
        assert tracker._failure_streaks[session_id].failures == 4
        assert _saved_failure_count(store, session_id) == 4
        backoff = await fresh.load_unattended_backoff(session_id)
        assert backoff is not None
        assert backoff[0].failures == 4

    # Another replica's launch succeeds after the failure counted here.
    wall[0] += 10.0
    elsewhere = ManagedLaunchTracker(wall_clock=lambda: wall[0], streak_store=store)
    elsewhere.begin(reset)
    elsewhere.finish(reset)
    await poll_until_async(lambda: _saved_failure_count(store, reset) == 0)
    assert await tracker.load_unattended_backoff(reset) is None
    assert reset not in tracker._failed_while_unsaved


async def test_launch_failure_streaks_with_the_flag_off_touch_no_store(db_uri: str) -> None:
    """Off, launch outcomes and unattended checks run no SQL and start no save, and
    the streak is counted in memory as before; turning it off stops a save mid-read."""
    store = SqlAlchemyConversationStore(db_uri)
    session_id = store.create_conversation().id
    now = [1_000.0]
    with serving_features(set()), recorded_statements(db_uri) as statements:
        tracker = ManagedLaunchTracker(clock=lambda: now[0], streak_store=store)
        _fail_launch(tracker, session_id)
        _fail_launch(tracker, session_id)
        backoff = await tracker.load_unattended_backoff(session_id, host_seen_at=now[0])
        tracker.begin(session_id)
        tracker.finish(session_id)
        cleared = await tracker.load_unattended_backoff(session_id)
        assert _streak_save_tasks() == []
    assert statements == []
    assert backoff is not None
    assert backoff[0].failures == 2
    assert backoff[1] == unattended_relaunch_backoff_s(2)
    assert cleared is None

    # Turned off while a save is reading: it writes nothing.
    held = _HeldStreakStore(store)
    with serving_features({Feature.SHARED_LAUNCH_FAILURE_STREAKS}) as features:
        tracker = ManagedLaunchTracker(streak_store=held)
        _fail_launch(tracker, session_id)
        await asyncio.sleep(0)
        features.discard(Feature.SHARED_LAUNCH_FAILURE_STREAKS)
        held.release.set()
        await poll_until_async(lambda: not tracker._streak_saves)
    assert _saved_launch_failures(store, session_id) is None
    assert tracker._unsaved == {}


def test_parse_gensee_builds_core_launcher() -> None:
    """The built-in Gensee provider receives its validated server config."""
    from omnigent.onboarding.sandboxes.gensee import GenseeSandboxLauncher

    deployment = parse_sandbox_config(
        {
            "provider": "gensee",
            "server_url": "https://omnigent.example.com",
            "gensee": {
                "endpoint": "https://sandbox.example.com/control/",
                "api_token_env": "CUSTOM_GENSEE_TOKEN",
                "workspace_root": "/srv/gensee/workspaces",
                "operation_timeout_s": 600,
                "poll_interval_s": 1,
                "request_timeout_s": 30,
                "retry_timeout_s": 0,
                "env": ["OPENAI_API_KEY", "GIT_TOKEN"],
            },
        }
    )

    assert deployment is not None
    config = deployment.default
    assert config.provider == "gensee"
    assert config.managed_launch_supported is True
    assert config.token_ttl_s == 7 * 24 * 3600
    launcher = config.launcher_factory()
    assert isinstance(launcher, GenseeSandboxLauncher)
    assert launcher.endpoint == "https://sandbox.example.com/control"
    assert launcher.api_token_env == "CUSTOM_GENSEE_TOKEN"
    assert str(launcher.workspace_root) == "/srv/gensee/workspaces"
    assert launcher.retry_timeout_s == 0
    assert launcher.env == ("OPENAI_API_KEY", "GIT_TOKEN")


def test_parse_gensee_uses_safe_defaults() -> None:
    """A minimal Gensee block targets the production control endpoint."""
    from omnigent.onboarding.sandboxes.gensee import GenseeSandboxLauncher

    deployment = parse_sandbox_config(
        {
            "provider": "gensee",
            "server_url": "https://omnigent.example.com",
        }
    )

    assert deployment is not None
    launcher = deployment.default.launcher_factory()
    assert isinstance(launcher, GenseeSandboxLauncher)
    assert launcher.endpoint == "https://sandbox.gensee.ai"
    assert launcher.api_token_env == "GENSEE_CONTROLLER_API_TOKEN"


def test_parse_gensee_rejects_unknown_config_key() -> None:
    with pytest.raises(ValueError, match=r"sandbox\.gensee.*unknown"):
        parse_sandbox_config(
            {
                "provider": "gensee",
                "server_url": "https://omnigent.example.com",
                "gensee": {"project": "not-a-public-provider-setting"},
            }
        )


@pytest.mark.parametrize(
    "gensee",
    [
        {"endpoint": "http://sandbox.example.com"},
        {"api_token_env": "NOT-AN-ENV"},
        {"workspace_root": "relative"},
        {"operation_timeout_s": 0},
        {"retry_timeout_s": -1},
        {"env": ["NOT-AN-ENV"]},
        {"env": ["DUPLICATE", "DUPLICATE"]},
    ],
)
def test_parse_gensee_rejects_invalid_config(gensee: dict[str, object]) -> None:
    with pytest.raises(ValueError, match=r"sandbox\.gensee"):
        parse_sandbox_config(
            {
                "provider": "gensee",
                "server_url": "https://omnigent.example.com",
                "gensee": gensee,
            }
        )


# ── contributed sandbox providers ───────────────────────────


class _AcmeConfig(BaseModel):
    """Config model for the contributed provider used below."""

    namespace: str = "default"


class _AcmeLauncher(SandboxHostLauncher):
    """Minimal contributed launcher; records the config it was handed."""

    provider: ClassVar[str] = "acme"

    def __init__(self, *, config: _AcmeConfig) -> None:
        self.config = config

    def prepare(self) -> None:
        """No preflight needed for a test double."""

    def provision(self, name: str) -> str:
        """Reserve a name, matching the entrypoint-as-host providers."""
        return name

    def start_host(self, sandbox_id: str, **kwargs: Any) -> str:
        """Return a workspace path without starting anything."""
        return "/workspace"

    def terminate(self, sandbox_id: str) -> None:
        """Nothing to tear down."""


@pytest.fixture
def contributed_acme_provider(monkeypatch: pytest.MonkeyPatch) -> None:
    """Register an `acme` provider through the entry point group.

    Installs a real module under the `omnigent.community.sandbox.*` namespace
    the registry requires, so `instantiate` can import the launcher class
    rather than only resolve its name.
    """
    module_name = f"{COMMUNITY_MODULE_PREFIX}acme"
    module = types.ModuleType(module_name)
    module.AcmeSandboxLauncher = _AcmeLauncher  # type: ignore[attr-defined]
    module.AcmeConfig = _AcmeConfig  # type: ignore[attr-defined]
    monkeypatch.setitem(sys.modules, module_name, module)
    # The registry requires the config model to live in that namespace too,
    # not just the launcher, so both classes have to claim the fake module.
    monkeypatch.setattr(_AcmeLauncher, "__module__", module_name)
    monkeypatch.setattr(_AcmeConfig, "__module__", module_name)

    def _contribution() -> SandboxProviderContribution:
        return SandboxProviderContribution(
            name="omnigent-acme",
            providers={
                "acme": SandboxProviderMetadata(
                    name="acme",
                    launcher_class=f"{module_name}:AcmeSandboxLauncher",
                    config_model=_AcmeConfig,
                    managed_token_ttl_s=1234,
                )
            },
        )

    monkeypatch.setattr(
        "omnigent.onboarding.sandboxes.registry._entry_points",
        lambda: (SimpleNamespace(name="acme", load=lambda: _contribution),),
    )
    reset_plugin_state_for_tests()
    yield
    reset_plugin_state_for_tests()


@pytest.mark.parametrize("manages_profiles", [False, True])
def test_parse_contributed_provider_builds_registry_backed_factory(
    contributed_acme_provider: None,
    monkeypatch: pytest.MonkeyPatch,
    manages_profiles: bool,
) -> None:
    """
    A provider contributed through the entry point group is configurable and
    serves managed sessions, without being named in this module.
    """
    from omnigent.onboarding.sandboxes import registry

    metadata = registry.get_provider_metadata("acme")
    assert metadata is not None
    monkeypatch.setitem(
        registry.plugin_state().providers,
        "acme",
        replace(metadata, manages_profiles=manages_profiles),
    )
    cfg = parse_sandbox_config(
        {
            "provider": "acme",
            "server_url": "https://s.example.com",
            "acme": {"namespace": "sandboxes"},
        }
    )
    assert cfg is not None
    cfg = cfg.default
    assert cfg.provider == "acme"
    # Contributed providers register in order to serve, so the web UI must be
    # told the sandbox option works rather than offered one that 400s.
    assert cfg.managed_launch_supported is True
    assert cfg.token_ttl_s == 1234
    with monkeypatch.context() as no_import:
        no_import.delitem(sys.modules, f"{COMMUNITY_MODULE_PREFIX}acme")
        assert cfg.manages_profiles is manages_profiles

    launcher = cfg.launcher_factory()
    assert isinstance(launcher, _AcmeLauncher)
    # The `sandbox.acme` block reached the launcher through the config_model
    # the registry documents, rather than being silently dropped.
    assert launcher.config.namespace == "sandboxes"


@pytest.mark.parametrize(
    ("manages_profiles", "default_profile_id", "error"),
    [
        (True, "build", None),
        (True, None, None),
        (False, "build", "requires a provider that manages sandbox profiles"),
        (True, "Build!", "must be a profile id"),
        (True, 7, "must be a profile id"),
    ],
)
def test_parse_default_profile_id(
    contributed_acme_provider: None,
    monkeypatch: pytest.MonkeyPatch,
    manages_profiles: bool,
    default_profile_id: object,
    error: str | None,
) -> None:
    """`sandbox.default_profile_id` names a profile only for a profile-managing provider."""
    from omnigent.onboarding.sandboxes import registry

    metadata = registry.get_provider_metadata("acme")
    assert metadata is not None
    monkeypatch.setitem(
        registry.plugin_state().providers,
        "acme",
        replace(metadata, manages_profiles=manages_profiles),
    )
    raw = {
        "provider": "acme",
        "server_url": "https://s.example.com",
        "acme": {"namespace": "sandboxes"},
        "default_profile_id": default_profile_id,
    }
    if error is not None:
        with pytest.raises(ValueError, match=error):
            parse_sandbox_config(raw)
        return
    cfg = parse_sandbox_config(raw)
    assert cfg is not None
    assert cfg.default.default_profile_id == default_profile_id


def test_default_profile_id_belongs_inside_a_provider_entry() -> None:
    """Shared keys reach every listed provider, so a top-level default would mis-apply."""
    with pytest.raises(ValueError, match=r"inside that provider's 'sandbox\.providers' entry"):
        parse_sandbox_config(
            {
                "server_url": "https://s.example.com",
                "default_profile_id": "build",
                "providers": [{"provider": "kubernetes"}],
            }
        )


def test_contributed_provider_config_is_validated(
    contributed_acme_provider: None,
) -> None:
    """A malformed provider block fails at parse time with the provider named."""
    with pytest.raises(ValueError, match=r"acme"):
        parse_sandbox_config(
            {
                "provider": "acme",
                "server_url": "https://s.example.com",
                "acme": {"namespace": ["not", "a", "string"]},
            }
        )


def test_contributed_provider_non_mapping_block_is_rejected(
    contributed_acme_provider: None,
) -> None:
    """A non-mapping ``sandbox.<provider>`` block is rejected at parse time."""
    with pytest.raises(ValueError, match=r"sandbox\.acme"):
        parse_sandbox_config(
            {
                "provider": "acme",
                "server_url": "https://s.example.com",
                "acme": "oops",
            }
        )


def test_unknown_provider_is_still_rejected(contributed_acme_provider: None) -> None:
    """Consulting the registry does not make every name acceptable."""
    with pytest.raises(ValueError, match=r"sandbox\.provider"):
        parse_sandbox_config({"provider": "nope", "server_url": "https://s.example.com"})


def test_builtin_without_a_branch_is_unaffected_by_the_registry(
    contributed_acme_provider: None,
) -> None:
    """
    `lakebox` is registered in the registry AND listed as supported here, but
    has no config branch, so it must keep falling through to the staged
    rejection instead of gaining a launcher from the registry.
    """
    cfg = parse_sandbox_config({"provider": "lakebox", "server_url": "https://s.example.com"})
    assert cfg is not None
    assert cfg.default.managed_launch_supported is False
    with pytest.raises(HTTPException):
        cfg.default.launcher_factory()


def test_agent_sandbox_reuses_the_kubernetes_config_block() -> None:
    """
    `provider: agent_sandbox` reads the same `sandbox.kubernetes` block as the
    Job provider, so switching between them needs no other config change, and
    builds the agent-sandbox launcher.
    """
    from omnigent.onboarding.sandboxes.agent_sandbox import AgentSandboxLauncher

    cfg = parse_sandbox_config(
        {
            "provider": "agent_sandbox",
            "server_url": "http://omnigent.omnigent.svc.cluster.local/",
            "kubernetes": {
                "namespace": "omnigent-sandboxes",
                "secret_name": "omnigent-creds",
                "in_cluster": True,
            },
        }
    )
    assert cfg is not None
    cfg = cfg.default
    assert cfg.provider == "agent_sandbox"
    assert cfg.managed_launch_supported is True
    assert cfg.token_ttl_s == KUBERNETES_MANAGED_TOKEN_TTL_S
    launcher = cfg.launcher_factory()
    assert isinstance(launcher, AgentSandboxLauncher)
    assert launcher.provider == "agent_sandbox"
    # keep_alive is what the managed path needs from it, so it must not be the
    # raising capability default it inherits two levels up.
    assert type(launcher).keep_alive is not SandboxHostLauncher.keep_alive


def test_keep_warm_sets_runner_idle_timeout() -> None:
    """keep_warm_s maps onto runner.idle_timeout_s and is authoritative (wins over
    an explicit value, preserves other runner keys); a no-op when unset."""
    from omnigent.server.managed_hosts import _apply_keep_warm, _parse_keep_warm_s

    assert _parse_keep_warm_s({"keep_warm_s": 30}) == 30
    assert _parse_keep_warm_s({"keep_warm_s": 30.0}) == 30  # whole float ok
    assert _parse_keep_warm_s({"keep_warm_s": 2592000}) == 2592000  # 30-day ceiling ok
    # An oversized value must be rejected at config time: it becomes
    # runner.idle_timeout_s, and the runner's float() would OverflowError on a
    # value this large, stopping the runner from starting.
    for bad in (0, 0.5, 2.9, -5, True, "x", float("nan"), float("inf"), 2592001, 10**400):
        with pytest.raises(ValueError):
            _parse_keep_warm_s({"keep_warm_s": bad})
    assert _apply_keep_warm(None, 30) == {"runner": {"idle_timeout_s": 30}}
    assert (
        _apply_keep_warm({"runner": {"idle_timeout_s": 999}}, 30)["runner"]["idle_timeout_s"] == 30
    )
    assert _apply_keep_warm({"runner": {"foo": 1}}, 30)["runner"] == {
        "foo": 1,
        "idle_timeout_s": 30,
    }
    assert _parse_keep_warm_s({}) is None
    assert _apply_keep_warm({"x": 1}, None) == {"x": 1}
    with pytest.raises(ValueError):
        _parse_keep_warm_s({"keep_warm_s": -5})


@pytest.mark.parametrize("relaunch", [False, True])
async def test_account_deleted_after_provision_terminates_unregistered_sandbox(db_uri, relaunch):
    from omnigent.db.account_authority import account_authority_scope
    from omnigent.server.accounts_store import SqlAlchemyAccountStore

    accounts = SqlAlchemyAccountStore(db_uri)
    account = accounts.create_user_with_password(_OWNER, "test-password-hash")
    hosts = HostStore(db_uri)

    def connect(invocation):
        hosts.upsert_on_connect(invocation.host_id, invocation.host_name, _OWNER)

    fake = FakeSandboxLauncher(on_host_start=connect)
    config = _injected_config(fake)
    host = None
    if relaunch:
        first = await launch_managed_host(config=config, owner=_OWNER, host_store=hosts)
        host = hosts.get_host(first.host_id)
    provision = fake.provision
    unregistered = []

    def delete_after_provision(name):
        sandbox_id = provision(name)
        unregistered.append(sandbox_id)
        assert accounts.delete_user(_OWNER) is True
        return sandbox_id

    fake.provision = delete_after_provision
    with account_authority_scope(_OWNER, account.account_generation):
        with pytest.raises(HTTPException) as error:
            if relaunch:
                await relaunch_managed_host(config=config, host=host, host_store=hosts)
            else:
                await launch_managed_host(config=config, owner=_OWNER, host_store=hosts)
    assert "revoked" in str(error.value.detail)
    assert len(unregistered) == 1
    assert unregistered[0] in fake.terminated
    assert len(fake.host_starts) == (1 if relaunch else 0)


async def test_registration_database_failure_still_attempts_provider_cleanup(db_uri, monkeypatch):
    hosts = HostStore(db_uri)
    fake = FakeSandboxLauncher()

    def unavailable(*args, **kwargs):
        raise RuntimeError("database unavailable")

    monkeypatch.setattr(hosts, "register_managed_host", unavailable)
    monkeypatch.setattr(hosts, "get_host", unavailable)
    with pytest.raises(HTTPException, match="database unavailable"):
        await launch_managed_host(config=_injected_config(fake), owner=_OWNER, host_store=hosts)
    assert len(fake.terminated) == 1
    assert fake.host_starts == []


@pytest.mark.parametrize("waiter_timeout", [False, True])
@pytest.mark.parametrize("started_sandbox_id", [None, "microvm-recovered"])
async def test_siblings_share_one_recovery_across_host_stores(
    db_uri, monkeypatch, waiter_timeout, started_sandbox_id
) -> None:
    if waiter_timeout:
        monkeypatch.setattr(
            "omnigent.server.managed_hosts.MANAGED_LAUNCH_RENDEZVOUS_TIMEOUT_S", 0.05
        )
    monkeypatch.setattr("omnigent.server.managed_hosts.MANAGED_HOST_ONLINE_TIMEOUT_S", 1)
    store = HostStore(db_uri)
    host = store.register_managed_host(
        host_id=uuid.uuid4().hex,
        name="shared-recovery",
        user_id=_OWNER,
        token="old-token",
        provider="modal",
        sandbox_id="old-sandbox",
        token_expires_at=now_epoch() + 3600,
    )
    from omnigent.server.routes._sessions.orchestration import _run_managed_launch
    from omnigent.stores.conversation_store.sqlalchemy_store import SqlAlchemyConversationStore

    conversations = SqlAlchemyConversationStore(db_uri)
    sessions = [conversations.create_conversation() for _ in range(2)]
    workspaces = ["/root/workspace/repo", "/root/workspace/repo/tests"]
    for session, workspace in zip(sessions, workspaces, strict=True):
        conversations.set_host_id(session.id, host.host_id, workspace)

    recovered: list[ManagedHostLaunch] = []

    async def capture_recovery(**kwargs):
        result = await relaunch_managed_host(**kwargs)
        recovered.append(result)
        return result

    monkeypatch.setattr("omnigent.server.managed_hosts.relaunch_managed_host", capture_recovery)

    async def recover(index, host_store):
        tracker = ManagedLaunchTracker()
        tracker.begin(sessions[index].id)
        await _run_managed_launch(
            session_id=sessions[index].id,
            owner=_OWNER,
            sandbox_config=_injected_config(fake),
            repos=[],
            tracker=tracker,
            conversation_store=conversations,
            host_store=host_store,
            host_registry=None,
            tunnel_registry=None,
            relaunch_host=host,
        )
        if index == 1 and waiter_timeout:
            state = tracker.get(sessions[index].id)
            assert state is not None and state.error is not None
            assert "Timed out waiting for shared sandbox recovery" in state.error
        else:
            assert tracker.get(sessions[index].id) is None

    gate = threading.Event()
    fake = FakeSandboxLauncher(
        provision_gate=gate,
        started_sandbox_id=started_sandbox_id,
        on_host_start=lambda invocation: store.upsert_on_connect(
            host_id=invocation.host_id,
            name=invocation.host_name,
            user_id=_OWNER,
        ),
    )
    first = asyncio.create_task(recover(0, store))
    second_store = HostStore(db_uri)
    joined = asyncio.Event()
    original = second_store.claim_managed_recovery
    loop = asyncio.get_running_loop()

    def claim(snapshot: Host, token: str) -> bool:
        result = original(snapshot, token)
        assert not result
        loop.call_soon_threadsafe(joined.set)
        return result

    monkeypatch.setattr(second_store, "claim_managed_recovery", claim)
    second = None
    try:
        async with asyncio.timeout(10):
            while not fake.prepared:
                await asyncio.sleep(0.01)
            second = asyncio.create_task(recover(1, second_store))
            await joined.wait()
            if waiter_timeout:
                await second
                assert not first.done()
            else:
                await asyncio.sleep(1.1)
                assert not second.done()
            gate.set()
            await asyncio.gather(first, second)
        restored = [conversations.get_conversation(session.id) for session in sessions]
        assert [session.workspace for session in restored] == workspaces
        assert {session.host_id for session in restored} == {host.host_id}
        assert len(recovered) == (1 if waiter_timeout else 2)
        assert {result.sandbox_id for result in recovered} == {started_sandbox_id or "sb-fake-1"}
        assert len(fake.provisioned_names) == 1
        assert fake.terminated == ["old-sandbox"]
    finally:
        gate.set()
        if second is not None and not second.done():
            second.cancel()
        await asyncio.gather(
            first, *([second] if second is not None else []), return_exceptions=True
        )


@pytest.mark.parametrize("outcome", ["success", "error", "cancel"])
async def test_recovery_bookkeeping_errors_preserve_launch_outcome(db_uri, monkeypatch, outcome):
    from omnigent.server import managed_hosts

    store = HostStore(db_uri)
    host = store.register_managed_host(
        host_id=uuid.uuid4().hex,
        name="recovery-errors",
        user_id=_OWNER,
        token="initial",
        provider="modal",
        sandbox_id="old",
        token_expires_at=now_epoch() + 3600,
    )
    heartbeat_seen = asyncio.Event()
    loop = asyncio.get_running_loop()
    updates = []

    def unavailable(*args, **kwargs):
        updates.append(kwargs.get("finished", False))
        loop.call_soon_threadsafe(heartbeat_seen.set)
        raise RuntimeError("transient lease database failure")

    expected = ManagedHostLaunch(
        host_id=host.host_id, workspace="/work", sandbox_id="new", sandbox_provider="modal"
    )

    async def launch(**kwargs):
        await asyncio.wait_for(heartbeat_seen.wait(), timeout=2)
        if outcome == "error":
            raise ValueError("original provision failure")
        if outcome == "cancel":
            task = asyncio.current_task()
            assert task is not None
            loop.call_soon(task.cancel)
        return expected

    monkeypatch.setattr(store, "update_managed_recovery", unavailable)
    monkeypatch.setattr(managed_hosts, "_MANAGED_RECOVERY_HEARTBEAT_S", 0.001)
    monkeypatch.setattr(managed_hosts, "_relaunch_managed_host", launch)
    request = asyncio.create_task(
        relaunch_managed_host(
            config=_injected_config(FakeSandboxLauncher()), host=host, host_store=store
        )
    )
    if outcome == "error":
        with pytest.raises(ValueError, match="original provision failure"):
            await request
    elif outcome == "cancel":
        with pytest.raises(asyncio.CancelledError):
            await request
    else:
        assert await request == expected
    assert updates[0] is False and updates[-1] is True


async def test_wait_for_host_online_wakes_on_local_registration(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A host registering on this replica, even mid DB check, ends the wait early."""
    from omnigent.host.frames import HostHelloFrame
    from omnigent.server.host_registry import HostRegistry
    from omnigent.server.managed_hosts import _wait_for_host_online
    from omnigent.server.routes._sessions.common import set_server_host_registry

    monkeypatch.setattr("omnigent.server.managed_hosts._ONLINE_POLL_INTERVAL_S", 30.0)
    loop = asyncio.get_running_loop()
    registry = HostRegistry()
    online = threading.Event()

    def _register() -> None:
        registry.register(
            "host_sandbox",
            SimpleNamespace(),  # type: ignore[arg-type]
            HostHelloFrame(version="0.1.0", frame_protocol_version=1, name="sandbox"),
            owner=_OWNER,
        )

    def _is_online(_host_id: str) -> bool:
        # The host registers between this check and the wait that follows it.
        if online.is_set():
            return True
        online.set()
        loop.call_soon_threadsafe(_register)
        return False

    set_server_host_registry(registry)
    try:
        await asyncio.wait_for(
            _wait_for_host_online(SimpleNamespace(is_online=_is_online), "host_sandbox"),  # type: ignore[arg-type]
            timeout=1.0,
        )
    finally:
        set_server_host_registry(None)


@pytest.mark.parametrize(
    ("registered_age_ms", "expected_process_started_ms", "expected_hello_ms"),
    [
        pytest.param(1500, 1500, 3000, id="first-hello-on-this-replica"),
        pytest.param(None, None, 3000, id="older-host-reports-no-age"),
        pytest.param("elsewhere", None, None, id="hello-on-another-replica"),
    ],
)
async def test_host_startup_timer_logs_the_split_of_the_starting_stage(
    monkeypatch: pytest.MonkeyPatch,
    caplog: pytest.LogCaptureFixture,
    registered_age_ms: int | str | None,
    expected_process_started_ms: int | None,
    expected_hello_ms: int | None,
) -> None:
    """One server log line places the start command, host process start, hello and online."""
    from omnigent.host.frames import HostHelloFrame
    from omnigent.server.host_registry import HostRegistry
    from omnigent.server.managed_hosts import _HostStartupTimer
    from omnigent.server.routes._sessions.common import set_server_host_registry

    now = [1000.0]
    monkeypatch.setattr("omnigent.server.managed_hosts.time.time", lambda: now[0])
    monkeypatch.setattr("omnigent.server.host_registry.time.time", lambda: now[0])
    stages: list[tuple[str, str | None]] = []
    registry = HostRegistry()
    set_server_host_registry(registry)
    caplog.set_level(logging.INFO, logger="omnigent.server.managed_hosts")
    try:
        timer = _HostStartupTimer(lambda stage, details=None: stages.append((stage, details)))
        assert timer.on_stage is not None
        now[0] += 7.0  # cloning is not part of the starting stage
        timer.on_stage("starting")
        now[0] += 2.0
        timer.command_returned()
        now[0] += 1.0
        if registered_age_ms != "elsewhere":
            registry.register(
                "host_sandbox",
                SimpleNamespace(),  # type: ignore[arg-type]
                HostHelloFrame(
                    version="0.1.0",
                    frame_protocol_version=1,
                    name="sandbox",
                    process_age_ms=registered_age_ms,  # type: ignore[arg-type]
                ),
                owner=_OWNER,
            )
        now[0] += 0.5
        timer.log_online("host_sandbox")
    finally:
        set_server_host_registry(None)

    assert stages == [("starting", None)]
    (row,) = [
        r for r in caplog.records if getattr(r, "event_name", None) == "managed_host_startup"
    ]
    assert row.attributes == {
        "host_id": "host_sandbox",
        "start_command_ms": 2000,
        "host_process_started_ms": expected_process_started_ms,
        "host_hello_ms": expected_hello_ms,
        "host_online_ms": 3500,
    }
    # The plain line carries the same split, for deployments without structured logs.
    assert row.getMessage() == (
        "Managed host host_sandbox startup, ms after the starting stage: "
        f"start command returned 2000, host process started {expected_process_started_ms}, "
        f"host hello {expected_hello_ms}, launch saw host online 3500"
    )
    # Launchers that predate the observer keep receiving none.
    assert _HostStartupTimer(None).on_stage is None


async def test_host_startup_timer_never_changes_the_outcome_of_a_start(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Stages reach the observer as the launcher called it, and timing errors are swallowed."""
    from omnigent.server.managed_hosts import _HostStartupTimer

    calls: list[tuple[tuple[object, ...], dict[str, object]]] = []
    timer = _HostStartupTimer(lambda *args, **kwargs: calls.append((args, kwargs)))
    assert timer.on_stage is not None
    timer.on_stage("starting")
    timer.on_stage("action_required", "Sign in on your laptop.")
    timer.on_stage("action_required", details="Sign in on your laptop.")
    assert calls == [
        (("starting",), {}),
        (("action_required", "Sign in on your laptop."), {}),
        (("action_required",), {"details": "Sign in on your laptop."}),
    ]

    # The observer's own failure is the launch's failure, as before the timer existed.
    def _refuse(stage: str) -> None:
        raise RuntimeError(f"observer refused {stage}")

    refusing = _HostStartupTimer(_refuse).on_stage
    assert refusing is not None
    with pytest.raises(RuntimeError, match="observer refused starting"):
        refusing("starting")

    # A failure while reading the registry for the log line stays inside the timer.
    def _broken_registry() -> None:
        raise RuntimeError("registry unavailable")

    monkeypatch.setattr(
        "omnigent.server.routes._sessions.common.get_server_host_registry", _broken_registry
    )
    timer.command_returned()
    timer.log_online("host_sandbox")


async def test_wait_for_host_online_polls_when_the_host_registers_elsewhere(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """With no local registration, the wait still ends once the DB reports the host online."""
    from omnigent.server.host_registry import HostRegistry
    from omnigent.server.managed_hosts import _wait_for_host_online
    from omnigent.server.routes._sessions.common import set_server_host_registry

    monkeypatch.setattr("omnigent.server.managed_hosts._ONLINE_POLL_INTERVAL_S", 0.01)
    checks: list[str] = []

    def _is_online(host_id: str) -> bool:
        checks.append(host_id)
        return len(checks) >= 3

    set_server_host_registry(HostRegistry())
    try:
        await asyncio.wait_for(
            _wait_for_host_online(SimpleNamespace(is_online=_is_online), "host_remote"),  # type: ignore[arg-type]
            timeout=1.0,
        )
    finally:
        set_server_host_registry(None)
    assert checks == ["host_remote"] * 3


@pytest.mark.parametrize(
    ("ready_after", "read_seconds", "timeout_s", "expected_delays", "expected_reads"),
    [
        pytest.param(6, 0, 60, [1, 2, 4, 5, 5], 6, id="backoff-and-cap"),
        pytest.param(None, 0, 6, [1, 2, 3], 3, id="remaining-deadline"),
        pytest.param(None, 7, 6, [], 1, id="database-read-past-deadline"),
    ],
)
async def test_wait_for_host_online_bounds_database_polling(
    monkeypatch: pytest.MonkeyPatch,
    ready_after: int | None,
    read_seconds: int,
    timeout_s: int,
    expected_delays: list[int],
    expected_reads: int,
) -> None:
    import omnigent.server.managed_hosts as managed

    elapsed = 0.0
    reads = 0
    delays: list[float] = []

    # Control only this module's clock and database so event-loop timers remain real.
    def is_online(host_id: str) -> bool:
        nonlocal elapsed, reads
        assert host_id == "host_remote"
        elapsed += read_seconds
        reads += 1
        return ready_after is not None and reads >= ready_after

    async def sleep(delay: float) -> None:
        nonlocal elapsed
        delays.append(delay)
        elapsed += delay

    monkeypatch.setattr(
        managed, "asyncio", SimpleNamespace(to_thread=asyncio.to_thread, sleep=sleep)
    )
    monkeypatch.setattr(managed, "time", SimpleNamespace(monotonic=lambda: elapsed))
    monkeypatch.setattr(managed, "MANAGED_HOST_ONLINE_TIMEOUT_S", timeout_s)
    monkeypatch.setattr(
        "omnigent.server.routes._sessions.common.get_server_host_registry", lambda: None
    )
    store = SimpleNamespace(is_online=is_online)
    if ready_after is None:
        with pytest.raises(HTTPException, match="did not come online") as caught:
            await managed._wait_for_host_online(store, "host_remote")  # type: ignore[arg-type]
        assert caught.value.status_code == 502
    else:
        await managed._wait_for_host_online(store, "host_remote")  # type: ignore[arg-type]
    assert delays == expected_delays
    assert reads == expected_reads


def test_failed_launch_stage_logs_a_bounded_single_line_reason(
    caplog: pytest.LogCaptureFixture, monkeypatch: pytest.MonkeyPatch
) -> None:
    from omnigent.server.routes._sessions import helpers

    reason = "sandbox launch failed: quota\nexceeded for owner " + "x" * 300
    # The publisher is the subject; isolate its external stream sink.
    monkeypatch.setattr("omnigent.runtime.session_stream.publish", lambda _sid, _event: None)
    try:
        with caplog.at_level(logging.INFO):
            helpers._publish_sandbox_status_impl("conv_stage_log", "provisioning")
            helpers._publish_sandbox_status_impl("conv_failed_log", "failed", reason)
    finally:
        helpers._session_sandbox_status_cache.pop("conv_stage_log", None)
        helpers._session_sandbox_status_cache.pop("conv_failed_log", None)
    stage, failure = [
        record
        for record in caplog.records
        if getattr(record, "event_name", None) in {"sandbox_launch_stage", "sandbox_launch_failed"}
    ]
    logged_reason = vars(failure)["attributes"]["error"]
    assert failure.levelno == logging.ERROR
    assert logged_reason.startswith("sandbox launch failed: quota exceeded for owner ")
    assert len(logged_reason) == 200
    assert logged_reason.endswith("…")
    assert vars(stage)["attributes"]["error"] is None
