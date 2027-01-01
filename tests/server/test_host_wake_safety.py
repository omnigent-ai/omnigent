"""Guard shared hosts against unsafe background resumes, duplicate wakes and routing changes."""

from __future__ import annotations

import asyncio
import shlex
import sys
import threading
from collections.abc import Iterator
from contextlib import nullcontext
from dataclasses import replace
from pathlib import Path
from types import ModuleType, SimpleNamespace
from typing import Any, ClassVar

import pytest
from fastapi import HTTPException
from sqlalchemy import update

from omnigent.db.db_models import SqlHost, workspace_scope
from omnigent.db.utils import get_or_create_engine, now_epoch
from omnigent.errors import WrongReplicaError
from omnigent.host.frames import HostHelloFrame
from omnigent.host.identity import HOST_ID_ENV_VAR, HOST_NAME_ENV_VAR, HOST_TOKEN_ENV_VAR
from omnigent.onboarding.sandboxes.agent_sandbox_warm_pool import (
    AgentSandboxWarmPoolLauncher,
    WarmPoolHandle,
)
from omnigent.onboarding.sandboxes.base import RemoteCommandResult
from omnigent.onboarding.sandboxes.types import RepoWorkspace, SandboxCapabilities
from omnigent.runner.transports.ws_tunnel.frames import HelloFrame
from omnigent.runner.transports.ws_tunnel.registry import TunnelRegistry
from omnigent.runtime import session_stream
from omnigent.server import feature_flags
from omnigent.server import managed_hosts as managed
from omnigent.server.feature_flags import Feature, FeatureFlags, serve_feature_flags
from omnigent.server.host_registry import HostRegistry
from omnigent.server.managed_hosts import (
    REQUESTED_HOST_ID_LABEL_KEY,
    ManagedHostLaunch,
    ManagedLaunch,
    ManagedLaunchTracker,
    ManagedSandboxConfig,
    ManagedSandboxDeployment,
    SandboxStageObserver,
    launch_managed_host,
    resume_managed_host,
)
from omnigent.server.routes._sessions.common import _managed_launch_tasks
from omnigent.server.routes._sessions.orchestration import (
    _maybe_wake_stale_resumable_managed_sandbox,
    _publish_sandbox_status,
)
from omnigent.stores import host_store as host_store_module
from omnigent.stores.conversation_store.sqlalchemy_store import SqlAlchemyConversationStore
from omnigent.stores.host_store import HOST_LIVENESS_TTL_S, Host, HostStore
from tests._helpers.polling import poll_until_async
from tests._helpers.statements import recorded_statements
from tests.server.helpers import FakeRunnerWebSocket, FakeSandboxLauncher, HostStartInvocation


class _WakeProviderBase(FakeSandboxLauncher):
    """Model provider state and host registration without provisioning external resources."""

    provider: ClassVar[str] = "example"

    def __init__(self, hosts: HostStore, running: bool | Exception | None) -> None:
        def connect(start: HostStartInvocation) -> None:
            hosts.upsert_on_connect(
                host_id=start.host_id,
                name=start.host_name,
                user_id="owner@example.com",
                managed_token=start.token,
            )

        super().__init__(can_resume=True, on_host_start=connect)
        self.running = running
        self.keyed = False
        self.resume_entered = threading.Event()
        self.resume_gate: threading.Event | None = None
        self.status_entered = threading.Event()
        self.status_gate: threading.Event | None = None
        self.status_results: list[bool | Exception | None] = []
        self.resume_errors: list[Exception] = []

    @property
    def start_count(self) -> int:
        return len(self.host_starts)

    def resume(self, sandbox_id: str) -> None:
        self.resume_entered.set()
        if self.resume_gate is not None:
            assert self.resume_gate.wait(10), "provider resume was never released"
        if self.resume_errors:
            raise self.resume_errors.pop(0)
        super().resume(sandbox_id)

    def start_host(
        self, sandbox_id: str, *, host_config: dict[str, object] | None = None, **kwargs: Any
    ) -> str:
        settings = (host_config or {}).get("host", {})
        assert isinstance(settings, dict)
        self.keyed = settings.get("slice_key_enabled", False)
        return super().start_host(sandbox_id, host_config=host_config, **kwargs)


class _WakeProvider(_WakeProviderBase):
    """Expose scripted provider status separately from a provider without a hook."""

    def is_running(self, sandbox_id: str) -> bool | None:
        self.status_entered.set()
        if self.status_gate is not None:
            assert self.status_gate.wait(10), "provider status was never released"
        running = self.status_results.pop(0) if self.status_results else self.running
        if isinstance(running, Exception):
            raise running
        return running


class _RepositoryProvider(_WakeProvider):
    """Materialize fake remote clones on disk at the provider transport boundary."""

    provider: ClassVar[str] = "agent_sandbox"

    def run(self, sandbox_id: str, command: str, *, check: bool = True) -> RemoteCommandResult:
        result = super().run(sandbox_id, command, check=check)
        if command.startswith("git clone "):
            parts = shlex.split(command)
            destination = Path(parts[-1])
            destination.mkdir(parents=True, exist_ok=True)
            (destination / "source").write_text(parts[-2])
        return result


class _ClassifyingProvider(_WakeProvider):
    """Record runner classifiers at the plain Kubernetes start boundary."""

    provider: ClassVar[str] = "kubernetes"

    def __init__(self, hosts: HostStore, running: bool | Exception | None) -> None:
        super().__init__(hosts, running)
        self.agent_names: list[str | None] = []

    @property
    def capabilities(self) -> SandboxCapabilities:
        return replace(super().capabilities, classifies_runner_by_agent=True)

    def start_host(self, sandbox_id: str, *, agent_name: str | None = None, **kwargs: Any) -> str:
        self.agent_names.append(agent_name)
        return super().start_host(sandbox_id, **kwargs)


@pytest.fixture
def resume_features() -> Iterator[None]:
    previous = feature_flags._serving_feature_flags
    flags = FeatureFlags(enabled_features=frozenset({Feature.MANAGED_RESUME_SINGLE_FLIGHT}))
    serve_feature_flags(lambda: flags)
    try:
        yield
    finally:
        feature_flags._serving_feature_flags = previous


def _record_host_reads(hosts: HostStore, monkeypatch: pytest.MonkeyPatch) -> list[Host | None]:
    """Record each finished host read, so a test can tell when its wakes wait on a flight."""
    read_host = hosts.get_host
    reads: list[Host | None] = []

    def record_read(host_id: str) -> Host | None:
        reads.append(read_host(host_id))
        return reads[-1]

    monkeypatch.setattr(hosts, "get_host", record_read)
    return reads


async def _launch(
    db_uri: str,
    *,
    running: bool | Exception | None,
    keyed: bool = False,
    provider_type: type[_WakeProviderBase] = _WakeProvider,
) -> tuple[HostStore, _WakeProviderBase, ManagedSandboxDeployment, ManagedHostLaunch]:
    hosts = HostStore(db_uri)
    provider = provider_type(hosts, running)
    deployment = ManagedSandboxDeployment.single(
        ManagedSandboxConfig(
            server_url="https://server.example.com",
            launcher_factory=lambda: provider,
            token_ttl_s=3600,
            provider=provider.provider,
        )
    )
    launch = await launch_managed_host(
        config=deployment,
        owner="owner@example.com",
        host_store=hosts,
        host_id="a" * 32 if keyed else None,
    )
    assert hosts.is_online(launch.host_id)
    return hosts, provider, deployment, launch


def _age_heartbeat(db_uri: str, host_id: str) -> None:
    with get_or_create_engine(db_uri).begin() as connection:
        connection.execute(
            update(SqlHost)
            .where(SqlHost.host_id == host_id)
            .values(updated_at=now_epoch() - HOST_LIVENESS_TTL_S - 1)
        )


class _SandboxApiError(Exception):
    def __init__(self, status: int) -> None:
        self.status = status


class _WakeSandboxApi:
    """Model Kubernetes resources and host registration behind the real launcher."""

    def __init__(self, hosts: HostStore, handle: WarmPoolHandle, *, running: bool) -> None:
        self.hosts = hosts
        self.handle = handle
        self.running = running
        self.starts = 0
        self.status_lookups = 0
        self.secret: dict[str, str] = {}

    def close(self) -> None:
        pass

    def get_namespaced_custom_object(
        self, group: str, version: str, namespace: str, plural: str, name: str, **kwargs: Any
    ) -> dict[str, Any]:
        if plural == "sandboxclaims":
            self.status_lookups += 1
            return {
                "metadata": {"uid": self.handle.claim_uid},
                "status": {"sandbox": {"name": self.handle.sandbox_name}},
            }
        return {
            "metadata": {
                "uid": self.handle.sandbox_uid,
                "ownerReferences": [{"uid": self.handle.claim_uid, "controller": True}],
            }
        }

    def read_namespaced_pod(self, name: str, namespace: str, **kwargs: Any) -> SimpleNamespace:
        return SimpleNamespace(
            metadata=SimpleNamespace(
                name=name,
                deletion_timestamp=None,
                owner_references=[SimpleNamespace(uid=self.handle.sandbox_uid, controller=True)],
            ),
            status=SimpleNamespace(phase="Running" if self.running else "Succeeded"),
        )

    def delete_namespaced_pod(self, name: str, namespace: str, **kwargs: Any) -> None:
        self.running = False

    def delete_namespaced_secret(self, name: str, namespace: str, **kwargs: Any) -> None:
        self.secret.clear()

    def create_namespaced_secret(
        self, namespace: str, body: dict[str, Any], **kwargs: Any
    ) -> None:
        self.secret = body["stringData"]

    def create_namespaced_custom_object(self, *args: Any, **kwargs: Any) -> None:
        raise _SandboxApiError(409)

    def patch_namespaced_custom_object(
        self,
        group: str,
        version: str,
        namespace: str,
        plural: str,
        name: str,
        body: dict[str, Any],
        **kwargs: Any,
    ) -> None:
        container = body["spec"]["podTemplate"]["spec"]["containers"][0]
        env = {item["name"]: item.get("value") for item in container["env"]}
        self.hosts.upsert_on_connect(
            host_id=env[HOST_ID_ENV_VAR],
            name=env[HOST_NAME_ENV_VAR],
            user_id="owner@example.com",
            managed_token=self.secret[HOST_TOKEN_ENV_VAR],
        )
        self.starts += 1
        self.running = True


def _install_wake_sdk(monkeypatch: pytest.MonkeyPatch, api: _WakeSandboxApi) -> None:
    """Replace only the optional external SDK; no cluster or credentials are needed."""
    package = ModuleType("kubernetes")
    client = ModuleType("kubernetes.client")
    config = ModuleType("kubernetes.config")
    rest = ModuleType("kubernetes.client.rest")
    client.__dict__.update(
        Configuration=SimpleNamespace,
        ApiClient=lambda *_: api,
        CoreV1Api=lambda *_: api,
        BatchV1Api=lambda *_: api,
        CustomObjectsApi=lambda *_: api,
    )
    config.__dict__.update(
        ConfigException=_SandboxApiError, load_incluster_config=lambda **_: None
    )
    rest.__dict__["ApiException"] = _SandboxApiError
    package.__dict__.update(client=client, config=config)
    for module in (package, client, config, rest):
        monkeypatch.setitem(sys.modules, module.__name__, module)


@pytest.mark.parametrize(
    ("initial_host", "initial_runner", "reconnect_host", "reconnect_runner"),
    [
        (True, True, True, False),
        (False, True, True, False),
        (True, True, False, True),
        (True, False, False, True),
        (True, True, False, False),
    ],
    ids=[
        "host-replaced",
        "host-first-connect",
        "runner-replaced",
        "runner-first-connect",
        "unchanged",
    ],
)
@pytest.mark.usefixtures("resume_features")
async def test_stale_wake_teardown_preserves_reconnections(
    db_uri: str,
    initial_host: bool,
    initial_runner: bool,
    reconnect_host: bool,
    reconnect_runner: bool,
) -> None:
    """A host or runner reconnecting while stale-wake teardown awaits keeps its new tunnel."""
    hosts, provider, deployment, launch = await _launch(db_uri, running=False)
    _age_heartbeat(db_uri, launch.host_id)
    conversations = SqlAlchemyConversationStore(db_uri)
    conv = conversations.create_conversation(
        host_id=launch.host_id, runner_id="runner_wake", workspace=launch.workspace
    )
    host_registry = HostRegistry()
    tunnel_registry = TunnelRegistry()
    host_hello = HostHelloFrame(version="0.1.0", frame_protocol_version=1, name="wake-host")
    runner_hello = HelloFrame(runner_version="0.1.0", frame_protocol_version=1)
    if initial_host:
        stale_host = host_registry.register(
            launch.host_id, FakeRunnerWebSocket(), host_hello, owner="owner@example.com"
        )
        stale_host.last_frame_at = 0
    if initial_runner:
        stale_runner = tunnel_registry.register("runner_wake", FakeRunnerWebSocket(), runner_hello)
        stale_runner.last_frame_monotonic = 0
    state = SimpleNamespace(
        host_store=hosts,
        sandbox_config=deployment,
        managed_launches=ManagedLaunchTracker(),
        host_registry=host_registry,
        tunnel_registry=tunnel_registry,
    )
    provider.status_gate = threading.Event()
    wake = asyncio.create_task(
        _maybe_wake_stale_resumable_managed_sandbox(
            session_id=conv.id,
            conv=conv,
            app_state=state,
            conversation_store=conversations,
            expected_host_id=launch.host_id,
        )
    )
    replacement_host = None
    replacement_runner = None
    pending = None
    try:
        assert await asyncio.to_thread(provider.status_entered.wait, 10)
        if reconnect_host:
            replacement_host = host_registry.register(
                launch.host_id, FakeRunnerWebSocket(), host_hello, owner="owner@example.com"
            )
            hosts.upsert_on_connect(
                host_id=launch.host_id, name=host_hello.name, user_id="owner@example.com"
            )
        if reconnect_runner:
            replacement_runner = tunnel_registry.register(
                "runner_wake", FakeRunnerWebSocket(), runner_hello
            )
            pending = tunnel_registry.open_request("runner_wake", "request_during_wake")
    finally:
        provider.status_gate.set()
        # Without a reconnected host, recovery must still wake it and report the missing tunnel.
        with nullcontext() if reconnect_host else pytest.raises(WrongReplicaError):
            assert await wake is False

    try:
        await asyncio.gather(*list(_managed_launch_tasks))
        assert host_registry.get(launch.host_id) is replacement_host
        assert tunnel_registry.get("runner_wake") is replacement_runner
        if pending is not None:
            assert not pending.head_future.done()
            assert replacement_runner is not None
            assert pending.session is replacement_runner
            assert replacement_runner.in_flight["request_during_wake"] is pending
        assert provider.resumed == ([] if reconnect_host else [launch.sandbox_id])
        assert provider.start_count == (1 if reconnect_host else 2)
    finally:
        if pending is not None:
            tunnel_registry.close_request("runner_wake", "request_during_wake", replacement_runner)
            pending.head_future.cancel()
            await asyncio.gather(pending.head_future, return_exceptions=True)


@pytest.mark.parametrize("single_flight", [False, True], ids=["legacy", "coordinated"])
async def test_requestless_wake_preserves_a_running_host_with_a_stale_heartbeat(
    db_uri: str,
    single_flight: bool,
    resume_features: None,
) -> None:
    if not single_flight:
        serve_feature_flags(lambda: FeatureFlags())
    hosts, provider, deployment, launch = await _launch(db_uri, running=True)
    original = provider.host_starts[0].token
    _age_heartbeat(db_uri, launch.host_id)
    assert not hosts.is_online(launch.host_id)
    conversations = SqlAlchemyConversationStore(db_uri)
    conv = conversations.create_conversation(
        agent_id=None, host_id=launch.host_id, workspace=launch.workspace
    )
    state = SimpleNamespace(
        host_store=hosts, sandbox_config=deployment, managed_launches=ManagedLaunchTracker()
    )

    await _maybe_wake_stale_resumable_managed_sandbox(
        session_id=conv.id, conv=conv, app_state=state, conversation_store=conversations
    )

    credential_survived = hosts.resolve_launch_token(launch.host_id, original) is not None
    assert (provider.start_count, credential_survived) == (
        (1, True) if single_flight else (2, False)
    )


@pytest.mark.parametrize(
    "running",
    [None, RuntimeError("provider status unavailable")],
    ids=["hook-unknown", "status-error"],
)
@pytest.mark.usefixtures("resume_features")
async def test_requestless_resume_preserves_a_live_host_when_provider_status_is_unknown(
    db_uri: str, running: Exception | None
) -> None:
    hosts, provider, deployment, launch = await _launch(db_uri, running=running)
    original = provider.host_starts[0].token

    await resume_managed_host(launch.host_id, hosts, deployment, force=True, skip_if_running=True)

    credential_survived = hosts.resolve_launch_token(launch.host_id, original) is not None
    assert (provider.start_count, credential_survived) == (1, True), (
        "unknown provider status restarted a live host and replaced its credential"
    )


@pytest.mark.usefixtures("resume_features")
async def test_requestless_wake_resumes_a_stopped_provider_without_a_status_hook(
    db_uri: str,
) -> None:
    """An absent optional status hook must not strand a stopped host."""
    hosts, provider, deployment, launch = await _launch(
        db_uri, running=None, provider_type=_WakeProviderBase
    )
    original = provider.host_starts[0].token
    _age_heartbeat(db_uri, launch.host_id)
    conversations = SqlAlchemyConversationStore(db_uri)
    conv = conversations.create_conversation(host_id=launch.host_id, workspace=launch.workspace)
    state = SimpleNamespace(
        host_store=hosts, sandbox_config=deployment, managed_launches=ManagedLaunchTracker()
    )

    await _maybe_wake_stale_resumable_managed_sandbox(
        session_id=conv.id, conv=conv, app_state=state, conversation_store=conversations
    )

    credential_survived = hosts.resolve_launch_token(launch.host_id, original) is not None
    assert (len(provider.resumed), provider.start_count, credential_survived) == (1, 2, False)
    assert hosts.is_online(launch.host_id)


@pytest.mark.parametrize("pooled", [False, True], ids=["direct-stopped", "pooled-running"])
@pytest.mark.usefixtures("resume_features")
async def test_requestless_wake_uses_status_only_for_supported_sandbox_handles(
    db_uri: str, monkeypatch: pytest.MonkeyPatch, pooled: bool
) -> None:
    """Direct handles retain automatic recovery while allocation handles retain status safety."""
    hosts, initial, _, launch = await _launch(
        db_uri, running=None, provider_type=_WakeProviderBase
    )
    original = initial.host_starts[0].token
    handle = WarmPoolHandle(
        "runners",
        "claim",
        "11111111-1111-1111-1111-111111111111",
        "sb-fake-1",
        "22222222-2222-2222-2222-222222222222",
    )
    sandbox_id = handle.encode() if pooled else handle.sandbox_name
    api = _WakeSandboxApi(hosts, handle, running=pooled)
    _install_wake_sdk(monkeypatch, api)
    launcher = AgentSandboxWarmPoolLauncher(
        image="host-image:test", namespace=handle.namespace, env=(), in_cluster=True
    )
    with get_or_create_engine(db_uri).begin() as connection:
        connection.execute(
            update(SqlHost)
            .where(SqlHost.host_id == launch.host_id)
            .values(sandbox_provider=launcher.provider, sandbox_id=sandbox_id)
        )
    _age_heartbeat(db_uri, launch.host_id)
    deployment = ManagedSandboxDeployment.single(
        ManagedSandboxConfig(
            server_url="https://server.example.com",
            launcher_factory=lambda: launcher,
            token_ttl_s=3600,
            provider=launcher.provider,
        )
    )
    conversations = SqlAlchemyConversationStore(db_uri)
    conv = conversations.create_conversation(host_id=launch.host_id, workspace=launch.workspace)
    state = SimpleNamespace(
        host_store=hosts, sandbox_config=deployment, managed_launches=ManagedLaunchTracker()
    )

    await _maybe_wake_stale_resumable_managed_sandbox(
        session_id=conv.id, conv=conv, app_state=state, conversation_store=conversations
    )

    credential_survived = hosts.resolve_launch_token(launch.host_id, original) is not None
    assert (api.starts, credential_survived, api.status_lookups) == (
        (0, True, 2) if pooled else (1, False, 0)
    )
    if not pooled:
        assert hosts.is_online(launch.host_id)


@pytest.mark.parametrize(
    ("running", "skip_if_running"),
    [(False, True), (True, False)],
    ids=["confirmed-stop", "explicit-recovery"],
)
@pytest.mark.usefixtures("resume_features")
async def test_confirmed_stop_or_explicit_recovery_still_starts_the_host(
    db_uri: str, running: bool, skip_if_running: bool
) -> None:
    hosts, provider, deployment, launch = await _launch(db_uri, running=running)
    original = provider.host_starts[0].token

    await resume_managed_host(
        launch.host_id, hosts, deployment, force=True, skip_if_running=skip_if_running
    )

    assert provider.start_count == 2
    assert hosts.resolve_launch_token(launch.host_id, original) is None
    assert hosts.is_online(launch.host_id)


@pytest.mark.parametrize(
    ("automatic_force", "repair_skip"),
    [(True, False), (False, True)],
    ids=["skip-intent", "force-intent"],
)
@pytest.mark.parametrize(
    "cancelled", [None, 0, 1], ids=["all-wait", "initiator-cancelled", "waiter-cancelled"]
)
@pytest.mark.usefixtures("resume_features")
async def test_explicit_repair_waits_for_a_deferring_automatic_flight(
    db_uri: str,
    automatic_force: bool,
    repair_skip: bool,
    cancelled: int | None,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    hosts, provider, deployment, launch = await _launch(db_uri, running=False)
    _age_heartbeat(db_uri, launch.host_id)
    provider.status_results = [None]
    original = provider.host_starts[0].token
    provider.status_gate = threading.Event()
    automatic_state = ManagedLaunch(asyncio.Event())
    repairs = [ManagedLaunch(asyncio.Event()) for _ in range(2)]
    automatic = asyncio.create_task(
        resume_managed_host(
            launch.host_id,
            hosts,
            deployment,
            force=automatic_force,
            skip_if_running=True,
            launch_state=automatic_state,
        )
    )
    tasks = [automatic]
    try:
        assert await asyncio.to_thread(provider.status_entered.wait, 10)
        repair_reads = _record_host_reads(hosts, monkeypatch)
        tasks.extend(
            asyncio.create_task(
                resume_managed_host(
                    launch.host_id,
                    hosts,
                    deployment,
                    force=True,
                    skip_if_running=repair_skip,
                    launch_state=state,
                )
            )
            for state in repairs
        )
        # A repair still reading the host when the flight ends would start its own later.
        await poll_until_async(lambda: len(repair_reads) == len(repairs))
        if cancelled is not None:
            tasks[cancelled].cancel()
            with pytest.raises(asyncio.CancelledError):
                await tasks[cancelled]
    finally:
        provider.status_gate.set()
        results = await asyncio.gather(*tasks, return_exceptions=True)

    assert all(result is None for index, result in enumerate(results) if index != cancelled)
    assert automatic_state.left_running_host
    assert all(not state.left_running_host for state in repairs)
    assert (len(provider.resumed), provider.start_count) == (1, 2)
    assert hosts.resolve_launch_token(launch.host_id, original) is None


@pytest.mark.parametrize("repair_fails", [False, True], ids=["repair-succeeds", "repair-fails"])
@pytest.mark.usefixtures("resume_features")
async def test_automatic_wake_after_an_explicit_repair_gets_its_own_result(
    db_uri: str,
    repair_fails: bool,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    # A repair that reconnects in a later second counts as a recovery, which skips the
    # automatic wake's own check.
    now = now_epoch()
    monkeypatch.setattr(host_store_module, "now_epoch", lambda: now)
    hosts, provider, deployment, launch = await _launch(db_uri, running=not repair_fails)
    if repair_fails:
        provider.resume_errors = [RuntimeError("provider resume unavailable")]
    provider.resume_gate = threading.Event()
    repair_state = ManagedLaunch(asyncio.Event())
    automatic_state = ManagedLaunch(asyncio.Event())
    repair = asyncio.create_task(
        resume_managed_host(
            launch.host_id,
            hosts,
            deployment,
            force=True,
            launch_state=repair_state,
        )
    )
    tasks = [repair]
    try:
        assert await asyncio.to_thread(provider.resume_entered.wait, 10)
        tasks.append(
            asyncio.create_task(
                resume_managed_host(
                    launch.host_id,
                    hosts,
                    deployment,
                    force=True,
                    skip_if_running=True,
                    launch_state=automatic_state,
                )
            )
        )
        await asyncio.sleep(0)
    finally:
        provider.resume_gate.set()
        results = await asyncio.gather(*tasks, return_exceptions=True)

    if repair_fails:
        assert isinstance(results[0], HTTPException) and results[0].status_code == 502
        assert "provider resume unavailable" in str(results[0].detail)
    else:
        assert results[0] is None
    assert results[1] is None
    assert (len(provider.resumed), provider.start_count) == (1, 2)
    assert not repair_state.left_running_host
    assert automatic_state.left_running_host is not repair_fails
    assert hosts.is_online(launch.host_id)


@pytest.mark.parametrize("difference", ["session-and-repos", "session", "repos"])
@pytest.mark.usefixtures("resume_features")
async def test_incompatible_session_work_is_delivered_after_the_active_resume(
    db_uri: str,
    tmp_path: Path,
    difference: str,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Different sessions or repositories must retain their own setup and progress."""
    hosts, provider, deployment, launch = await _launch(
        db_uri,
        running=False,
        provider_type=_RepositoryProvider,
    )
    _age_heartbeat(db_uri, launch.host_id)
    provider._home = str(tmp_path)
    conversations = SqlAlchemyConversationStore(db_uri)
    sessions = [
        conversations.create_conversation(host_id=launch.host_id, workspace=launch.workspace)
        for _ in range(2)
    ]
    repos = [
        RepoWorkspace(f"https://git.example.com/{name}.git", None, name)
        for name in ("first", "second")
    ]
    stages: list[list[str]] = [[], []]

    def first_stage(stage: str, details: str | None = None) -> None:
        stages[0].append(stage)

    def second_stage(stage: str, details: str | None = None) -> None:
        stages[1].append(stage)

    provider.resume_gate = threading.Event()
    first = asyncio.create_task(
        resume_managed_host(
            launch.host_id,
            hosts,
            deployment,
            force=True,
            session_id=sessions[0].id,
            repos=[repos[0]],
            on_stage=first_stage,
        )
    )
    tasks = [first]
    different_session = difference in {"session-and-repos", "session"}
    different_repos = difference in {"session-and-repos", "repos"}
    own_stage = difference == "session-and-repos"
    try:
        assert await asyncio.to_thread(provider.resume_entered.wait, 10)
        reads = _record_host_reads(hosts, monkeypatch)
        tasks.extend(
            asyncio.create_task(
                resume_managed_host(
                    launch.host_id,
                    hosts,
                    deployment,
                    force=True,
                    session_id=sessions[1 if different_session else 0].id,
                    repos=[repos[1 if different_repos else 0]],
                    on_stage=second_stage if own_stage else first_stage,
                )
            )
            for _ in range(2)
        )
        # A wake still reading the host when the others end would start a third resume.
        await poll_until_async(lambda: len(reads) == 2)
    finally:
        provider.resume_gate.set()
        await asyncio.gather(*tasks)

    assert (len(provider.resumed), provider.start_count) == (2, 3)
    assert (tmp_path / "workspace" / "first" / "source").read_text() == repos[0].url
    if different_repos:
        assert (tmp_path / "workspace" / "second" / "source").read_text() == repos[1].url
    if own_stage:
        assert stages == [["cloning", "starting"], ["cloning", "starting"]]
    else:
        assert stages == [["cloning", "starting", "cloning", "starting"], []]


@pytest.mark.parametrize("single_flight", [False, True], ids=["default", "lease-enabled"])
async def test_overlapping_compatible_wakes_resume_their_host_once(
    db_uri: str, single_flight: bool, resume_features: None, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A second forced wake of the same session leaves the host the first one recovered."""
    if not single_flight:
        serve_feature_flags(lambda: FeatureFlags())
    # Provider status can lag a successful resume; registration proves this wake succeeded.
    hosts, provider, deployment, launch = await _launch(db_uri, running=False)
    _age_heartbeat(db_uri, launch.host_id)
    conversations = SqlAlchemyConversationStore(db_uri)
    session = conversations.create_conversation(
        agent_id=None, host_id=launch.host_id, workspace=launch.workspace
    )
    lock = _QueuedWakeLock()
    monkeypatch.setitem(managed._resume_locks, launch.host_id, lock)
    provider.resume_gate = threading.Event()

    def wake() -> asyncio.Task[None]:
        return asyncio.create_task(
            resume_managed_host(
                launch.host_id,
                hosts,
                deployment,
                session_id=session.id,
                force=True,
                skip_if_running=True,
            )
        )

    tasks = [wake()]
    try:
        assert await asyncio.to_thread(provider.resume_entered.wait, 10)
        tasks.append(wake())
        if single_flight:
            flight = managed._resume_tasks.get(launch.host_id)
            assert flight is not None
            async with asyncio.timeout(5):
                while flight.waiters < 2:
                    await asyncio.sleep(0.01)
        else:
            await asyncio.wait_for(lock.queued.wait(), 5)
    finally:
        provider.resume_gate.set()
        await asyncio.gather(*tasks)

    assert (len(provider.resumed), provider.start_count) == (1, 2)
    assert hosts.is_online(launch.host_id)


class _QueuedWakeLock(asyncio.Lock):
    """Signal when a wake queues behind the current holder of a real lock."""

    def __init__(self) -> None:
        super().__init__()
        self.acquiring = asyncio.Event()
        self.queued = asyncio.Event()
        self.released = asyncio.Event()

    async def acquire(self) -> bool:
        self.acquiring.set()
        if self.locked():
            self.queued.set()
        return await super().acquire()

    def release(self) -> None:
        # Event waiters run before the lock's woken waiter, exposing the release gap.
        self.released.set()
        super().release()


@pytest.mark.parametrize("single_flight", [False, True], ids=["default", "lease-enabled"])
async def test_overlapping_forced_wakes_stamp_the_second_agents_classifier(
    db_uri: str, single_flight: bool, resume_features: None, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A waiting forced wake must stamp its agent's classifier after another agent recovers."""
    if not single_flight:
        serve_feature_flags(lambda: FeatureFlags())
    hosts, provider, deployment, launch = await _launch(
        db_uri, running=False, provider_type=_ClassifyingProvider
    )
    assert isinstance(provider, _ClassifyingProvider)
    _age_heartbeat(db_uri, launch.host_id)
    conversations = SqlAlchemyConversationStore(db_uri)
    sessions = [
        conversations.create_conversation(host_id=launch.host_id, workspace=launch.workspace)
        for _ in range(2)
    ]
    lock = _QueuedWakeLock()
    monkeypatch.setitem(managed._resume_locks, launch.host_id, lock)
    provider.resume_gate = threading.Event()

    async def wake(index: int, agent_name: str) -> None:
        # Queue distinct intents at the host lock independently of the outer flight registry.
        await managed._resume_managed_host(
            launch.host_id,
            hosts,
            deployment,
            session_id=sessions[index].id,
            repos=(),
            force=True,
            seen_at=None,
            skip_if_running=False,
            on_stage=None,
            agent_name=agent_name,
            slice_key_enabled=False,
            launch_state=None,
        )

    tasks = [asyncio.create_task(wake(0, "first-agent"))]
    try:
        assert await asyncio.to_thread(provider.resume_entered.wait, 10)
        tasks.append(asyncio.create_task(wake(1, "second-agent")))
        await asyncio.wait_for(lock.queued.wait(), 5)
    finally:
        provider.resume_gate.set()
        await asyncio.gather(*tasks)

    assert provider.agent_names == [None, "first-agent", "second-agent"]
    assert hosts.is_online(launch.host_id)


@pytest.mark.parametrize("single_flight", [False, True], ids=["default", "lease-enabled"])
async def test_overlapping_forced_wakes_from_different_sessions_preserve_first_token(
    db_uri: str, single_flight: bool, resume_features: None, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A recovered host keeps its first wake's credential when another session wakes it."""
    if not single_flight:
        serve_feature_flags(lambda: FeatureFlags())
    hosts, provider, deployment, launch = await _launch(db_uri, running=False)
    _age_heartbeat(db_uri, launch.host_id)
    conversations = SqlAlchemyConversationStore(db_uri)
    sessions = [
        conversations.create_conversation(host_id=launch.host_id, workspace=launch.workspace)
        for _ in range(2)
    ]
    lock = _QueuedWakeLock()
    monkeypatch.setitem(managed._resume_locks, launch.host_id, lock)
    provider.resume_gate = threading.Event()
    first = asyncio.create_task(
        resume_managed_host(
            launch.host_id, hosts, deployment, session_id=sessions[0].id, force=True
        )
    )
    tasks = [first]
    try:
        assert await asyncio.to_thread(provider.resume_entered.wait, 10)
        baseline_read = asyncio.Event()
        loop = asyncio.get_running_loop()
        original_read = hosts.get_host

        def read(host_id: str, *, include_deleted: bool = False) -> Host | None:
            host = original_read(host_id, include_deleted=include_deleted)
            if host_id == launch.host_id:
                loop.call_soon_threadsafe(baseline_read.set)
            return host

        monkeypatch.setattr(hosts, "get_host", read)
        tasks.append(
            asyncio.create_task(
                resume_managed_host(
                    launch.host_id, hosts, deployment, session_id=sessions[1].id, force=True
                )
            )
        )
        if single_flight:
            # A different session waits on the active flight before it can reach the lock.
            await asyncio.wait_for(baseline_read.wait(), 5)
        else:
            await asyncio.wait_for(lock.queued.wait(), 5)
    finally:
        provider.resume_gate.set()
        await asyncio.gather(*tasks)

    assert (len(provider.resumed), provider.start_count) == (1, 2)
    assert hosts.is_online(launch.host_id)
    assert hosts.resolve_launch_token(launch.host_id, provider.host_starts[1].token) is not None


@pytest.mark.parametrize("single_flight", [False, True], ids=["default", "lease-enabled"])
async def test_forced_wake_queued_on_host_lock_preserves_recovered_host(
    db_uri: str, single_flight: bool, resume_features: None, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A heartbeat while a forced wake waits on the host lock prevents a second restart."""
    # Start outside the flight registry so the contender queues on the per-host lock.
    serve_feature_flags(lambda: FeatureFlags())
    hosts, provider, deployment, launch = await _launch(db_uri, running=False)
    _age_heartbeat(db_uri, launch.host_id)
    lock = _QueuedWakeLock()
    monkeypatch.setitem(managed._resume_locks, launch.host_id, lock)
    provider.resume_gate = threading.Event()
    first = asyncio.create_task(resume_managed_host(launch.host_id, hosts, deployment))
    tasks = [first]
    try:
        assert await asyncio.to_thread(provider.resume_entered.wait, 10)
        if single_flight:
            serve_feature_flags(
                lambda: FeatureFlags(
                    enabled_features=frozenset({Feature.MANAGED_RESUME_SINGLE_FLIGHT})
                )
            )
        tasks.append(
            asyncio.create_task(resume_managed_host(launch.host_id, hosts, deployment, force=True))
        )
        await asyncio.wait_for(lock.queued.wait(), 5)
    finally:
        provider.resume_gate.set()
        await asyncio.gather(*tasks)

    assert (len(provider.resumed), provider.start_count) == (1, 2)
    assert hosts.is_online(launch.host_id)
    assert hosts.resolve_launch_token(launch.host_id, provider.host_starts[1].token) is not None


@pytest.mark.parametrize("single_flight", [False, True], ids=["default", "lease-enabled"])
async def test_forced_wake_entering_lock_release_gap_preserves_recovered_host(
    db_uri: str, single_flight: bool, resume_features: None, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A forced wake entering before a queued waiter runs preserves that waiter's recovery."""
    hosts, provider, deployment, launch = await _launch(db_uri, running=False)
    _age_heartbeat(db_uri, launch.host_id)
    lock = _QueuedWakeLock()
    monkeypatch.setitem(managed._resume_locks, launch.host_id, lock)
    provider.status_results = [True]
    provider.status_gate = threading.Event()
    provider.resume_gate = threading.Event()
    state = ManagedLaunch(asyncio.Event())

    async def wake(*, skip_if_running: bool = False) -> None:
        # Exercise lock contention independently of the outer task-sharing registry.
        await managed._resume_managed_host(
            launch.host_id,
            hosts,
            deployment,
            session_id=None,
            repos=(),
            force=True,
            seen_at=None,
            skip_if_running=skip_if_running,
            on_stage=None,
            agent_name=None,
            slice_key_enabled=False,
            launch_state=state if skip_if_running else None,
        )

    async def wake_in_gap() -> None:
        await lock.released.wait()
        assert not lock.locked()
        await wake()

    tasks = [asyncio.create_task(wake(skip_if_running=True))]
    try:
        assert await asyncio.to_thread(provider.status_entered.wait, 10)
        if not single_flight:
            serve_feature_flags(lambda: FeatureFlags())
        tasks.append(asyncio.create_task(wake()))
        await asyncio.wait_for(lock.queued.wait(), 5)
        # Discard the queued wake's signal so the gap entrant must reach acquire itself.
        lock.acquiring.clear()
        tasks.append(asyncio.create_task(wake_in_gap()))
        provider.status_gate.set()
        assert await asyncio.to_thread(provider.resume_entered.wait, 10)
        await asyncio.wait_for(lock.acquiring.wait(), 5)
    finally:
        provider.status_gate.set()
        provider.resume_gate.set()
        await asyncio.gather(*tasks)

    assert state.left_running_host
    assert provider.resumed == [launch.sandbox_id]
    assert hosts.is_online(launch.host_id)
    assert hosts.resolve_launch_token(launch.host_id, provider.host_starts[1].token) is not None
    assert launch.host_id not in managed._resume_entries


@pytest.mark.parametrize("single_flight", [False, True], ids=["default", "lease-enabled"])
async def test_online_wake_leaves_no_resume_lock_or_entry(
    db_uri: str, single_flight: bool, resume_features: None
) -> None:
    """An already online host needs no retained resume lock or in-flight entry."""
    if not single_flight:
        serve_feature_flags(lambda: FeatureFlags())
    hosts, provider, deployment, launch = await _launch(db_uri, running=True)
    initial_start = provider.host_starts[0]

    await resume_managed_host(launch.host_id, hosts, deployment)

    assert launch.host_id not in managed._resume_locks
    assert launch.host_id not in managed._resume_entries
    assert provider.resumed == []
    assert provider.host_starts == [initial_start]
    assert hosts.is_online(launch.host_id)


@pytest.mark.parametrize("outcome", ["resumed", "failed", "running", "unknown"])
@pytest.mark.parametrize("cancelled", [0, 1], ids=["initiator-cancelled", "joiner-cancelled"])
@pytest.mark.usefixtures("resume_features")
async def test_shared_resume_survives_one_callers_cancellation_and_allows_later_wakes(
    db_uri: str, outcome: str, cancelled: int
) -> None:
    status = True if outcome == "running" else None if outcome == "unknown" else False
    hosts, provider, deployment, launch = await _launch(db_uri, running=status)
    provider.fail_on_resume = outcome == "failed"
    provider.status_gate = threading.Event()
    states = [ManagedLaunch(asyncio.Event()) for _ in range(3)]

    async def wake(state: ManagedLaunch) -> None:
        await resume_managed_host(
            launch.host_id,
            hosts,
            deployment,
            force=True,
            skip_if_running=True,
            launch_state=state,
        )

    tasks = [asyncio.create_task(wake(states[0]))]
    try:
        assert await asyncio.to_thread(provider.status_entered.wait, 10)
        tasks.extend(asyncio.create_task(wake(state)) for state in states[1:])
        await asyncio.sleep(0)
        tasks[cancelled].cancel()
        with pytest.raises(asyncio.CancelledError):
            await tasks[cancelled]
    finally:
        provider.status_gate.set()
        results = await asyncio.gather(*tasks, return_exceptions=True)

    survivors = [index for index in range(3) if index != cancelled]
    for index in survivors:
        if outcome == "failed":
            error = results[index]
            assert isinstance(error, HTTPException) and error.status_code == 502
            assert "simulated provider resume failure" in str(error.detail)
        else:
            assert results[index] is None
        assert states[index].left_running_host is (outcome in {"running", "unknown"})
    assert provider.start_count == (2 if outcome == "resumed" else 1)
    provider.running = False
    provider.fail_on_resume = False
    await wake(ManagedLaunch(asyncio.Event()))
    assert provider.start_count == (3 if outcome == "resumed" else 2)


@pytest.mark.usefixtures("resume_features")
async def test_status_failure_during_revalidation_preserves_the_host(db_uri: str) -> None:
    hosts, provider, deployment, launch = await _launch(db_uri, running=False)
    original = provider.host_starts[0].token
    provider.status_results = [False, RuntimeError("provider status unavailable")]
    _age_heartbeat(db_uri, launch.host_id)
    conversations = SqlAlchemyConversationStore(db_uri)
    conv = conversations.create_conversation(host_id=launch.host_id, workspace=launch.workspace)
    state = SimpleNamespace(
        host_store=hosts, sandbox_config=deployment, managed_launches=ManagedLaunchTracker()
    )

    await _maybe_wake_stale_resumable_managed_sandbox(
        session_id=conv.id, conv=conv, app_state=state, conversation_store=conversations
    )

    assert provider.start_count == 1
    assert hosts.resolve_launch_token(launch.host_id, original) is not None


@pytest.mark.parametrize("single_flight", [False, True], ids=["legacy", "coordinated"])
async def test_joining_an_automatic_resume_adds_no_sql(
    db_uri: str, single_flight: bool, resume_features: None, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Fresh session-scoped progress closures must still share a compatible resume."""
    if not single_flight:
        serve_feature_flags(lambda: FeatureFlags())
    hosts, provider, deployment, launch = await _launch(db_uri, running=False)
    # An older heartbeat than the first wake's, so the second wake can see the recovery.
    _age_heartbeat(db_uri, launch.host_id)
    lock = _QueuedWakeLock()
    monkeypatch.setitem(managed._resume_locks, launch.host_id, lock)
    conversations = SqlAlchemyConversationStore(db_uri)
    conv = conversations.create_conversation(host_id=launch.host_id, workspace=launch.workspace)

    def observer() -> SandboxStageObserver:
        def on_stage(stage: str, details: str | None = None) -> None:
            _publish_sandbox_status(conv.id, stage, details=details)

        return on_stage

    streams = [session_stream.subscribe(conv.id, ready_event={"type": "ready"}) for _ in range(2)]
    for stream in streams:
        assert await anext(stream) == {"type": "ready"}
    provider.resume_gate = threading.Event()
    first = asyncio.create_task(
        resume_managed_host(
            launch.host_id,
            hosts,
            deployment,
            session_id=conv.id,
            force=True,
            skip_if_running=True,
            on_stage=observer(),
        )
    )
    try:
        assert await asyncio.to_thread(provider.resume_entered.wait, 10)
        with recorded_statements(db_uri, own_work_only=True) as statements:
            second = asyncio.create_task(
                resume_managed_host(
                    launch.host_id,
                    hosts,
                    deployment,
                    session_id=conv.id,
                    force=True,
                    skip_if_running=True,
                    on_stage=observer(),
                )
            )
            if single_flight:
                await asyncio.sleep(0)
            else:
                await asyncio.wait_for(lock.queued.wait(), 5)
            provider.resume_gate.set()
            await second
    finally:
        provider.resume_gate.set()
        await first
        session_stream.close(conv.id)
        for stream in streams:
            event = await asyncio.wait_for(anext(stream), timeout=2)
            assert (event["type"], event["conversation_id"], event["stage"]) == (
                "session.sandbox_status",
                conv.id,
                "starting",
            )
            async for _ in stream:
                pass

    if single_flight:
        assert statements == []
    else:
        assert statements
        assert not any("preferences" in statement for statement in statements)
    # The second wake leaves the host the first one recovered.
    assert provider.start_count == 2


@pytest.mark.usefixtures("resume_features")
async def test_same_host_id_in_another_workspace_does_not_share_the_resume(db_uri: str) -> None:
    with workspace_scope(11):
        hosts, provider, deployment, launch = await _launch(db_uri, running=False, keyed=True)
        provider.status_gate = threading.Event()
        first = asyncio.create_task(
            resume_managed_host(
                launch.host_id, hosts, deployment, force=True, skip_if_running=True
            )
        )
    try:
        assert await asyncio.to_thread(provider.status_entered.wait, 10)
        with workspace_scope(22):
            other_hosts, other, other_config, other_launch = await _launch(
                db_uri, running=False, keyed=True
            )
            second = asyncio.create_task(
                resume_managed_host(
                    other_launch.host_id,
                    other_hosts,
                    other_config,
                    force=True,
                    skip_if_running=True,
                )
            )
            await asyncio.sleep(0)
            provider.status_gate.set()
            await second
            assert other.start_count == 2
    finally:
        provider.status_gate.set()
        await first
    with workspace_scope(11):
        assert provider.start_count == 2
        assert hosts.is_online(launch.host_id)


@pytest.mark.xfail(strict=True, reason="needs persisted host routing mode (schema PR)")
@pytest.mark.parametrize("keyed", [False, True], ids=["default-route", "host-route"])
@pytest.mark.usefixtures("resume_features")
async def test_wake_keeps_the_hosts_launch_route_despite_sibling_labels(
    db_uri: str, keyed: bool
) -> None:
    hosts, provider, deployment, launch = await _launch(db_uri, running=False, keyed=keyed)
    assert provider.keyed is keyed
    _age_heartbeat(db_uri, launch.host_id)
    conversations = SqlAlchemyConversationStore(db_uri)
    creator = conversations.create_conversation(
        agent_id=None,
        host_id=launch.host_id,
        workspace=launch.workspace,
        labels={REQUESTED_HOST_ID_LABEL_KEY: launch.host_id} if keyed else {},
    )
    sibling = conversations.create_conversation(
        agent_id=None,
        host_id=launch.host_id,
        workspace=launch.workspace,
        labels={} if keyed else {REQUESTED_HOST_ID_LABEL_KEY: launch.host_id},
    )
    state = SimpleNamespace(
        host_store=hosts, sandbox_config=deployment, managed_launches=ManagedLaunchTracker()
    )

    await _maybe_wake_stale_resumable_managed_sandbox(
        session_id=sibling.id, conv=sibling, app_state=state, conversation_store=conversations
    )

    assert len(provider.resumed) == 1
    assert provider.start_count == 2
    assert provider.keyed is keyed, "sibling labels changed the host's routing mode"
    creator_after = conversations.get_conversation(creator.id)
    assert creator_after is not None and creator_after.host_id == launch.host_id
