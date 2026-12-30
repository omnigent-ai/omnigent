"""Guard wake outcomes, host limits and held-turn retry gaps on real stores."""

from __future__ import annotations

import asyncio
import json
import threading
from collections import Counter
from collections.abc import AsyncIterator, Callable
from contextlib import asynccontextmanager
from dataclasses import dataclass, field, replace
from pathlib import Path
from types import SimpleNamespace
from typing import Any
from unittest.mock import patch
from uuid import uuid4

import httpx
import pytest
from fastapi import FastAPI
from sqlalchemy import event

from omnigent.db.db_models import workspace_scope
from omnigent.db.query_context import current_query_name
from omnigent.db.utils import get_or_create_engine
from omnigent.entities import Conversation
from omnigent.host.frames import (
    HostHelloFrame,
    HostLaunchRunnerFrame,
    HostRunnerStatusFrame,
    HostStopRunnerFrame,
    decode_host_frame,
)
from omnigent.mcp_selection import MCP_SELECTION_PREFIX
from omnigent.onboarding.sandboxes.base import SandboxGoneError
from omnigent.onboarding.sandboxes.profiles import ProviderSandboxProfile, SandboxProfileContext
from omnigent.runner.identity import token_bound_runner_id
from omnigent.runner.routing import RunnerRouter
from omnigent.runner.transports.ws_tunnel.frames import (
    HelloFrame,
    RequestFrame,
    ResponseBodyFrame,
    ResponseEndFrame,
    ResponseHeadFrame,
    decode_body,
    decode_frame,
)
from omnigent.runner.transports.ws_tunnel.registry import TunnelRegistry
from omnigent.runtime.agent_cache import AgentCache
from omnigent.server import session_wake
from omnigent.server.app import create_app
from omnigent.server.auth import RESERVED_USER_LOCAL
from omnigent.server.host_registry import (
    HostConnection,
    HostLaunchResult,
    HostRegistry,
    RunnerExitReports,
)
from omnigent.server.managed_hosts import (
    MANAGED_REPO_LABEL_KEY,
    REQUESTED_HOST_ID_LABEL_KEY,
    ManagedLaunchTracker,
    ManagedSandboxConfig,
    ManagedSandboxDeployment,
    deployment_with_sandbox_profile,
    launch_managed_host,
    new_move_claim,
)
from omnigent.server.routes._sessions.common import _session_sandbox_status_cache
from omnigent.server.routes._sessions.helpers import _launch_runner_on_host
from omnigent.server.routes._sessions.orchestration import (
    _run_managed_launch,
    ensure_runner_connected,
)
from omnigent.server.sandbox_profiles import SandboxProfileCatalog
from omnigent.server.startup_inputs import (
    ManagedStartupInputs,
    _wake_held_turn,
    deliver_turn_result,
)
from omnigent.stores.agent_store.sqlalchemy_store import SqlAlchemyAgentStore
from omnigent.stores.artifact_store.local import LocalArtifactStore
from omnigent.stores.conversation_store import ConversationNotFoundError
from omnigent.stores.conversation_store.sqlalchemy_store import SqlAlchemyConversationStore
from omnigent.stores.file_store.sqlalchemy_store import SqlAlchemyFileStore
from omnigent.stores.host_store import HostStore
from omnigent.stores.project_store.sqlalchemy_store import SqlAlchemyProjectStore
from tests._helpers.polling import poll_until_async
from tests._helpers.statements import recorded_statements
from tests.server.helpers import (
    FakeRunnerWebSocket,
    FakeSandboxLauncher,
    HostStartInvocation,
    build_agent_bundle,
    start_session_stream_collector,
)


@pytest.fixture
def sqlite_db_uri(tmp_path: Path) -> str:
    """Keep SQLite transaction barriers and exact statement budgets dialect-specific."""
    return f"sqlite:///{tmp_path / 'wake-sqlite.db'}"


class _WakeProvider(FakeSandboxLauncher):
    """Record external provider work, including status queries without side effects."""

    def __init__(self, **kwargs: Any) -> None:
        super().__init__(**kwargs)
        self.calls: Counter[str] = Counter()

    def is_running(self, sandbox_id: str) -> None:
        self.calls["status"] += 1

    def resume(self, sandbox_id: str) -> None:
        self.calls["resume"] += 1
        super().resume(sandbox_id)

    def start_host(self, *args: Any, **kwargs: Any) -> Any:
        self.calls["start_host"] += 1
        return super().start_host(*args, **kwargs)

    def run(self, *args: Any, **kwargs: Any) -> Any:
        self.calls["exec"] += 1
        return super().run(*args, **kwargs)

    def provision(self, *args: Any, **kwargs: Any) -> str:
        self.calls["provision"] += 1
        return super().provision(*args, **kwargs)

    def prepare(self) -> None:
        self.calls["prepare"] += 1
        super().prepare()


class _ProvisionBarrierProvider(_WakeProvider):
    """Hold allocation at the external boundary while another replica completes a move."""

    def __init__(self, **kwargs: Any) -> None:
        super().__init__(**kwargs)
        self.block_provision = False
        self.entered, self.release = threading.Event(), threading.Event()
        self.allocation_prefix = uuid4().hex
        self.allocations: list[str] = []

    def provision(self, name: str) -> str:
        if self.block_provision:
            self.entered.set()
            assert self.release.wait(15), "recreation allocation was not released"
        allocated = f"{self.allocation_prefix}-{super().provision(name)}"
        self.allocations.append(allocated)
        return allocated

    def resume(self, sandbox_id: str) -> None:
        raise SandboxGoneError("The previous sandbox no longer exists")


class _ProfiledProvisionBarrierProvider(_ProvisionBarrierProvider):
    """Keep profile selection at the provider boundary and catalog authorization real."""

    manages_profiles = True

    def list_profiles(self, context: SandboxProfileContext) -> list[ProviderSandboxProfile]:
        assert context.user_id == "owner@example.com"
        return [ProviderSandboxProfile(id="build", name="Build", revision="v1")]

    def select_profile(
        self, context: SandboxProfileContext, profile: ProviderSandboxProfile
    ) -> None:
        assert context.user_id == "owner@example.com"
        assert profile == self.list_profiles(context)[0]


@dataclass
class _HostPeer:
    """Answer the host protocol at the external process boundary."""

    connection: HostConnection
    tunnels: TunnelRegistry
    status: str | None = "dead"
    refused: bool = False
    launch_error: Exception | None = None
    started: list[str] = field(default_factory=list)
    status_entered: asyncio.Event = field(default_factory=asyncio.Event)
    status_release: asyncio.Event | None = None

    def connect_runner(self, runner_id: str) -> None:
        self.tunnels.register(
            runner_id,
            FakeRunnerWebSocket(),
            HelloFrame(
                runner_version="0.1.0-test",
                frame_protocol_version=1,
                harnesses=["claude-native"],
                envs=["os_sandbox"],
            ),
            owner=None,
        )

    async def serve(self) -> None:
        while (outbound := await self.connection.outbound_queue.get()) is not None:
            assert isinstance(outbound.data, str)
            frame = decode_host_frame(outbound.data)
            if isinstance(frame, HostRunnerStatusFrame):
                self.status_entered.set()
                if self.status_release is not None:
                    await self.status_release.wait()
                future = self.connection.pending_runner_status.get(frame.request_id)
                if future is not None and not future.done():
                    status = "alive" if frame.runner_id in self.started else self.status
                    future.set_result({"status": status})
            elif isinstance(frame, HostLaunchRunnerFrame):
                if self.launch_error is not None:
                    self.connection.pending_launches[frame.request_id].set_exception(
                        self.launch_error
                    )
                    continue
                if self.refused:
                    result: HostLaunchResult = {
                        "status": "failed",
                        "error_code": "harness_not_configured",
                        "error": "The requested harness is unavailable.",
                    }
                else:
                    runner_id = token_bound_runner_id(frame.binding_token)
                    self.started.append(runner_id)
                    self.connect_runner(runner_id)
                    result = {"status": "launched"}
                self.connection.pending_launches[frame.request_id].set_result(result)
            elif isinstance(frame, HostStopRunnerFrame):
                self.connection.pending_stops[frame.request_id].set_result({"status": "stopped"})
            else:
                raise AssertionError(f"Unexpected host frame: {type(frame).__name__}")


@dataclass
class _WakeEnv:
    store: SqlAlchemyConversationStore
    hosts: HostStore
    provider: _WakeProvider
    state: Any
    router: RunnerRouter
    conv: Conversation
    peers: list[_HostPeer]

    @property
    def peer(self) -> _HostPeer:
        return self.peers[-1]

    def stop_host(self) -> None:
        self.hosts.set_offline(self.host_id)
        self.state.host_registry.deregister(self.host_id)

    def disconnect_host_and_runner(self) -> None:
        runner_id = self.session().runner_id
        if runner_id is not None:
            self.state.tunnel_registry.deregister(runner_id, retire=False)
        self.stop_host()

    @property
    def host_id(self) -> str:
        assert self.conv.host_id is not None
        return self.conv.host_id

    def session(self) -> Conversation:
        current = self.store.get_conversation(self.conv.id)
        assert current is not None
        return current


@asynccontextmanager
async def wake_environment(
    db_uri: str,
    *,
    resumable: bool = True,
    provider_factory: Callable[..., _WakeProvider] = _WakeProvider,
    profiled: bool = False,
    agent_id: str | None = None,
    conversation_id: str | None = None,
    app: FastAPI | None = None,
    owner: str = "owner@example.com",
) -> AsyncIterator[_WakeEnv]:
    """Keep storage, routing and tunnel registries real; fake only the remote processes."""
    hosts, store = (
        (HostStore(db_uri), SqlAlchemyConversationStore(db_uri))
        if app is None
        else (app.state.host_store, app.state.session_inputs.conversations)
    )
    registry, tunnels = (
        (HostRegistry(), TunnelRegistry())
        if app is None
        else (app.state.host_registry, app.state.tunnel_registry)
    )
    peers: list[_HostPeer] = []
    serving: list[asyncio.Task[None]] = []
    loop = asyncio.get_running_loop()

    def attach(start: HostStartInvocation) -> None:
        connection = registry.register(
            start.host_id,
            FakeRunnerWebSocket(),
            HostHelloFrame(version="0.1.0", frame_protocol_version=1, name=start.host_name),
            owner=None,
        )
        peer = _HostPeer(connection, tunnels)
        peers.append(peer)
        serving.append(asyncio.create_task(peer.serve()))

    def register(start: HostStartInvocation) -> None:
        hosts.upsert_on_connect(start.host_id, start.host_name, owner, managed_token=start.token)
        loop.call_soon_threadsafe(attach, start)

    provider = provider_factory(can_resume=resumable, on_host_start=register)
    deployment = ManagedSandboxDeployment.single(
        ManagedSandboxConfig(
            server_url="https://server.example.com",
            launcher_factory=lambda: provider,
            token_ttl_s=3600,
            provider=provider.provider,
            manages_profiles=profiled,
        )
    )
    catalog = SandboxProfileCatalog(store, deployment, hosts) if profiled else None
    profile = catalog.resolve("build", user_id="owner@example.com") if catalog else None
    launch = await launch_managed_host(
        config=deployment_with_sandbox_profile(deployment, profile),
        owner=owner,
        host_store=hosts,
    )
    conv = store.create_conversation(
        host_id=launch.host_id,
        workspace=launch.workspace,
        harness_override="claude-native",
        agent_id=agent_id,
        conversation_id=conversation_id,
    )
    if catalog is not None and profile is not None:
        catalog.bind_session(conv.id, profile)
    router = (
        RunnerRouter(
            registry=tunnels, conversation_store=store, host_registry=registry, host_store=hosts
        )
        if app is None
        else app.state.runner_router
    )
    state = SimpleNamespace(
        host_store=hosts,
        host_registry=registry,
        tunnel_registry=tunnels,
        runner_router=router,
        sandbox_config=deployment,
        managed_launches=ManagedLaunchTracker(clock=session_wake.wake_clock),
        runner_exit_reports=RunnerExitReports(),
    )
    if app is not None:
        app.state.sandbox_config = deployment
        app.state.managed_launches = state.managed_launches
        state = app.state
    if catalog is not None:
        state.sandbox_profiles = catalog
    try:
        await asyncio.sleep(0)
        yield _WakeEnv(store, hosts, provider, state, router, conv, peers)
    finally:
        task = session_wake.wake_starts.get(conv.id)
        if task is not None:
            task.cancel()
            await asyncio.gather(task, return_exceptions=True)
        session_wake.wake_starts.pop(conv.id, None)
        session_wake.wake_start_failures.pop(conv.id, None)
        session_wake._held_turn_wake_started_at.pop(conv.id, None)
        for task in serving:
            task.cancel()
        await asyncio.gather(*serving, return_exceptions=True)
        await router.aclose()


async def _start(env: _WakeEnv, api: str, **options: Any) -> str:
    if api == "held":
        inputs = ManagedStartupInputs(env.store, env.state.host_registry)
        try:
            _wake_held_turn(SimpleNamespace(state=env.state), inputs, env.conv)
            task = session_wake.wake_starts.get(env.conv.id)
            return "blocked" if task is None else await asyncio.wait_for(task, 10)
        finally:
            await inputs.shutdown()
    if api == "background":
        returned = session_wake.start_session_wake(
            env.conv,
            env.state,
            env.store,
            env.router,
            failure_message="Could not wake session %s",
            **options,
        )
        assert returned is not None
        return await asyncio.wait_for(returned, 10)
    outcomes: list[str] = []
    await ensure_runner_connected(
        session_id=env.conv.id,
        conv=env.conv,
        app_state=env.state,
        conversation_store=env.store,
        runner_router=env.router,
        on_outcome=outcomes.append,
        **options,
    )
    assert len(outcomes) == 1
    return outcomes[0]


@pytest.mark.parametrize("api", ["direct", "background"])
@pytest.mark.parametrize("runner_only", [False, True], ids=["default", "runner-only"])
async def test_stopped_host_wakes_only_when_host_recovery_is_allowed(
    db_uri: str, api: str, runner_only: bool
) -> None:
    """Runner-only recovery must leave stopped compute and its credential untouched."""
    async with wake_environment(db_uri) as env:
        env.stop_host()
        original = env.provider.host_starts[0].token
        options = {"runner_only": True} if runner_only else {}
        outcome = await _start(env, api, **options)
        assert outcome == ("host_not_ready" if runner_only else "launched")
        assert len(env.provider.resumed) == (0 if runner_only else 1)
        assert len(env.provider.host_starts) == (1 if runner_only else 2)
        assert (env.hosts.resolve_launch_token(env.host_id, original) is not None) is runner_only
        current = env.session()
        assert bool(current.runner_id) is not runner_only


@pytest.mark.parametrize(
    ("api", "runner_connected"),
    [("direct", True), ("background", False)],
    ids=["connected-direct", "asleep-background"],
)
async def test_expected_host_rejects_a_stale_callers_binding(
    db_uri: str, api: str, runner_connected: bool
) -> None:
    """A wake authorized for one host cannot follow a session rebound to another."""
    async with wake_environment(db_uri) as env:
        if runner_connected:
            env.store.set_runner_id(env.conv.id, "existing-runner")
            env.peer.connect_runner("existing-runner")
            env.conv = env.session()
        env.store.set_host_id(env.conv.id, "b" * 32, workspace="/other")
        assert await _start(env, api, expected_host_id=env.conv.host_id) == "host_changed"
        current = env.session()
        assert (current.host_id, current.runner_id) == (
            "b" * 32,
            "existing-runner" if runner_connected else None,
        )
        assert env.provider.resumed == []
        assert env.peer.started == []


@pytest.mark.parametrize("api", ["direct", "background"])
async def test_runner_only_rejects_a_host_with_a_lingering_runner_registration(
    db_uri: str, api: str
) -> None:
    """A lingering runner tunnel must not bypass the required host readiness check."""
    async with wake_environment(db_uri) as env:
        env.store.set_runner_id(env.conv.id, "existing-runner")
        env.peer.connect_runner("existing-runner")
        env.conv = env.session()
        env.stop_host()
        assert await _start(env, api, runner_only=True) == "host_not_ready"
        assert env.session().runner_id == "existing-runner"
        assert env.peer.started == []
        assert env.provider.resumed == []


@pytest.mark.parametrize("api", ["direct", "background"])
@pytest.mark.parametrize("runner_only", [False, True], ids=["host-checked", "runner-only"])
async def test_runner_only_launches_on_the_expected_live_host(
    sqlite_db_uri: str, api: str, runner_only: bool
) -> None:
    """The restricted path must still bind a reachable runner on the checked host."""
    async with wake_environment(sqlite_db_uri) as env:
        with recorded_statements(sqlite_db_uri, own_work_only=True) as statements:
            outcome = await _start(
                env, api, runner_only=runner_only, expected_host_id=env.conv.host_id
            )
        assert outcome == "launched"
        assert len(statements) == (29 if runner_only else 32)
        current = env.session()
        assert env.peer.started == [current.runner_id]
        assert current.host_id == env.conv.host_id
        assert env.provider.resumed == []
        assert len(env.provider.host_starts) == 1


async def test_background_wake_reports_deferral_without_replacing_a_runner(db_uri: str) -> None:
    """An unconnected process without a definitive dead status must not be replaced."""
    async with wake_environment(db_uri) as env:
        env.store.set_runner_id(env.conv.id, "existing-runner")
        for status in ("alive", "sign_in_pending", None):
            env.peer.status = status
            assert await _start(env, "background") == "deferred"
            assert env.session().runner_id == "existing-runner"
            assert env.peer.started == []
            assert session_wake.wake_start_failures.get(env.conv.id) is None


async def test_background_wake_reports_a_failed_resume(db_uri: str) -> None:
    """A provider resume failure must reach the task's result and retain retry backoff."""
    async with wake_environment(db_uri) as env:
        env.stop_host()
        env.provider.fail_on_resume = True
        assert await _start(env, "background") == "failed"
        assert env.session().runner_id is None
        assert len(env.provider.host_starts) == 1
        assert session_wake.wake_start_failures.get(env.conv.id) is not None


class _HeldResumeProvider(_WakeProvider):
    """Hold the provider's resume until the test releases it, as a slow resume would."""

    def __init__(self, **kwargs: Any) -> None:
        super().__init__(**kwargs)
        self.resume_entered, self.resume_gate = threading.Event(), threading.Event()

    def resume(self, sandbox_id: str) -> None:
        self.resume_entered.set()
        assert self.resume_gate.wait(10), "the resume was not released"
        super().resume(sandbox_id)


@pytest.mark.parametrize("resume_fails", [False, True], ids=["resumes", "fails"])
async def test_a_resume_slower_than_the_wait_is_not_a_failed_wake(
    db_uri: str, monkeypatch: pytest.MonkeyPatch, resume_fails: bool
) -> None:
    """The launch outlives the wait, so only how it ends counts against the session."""
    from omnigent.server import managed_hosts

    monkeypatch.setattr(managed_hosts, "MANAGED_LAUNCH_RENDEZVOUS_TIMEOUT_S", 0.2)
    async with wake_environment(db_uri, provider_factory=_HeldResumeProvider) as env:
        provider = env.provider
        assert isinstance(provider, _HeldResumeProvider)
        provider.fail_on_resume = resume_fails
        env.stop_host()
        try:
            assert await _start(env, "background") == "deferred"
            assert provider.resume_entered.is_set()
            assert session_wake.wake_start_failures.get(env.conv.id) is None
            launch = env.state.managed_launches.get(env.conv.id)
            assert launch is not None and not launch.settled.is_set()
        finally:
            provider.resume_gate.set()
        await asyncio.wait_for(launch.settled.wait(), 10)

        if resume_fails:
            # The launch's own failure backs the session off.
            assert launch.error is not None
            assert await _start(env, "background") == "failed"
            assert provider.calls["resume"] == 1
            assert session_wake.wake_start_failures[env.conv.id][0] == 1
        else:
            assert launch.error is None
            assert env.session().runner_id is not None
            assert env.state.managed_launches.unattended_backoff(env.conv.id) is None


async def test_binding_is_checked_again_after_a_runner_status_round_trip(
    db_uri: str,
) -> None:
    """A host change while liveness is in flight must not rotate the runner binding."""
    async with wake_environment(db_uri) as env:
        env.store.set_runner_id(env.conv.id, "old-runner")
        env.conv = env.session()
        env.peer.status_release = asyncio.Event()
        task = asyncio.create_task(_start(env, "direct", expected_host_id=env.conv.host_id))
        try:
            await asyncio.wait_for(env.peer.status_entered.wait(), 5)
            env.store.set_host_id(env.conv.id, "b" * 32, workspace="/other")
            env.peer.status_release.set()
            assert await task == "host_changed"
        finally:
            env.peer.status_release.set()
            task.cancel()
            await asyncio.gather(task, return_exceptions=True)
        current = env.session()
        assert (current.host_id, current.runner_id) == ("b" * 32, "old-runner")
        assert env.peer.started == []


@pytest.mark.parametrize("api", ["direct", "background"])
async def test_runner_only_resolves_a_session_without_a_host(db_uri: str, api: str) -> None:
    """A reachable independent runner remains usable without admitting a host launch."""
    async with wake_environment(db_uri) as env:
        if api == "background":
            env.store.set_runner_id(env.conv.id, "existing-runner")
            env.peer.connect_runner("existing-runner")
            env.peer.status = "dead"
            assert await _start(env, "background") == "already_running"
            assert env.peer.started == []
        env.store.clear_host_binding(env.conv.id)
        env.store.set_runner_id(env.conv.id, "independent-runner")
        env.conv = env.session()
        for connected in (False, True):
            if connected:
                env.peer.connect_runner("independent-runner")
            expected = "already_running" if connected else "host_not_ready"
            if api == "direct":
                outcomes: list[str] = []
                client, current = await ensure_runner_connected(
                    session_id=env.conv.id,
                    conv=env.conv,
                    app_state=env.state,
                    conversation_store=env.store,
                    runner_router=env.router,
                    runner_only=True,
                    on_outcome=outcomes.append,
                )
                assert outcomes == [expected]
                assert (client is not None) is connected
                assert current.host_id is None
            else:
                assert await _start(env, api, runner_only=True) == expected
            current = env.session()
            assert (current.host_id, current.runner_id) == (None, "independent-runner")
            assert env.peer.started == []
            assert env.provider.resumed == []
            assert len(env.provider.host_starts) == 1


@pytest.mark.parametrize(
    ("changed", "recreate"), [("runner", False), ("host", False), ("runner", True)]
)
async def test_same_host_binding_race_reports_runner_change_with_backoff(
    sqlite_db_uri: str, changed: str, recreate: bool
) -> None:
    """Atomic admission must preserve a winner's runner or host binding and its outcome."""
    async with wake_environment(sqlite_db_uri, resumable=not recreate) as env:
        if recreate:
            env.stop_host()
        entered, release = threading.Event(), threading.Event()
        engine = get_or_create_engine(sqlite_db_uri)

        def pause_binding_write(_conn: Any, _cursor: Any, statement: str, *_args: Any) -> None:
            if (
                statement == "BEGIN IMMEDIATE"
                and current_query_name() == "omnigent.conversation_store.replace_runner_id"
            ):
                entered.set()
                assert release.wait(10), "binding writer was not released"

        event.listen(engine, "before_cursor_execute", pause_binding_write)
        began = session_wake.wake_clock()
        task = session_wake.start_session_wake(
            env.conv,
            env.state,
            env.store,
            env.router,
            expected_host_id=env.host_id,
            failure_message="Could not wake session %s",
        )
        assert task is not None
        try:
            assert await asyncio.to_thread(entered.wait, 5)
            if changed == "runner":
                assert await asyncio.to_thread(
                    env.store.set_runner_id, env.conv.id, "winner-runner"
                )
                if recreate:
                    env.peer.connect_runner("winner-runner")
            else:
                await asyncio.to_thread(
                    env.store.set_host_id, env.conv.id, "b" * 32, workspace="/other"
                )
            release.set()
            assert await asyncio.wait_for(task, 10) == (
                "runner_changed" if changed == "runner" else "host_changed"
            )
        finally:
            release.set()
            await asyncio.gather(task, return_exceptions=True)
            event.remove(engine, "before_cursor_execute", pause_binding_write)
        current = env.session()
        assert (current.host_id, current.runner_id) == (
            (env.host_id, "winner-runner") if changed == "runner" else ("b" * 32, None)
        )
        assert env.peer.started == []
        assert env.provider.resumed == []
        failed = session_wake.wake_start_failures.get(env.conv.id)
        if changed == "runner":
            assert failed is not None
            assert failed[0] == 1 and failed[1] > began
        else:
            assert failed is None


async def test_pinned_refresh_bounds_labels_and_preserves_caller_guidance(
    sqlite_db_uri: str,
) -> None:
    """Refreshing a host pin must bound stored labels without losing the caller's overlay."""

    class UntraversableLabels(dict[str, str]):
        def __iter__(self):
            raise AssertionError("caller labels must not be traversed")

        def items(self):
            raise AssertionError("caller labels must not be traversed")

        def keys(self):
            raise AssertionError("caller labels must not be copied")

        def copy(self):
            raise AssertionError("caller labels must not be copied")

    async with wake_environment(sqlite_db_uri) as env:
        env.store.set_runner_id(env.conv.id, "existing-runner")
        env.peer.connect_runner("existing-runner")
        stored = {
            REQUESTED_HOST_ID_LABEL_KEY: env.host_id,
            MANAGED_REPO_LABEL_KEY: "https://git.example.com/team/current",
            **{f"example.unrelated.{index}": "stored" for index in range(128)},
        }
        env.store.set_labels(env.conv.id, stored)
        overlay = {MCP_SELECTION_PREFIX + "example": "1", "example.caller": "keep"}
        caller = replace(
            env.session(),
            labels=UntraversableLabels(
                {**overlay, MANAGED_REPO_LABEL_KEY: "stale", MANAGED_REPO_LABEL_KEY + ".1": "gone"}
            ),
        )
        with recorded_statements(sqlite_db_uri, own_work_only=True) as statements:
            client, current = await ensure_runner_connected(
                session_id=caller.id,
                conv=caller,
                app_state=env.state,
                conversation_store=env.store,
                runner_router=env.router,
                expected_host_id=env.host_id,
            )
        label_reads = [sql for sql in statements if "FROM conversation_labels" in sql]
        assert label_reads and all(" IN (" in sql for sql in label_reads)
        assert client is not None
        assert current.labels is caller.labels
        assert current.labels == {
            **overlay,
            REQUESTED_HOST_ID_LABEL_KEY: env.host_id,
            MANAGED_REPO_LABEL_KEY: stored[MANAGED_REPO_LABEL_KEY],
        }
        assert env.peer.started == []
        assert env.provider.resumed == []


@pytest.mark.parametrize(
    ("api", "boundary"),
    [
        (api, boundary)
        for api in ("direct", "background")
        for boundary in ("launch-lock", "atomic-write", "after-conflict")
    ]
    + [("unpinned", boundary) for boundary in ("launch-lock", "atomic-write")],
)
async def test_deletion_during_runner_admission_preserves_pinned_outcomes(
    sqlite_db_uri: str, api: str, boundary: str
) -> None:
    """Deletion at either admission read or after conflict must refuse a pin without backoff."""
    async with wake_environment(sqlite_db_uri) as env:
        entered, release = threading.Event(), threading.Event()
        reread_entered, reread_release = threading.Event(), threading.Event()
        engine = get_or_create_engine(sqlite_db_uri)
        paused: list[tuple[str, int]] = []
        reads = 0
        lock_read = 1 if api == "unpinned" else 2

        def pause_admission(_conn: Any, _cursor: Any, statement: str, *_args: Any) -> None:
            nonlocal reads
            query = current_query_name()
            if (
                statement.startswith("SELECT")
                and query == "omnigent.conversation_store.select_conversation_by_id"
            ):
                reads += 1
                if boundary == "launch-lock" and reads == lock_read:
                    paused.append(("launch-lock", reads))
                    entered.set()
                    assert release.wait(10), "launch reader was not released"
                elif boundary == "after-conflict" and reads == lock_read + 1:
                    paused.append(("after-conflict", reads))
                    reread_entered.set()
                    assert reread_release.wait(10), "conflict reader was not released"
            if (
                boundary != "launch-lock"
                and statement == "BEGIN IMMEDIATE"
                and query == "omnigent.conversation_store.replace_runner_id"
            ):
                paused.append(("atomic-write", reads))
                entered.set()
                assert release.wait(10), "binding writer was not released"

        event.listen(engine, "before_cursor_execute", pause_admission)
        task: asyncio.Task[Any] = asyncio.create_task(
            _launch_runner_on_host(
                env.conv, env.store, env.state.host_registry, env.peer.connection
            )
            if api == "unpinned"
            else _start(env, api, expected_host_id=env.host_id)
        )
        try:
            assert await asyncio.to_thread(entered.wait, 5)
            if boundary == "after-conflict":
                assert env.store.set_runner_id(env.conv.id, "winner-runner")
                release.set()
                assert await asyncio.to_thread(reread_entered.wait, 5)
            assert paused == (
                [("atomic-write", lock_read), ("after-conflict", lock_read + 1)]
                if boundary == "after-conflict"
                else [(boundary, lock_read)]
            )
            assert await env.store.delete_conversation(env.conv.id)
            release.set()
            reread_release.set()
            if api == "unpinned" and boundary == "atomic-write":
                with pytest.raises(ConversationNotFoundError):
                    await asyncio.wait_for(task, 10)
            else:
                result = await asyncio.wait_for(task, 10)
                if api == "unpinned":
                    assert result.error_code == "session_not_found"
                else:
                    assert result == "host_changed"
        finally:
            release.set()
            reread_release.set()
            task.cancel()
            await asyncio.gather(task, return_exceptions=True)
            event.remove(engine, "before_cursor_execute", pause_admission)
        assert env.store.get_conversation(env.conv.id) is None
        assert env.peer.started == []
        assert env.provider.resumed == []
        assert len(env.provider.host_starts) == 1
        if api == "background":
            assert session_wake.wake_start_failures.get(env.conv.id) is None


@pytest.mark.parametrize("status", ["dead", "alive"])
async def test_host_move_during_status_query_leaves_previous_host_untouched(
    db_uri: str, status: str
) -> None:
    """A binding read before a status RPC must not authorize recovery on the previous host."""
    async with wake_environment(db_uri) as env:
        env.store.set_runner_id(env.conv.id, "old-runner")
        env.conv = env.session()
        original = env.provider.host_starts[0].token
        peer = env.peer
        peer.status = status
        peer.status_release = asyncio.Event()
        task = asyncio.create_task(_start(env, "background", expected_host_id=env.host_id))
        try:
            await asyncio.wait_for(peer.status_entered.wait(), 5)
            env.store.set_host_id(env.conv.id, "b" * 32, workspace="/other")
            env.hosts.set_offline(env.host_id)
            peer.status_release.set()
            assert await asyncio.wait_for(task, 10) == "host_changed"
        finally:
            peer.status_release.set()
            task.cancel()
            await asyncio.gather(task, return_exceptions=True)
        assert env.provider.resumed == []
        assert len(env.provider.host_starts) == 1
        assert len(env.provider.provisioned_names) == 1
        assert env.provider.terminated == []
        assert all(not host.started for host in env.peers)
        assert env.hosts.resolve_launch_token(env.host_id, original) is not None
        current = env.session()
        assert (current.host_id, current.runner_id) == ("b" * 32, "old-runner")


@pytest.mark.parametrize(
    ("blocked_read", "resumable"),
    [(1, True), (2, True), (2, False)],
    ids=["stale-wake", "delegated-resume", "fallback-relaunch"],
)
async def test_host_move_during_recovery_read_leaves_previous_host_untouched(
    db_uri: str, blocked_read: int, resumable: bool
) -> None:
    """Host recovery must reject a binding that moves after ensure's initial check."""
    async with wake_environment(db_uri, resumable=resumable) as env:
        env.stop_host()
        original = env.provider.host_starts[0].token
        entered, release = threading.Event(), threading.Event()
        engine = get_or_create_engine(db_uri)
        reads = 0

        def pause_host_read(_conn: Any, _cursor: Any, statement: str, *_args: Any) -> None:
            nonlocal reads
            if (
                statement.startswith("SELECT")
                and current_query_name() == "omnigent.host_store.select_host_by_id"
            ):
                reads += 1
                if reads == blocked_read:
                    entered.set()
                    assert release.wait(10), "host reader was not released"

        event.listen(engine, "before_cursor_execute", pause_host_read)
        task = asyncio.create_task(_start(env, "background", expected_host_id=env.host_id))
        try:
            assert await asyncio.to_thread(entered.wait, 5)
            env.store.set_host_id(env.conv.id, "b" * 32, workspace="/other")
            release.set()
            assert await asyncio.wait_for(task, 10) == "host_changed"
        finally:
            release.set()
            task.cancel()
            await asyncio.gather(task, return_exceptions=True)
            event.remove(engine, "before_cursor_execute", pause_host_read)
        assert env.provider.resumed == []
        assert len(env.provider.host_starts) == 1
        assert len(env.provider.provisioned_names) == 1
        assert env.provider.terminated == []
        assert all(not host.started for host in env.peers)
        assert env.hosts.resolve_launch_token(env.host_id, original) is not None
        current = env.session()
        assert (current.host_id, current.runner_id) == ("b" * 32, None)
        assert session_wake.wake_start_failures.get(env.conv.id) is None


@pytest.mark.parametrize("mutation", ["move-claim", "starting-runner", "delete"])
async def test_pinned_resume_refusal_preserves_the_winning_binding_without_failure(
    sqlite_db_uri: str, tmp_path: Path, mutation: str, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A move after resume must settle without waiting or publishing failure on the old host."""
    monkeypatch.setattr(
        "omnigent.server.routes.sessions._HOST_RELAUNCH_RUNNER_CONNECT_TIMEOUT_S", 0.05
    )
    async with wake_environment(sqlite_db_uri) as env:
        env.stop_host()
        engine = get_or_create_engine(sqlite_db_uri)
        entered, release = threading.Event(), threading.Event()
        resumed_reads = 0

        def pause_launch_read(_conn: Any, _cursor: Any, statement: str, *_args: Any) -> None:
            nonlocal resumed_reads
            if (
                env.provider.resumed
                and statement.startswith("SELECT")
                and current_query_name() == "omnigent.conversation_store.select_conversation_by_id"
            ):
                resumed_reads += 1
                # The wake refreshes once after resume, then launch admission reads under its lock.
                if resumed_reads == 2:
                    entered.set()
                    assert release.wait(10), "launch admission was not released"

        async def wake() -> str:
            with recorded_statements(
                sqlite_db_uri,
                own_work_only=True,
                path=tmp_path / f"wake-refusal-{mutation}.jsonl",
            ):
                return await _start(env, "background", expected_host_id=env.host_id)

        collector = await start_session_stream_collector(env.conv.id)
        event.listen(engine, "before_cursor_execute", pause_launch_read)
        task = asyncio.create_task(wake())
        try:
            assert await asyncio.to_thread(entered.wait, 5)
            assert resumed_reads == 2 and len(env.provider.resumed) == 1
            assert len(env.peers) == 2
            if mutation == "delete":
                assert await env.store.delete_conversation(env.conv.id)
                winner = None
            else:
                env.store.set_host_id(env.conv.id, "b" * 32, workspace="/other")
                env.store.set_runner_id(
                    env.conv.id, new_move_claim() if mutation == "move-claim" else "new-runner"
                )
                winner = env.session()
            release.set()
            outcome = await asyncio.wait_for(task, 5)
            stages = []
            while not stages or stages[-1] not in {"failed", "ready"}:
                published = await collector.next_event()
                if published["type"] == "session.sandbox_status":
                    stages.append(published["stage"])
            assert outcome == "host_changed"
            assert env.store.get_conversation(env.conv.id) == winner
            assert session_wake.wake_start_failures.get(env.conv.id) is None
            assert "failed" not in stages and stages[-1] == "ready"
            assert _session_sandbox_status_cache.get(env.conv.id) is None
            assert all(not peer.started for peer in env.peers)
        finally:
            release.set()
            await asyncio.gather(task, return_exceptions=True)
            event.remove(engine, "before_cursor_execute", pause_launch_read)
            await collector.stop()
            _session_sandbox_status_cache.pop(env.conv.id, None)


@pytest.mark.parametrize(
    ("boundary", "mutation"),
    [
        (boundary, mutation)
        for boundary in ("post-binding-read", "atomic-write")
        for mutation in ("delete", "move", "shared-move")
    ]
    + [("atomic-write", mutation) for mutation in ("runner-conflict", "unpinned-runner-conflict")],
)
async def test_pinned_recreation_refusal_after_binding_preserves_the_winner(
    sqlite_db_uri: str,
    tmp_path: Path,
    boundary: str,
    mutation: str,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A refused recreation must retain the winner and release only unused compute."""
    monkeypatch.setattr(
        "omnigent.server.routes.sessions._HOST_RELAUNCH_RUNNER_CONNECT_TIMEOUT_S", 0.05
    )
    # Keep timestamp-only writes stable when comparing refusal SQL across revisions.
    monkeypatch.setattr("time.time", lambda: 1_800_000_000.0)
    async with wake_environment(
        sqlite_db_uri, resumable=False, provider_factory=_ProvisionBarrierProvider
    ) as env:
        env.stop_host()
        provider = env.provider
        assert isinstance(provider, _ProvisionBarrierProvider)
        engine = get_or_create_engine(sqlite_db_uri)
        entered, release = threading.Event(), threading.Event()
        deleted, release_delete = threading.Event(), threading.Event()

        def pause_admission(_conn: Any, _cursor: Any, statement: str, *_args: Any) -> None:
            query = current_query_name()
            if (
                statement == "BEGIN IMMEDIATE"
                and query == "omnigent.conversation_store.delete_conversation_metadata"
            ):
                # The session is already unreachable; let launch rollback precede metadata cleanup.
                deleted.set()
                assert release_delete.wait(10), "deletion cleanup was not released"
                return
            launch = env.state.managed_launches.get(env.conv.id)
            if entered.is_set() or launch is None or not launch.bound.is_set():
                return
            if (
                boundary == "post-binding-read"
                and statement.startswith("SELECT")
                and query == "omnigent.conversation_store.select_conversation_by_id"
            ) or (
                boundary == "atomic-write"
                and statement == "BEGIN IMMEDIATE"
                and query == "omnigent.conversation_store.replace_runner_id"
            ):
                entered.set()
                assert release.wait(10), "post-binding launch admission was not released"

        async def wake() -> str:
            with recorded_statements(
                sqlite_db_uri,
                own_work_only=True,
                path=tmp_path / f"recreation-refusal-{mutation}-{boundary}.jsonl",
            ):
                outcome = await _start(
                    env,
                    "background",
                    **(
                        {}
                        if mutation == "unpinned-runner-conflict"
                        else {"expected_host_id": env.host_id}
                    ),
                )
                # Drain the paused SQL callback before the recorder removes its listener.
                release_delete.set()
                if deletion is not None:
                    assert await asyncio.wait_for(deletion, 5)
                return outcome

        collector = await start_session_stream_collector(env.conv.id)
        event.listen(engine, "before_cursor_execute", pause_admission)
        task = asyncio.create_task(wake())
        deletion: asyncio.Task[bool] | None = None
        sibling = None
        try:
            assert await asyncio.to_thread(entered.wait, 5)
            assert env.session().host_id == env.host_id
            assert len(provider.allocations) == len(provider.host_starts) == 2
            recreated = provider.allocations[-1]
            host = env.hosts.get_host(env.host_id)
            assert host is not None and host.sandbox_id == recreated
            terminations_before = len(provider.terminated)
            assert provider.terminated.count(recreated) == 0
            if mutation == "delete":
                deletion = asyncio.create_task(env.store.delete_conversation(env.conv.id))
                assert await asyncio.to_thread(deleted.wait, 5)
                winner = None
                assert env.store.get_conversation(env.conv.id) is None
            else:
                if mutation in {"shared-move", "runner-conflict", "unpinned-runner-conflict"}:
                    sibling = env.store.create_conversation(
                        host_id=env.host_id, workspace=env.conv.workspace
                    )
                if mutation in {"move", "shared-move"}:
                    env.store.set_host_id(env.conv.id, "b" * 32, workspace="/other")
                assert env.store.set_runner_id(env.conv.id, "winner-runner")
                if mutation in {"runner-conflict", "unpinned-runner-conflict"}:
                    env.peer.connect_runner("winner-runner")
                winner = env.session()
            release.set()
            outcome = await asyncio.wait_for(task, 5)
            stages = []
            while not stages or stages[-1] not in {"failed", "ready"}:
                published = await collector.next_event()
                if published["type"] == "session.sandbox_status":
                    stages.append(published["stage"])
            assert outcome == (
                "runner_changed"
                if mutation == "runner-conflict"
                else "launched"
                if mutation == "unpinned-runner-conflict"
                else "host_changed"
            )
            failed = session_wake.wake_start_failures.get(env.conv.id)
            if mutation == "runner-conflict":
                assert failed is not None and failed[0] == 1
                assert failed[1] > session_wake.wake_clock()
            else:
                assert failed is None
            assert "failed" not in stages and stages[-1] == "ready"
            assert _session_sandbox_status_cache.get(env.conv.id) is None
            assert env.store.get_conversation(env.conv.id) == winner
            assert all(not peer.started for peer in env.peers)
            assert provider.terminated.count(recreated) == (0 if sibling is not None else 1)
            assert provider.terminated[terminations_before:] == (
                [] if sibling is not None else [recreated]
            )
            assert len(provider.allocations) == len(provider.host_starts) == 2
            assert provider.resumed == []
            current_host = env.hosts.get_host(env.host_id)
            if sibling is not None:
                assert current_host is not None and current_host.sandbox_id == recreated
                assert env.store.get_conversation(sibling.id) == sibling
            else:
                assert current_host is None
            if deletion is not None:
                assert deletion.done() and deletion.result()
        finally:
            release.set()
            release_delete.set()
            await asyncio.gather(task, return_exceptions=True)
            if deletion is not None:
                await asyncio.gather(deletion, return_exceptions=True)
            event.remove(engine, "before_cursor_execute", pause_admission)
            await collector.stop()
            _session_sandbox_status_cache.pop(env.conv.id, None)


@pytest.mark.parametrize(
    ("resumable", "cleanup"),
    [(True, "unfile"), (False, "archive"), (False, "archive-unfile")],
    ids=["resume-gone-unfile", "relaunch-archive", "relaunch-archive-unfile"],
)
async def test_recreation_binds_no_runner_to_a_session_cleanup_unfiled(
    sqlite_db_uri: str, resumable: bool, cleanup: str
) -> None:
    """A sandbox recreation binds only under the read its wake or relaunch started from."""
    from omnigent.factory.runtime import FactoryRuntime
    from omnigent.factory.share_provider import SqlProjectShareProvider
    from omnigent.server.project_session_cleanup import runner_binding_project
    from omnigent.stores.project_store.sqlalchemy_store import SqlAlchemyProjectStore

    async with wake_environment(
        sqlite_db_uri, resumable=resumable, provider_factory=_ProvisionBarrierProvider
    ) as env:
        env.stop_host()
        provider = env.provider
        assert isinstance(provider, _ProvisionBarrierProvider)
        projects = SqlAlchemyProjectStore(sqlite_db_uri)
        factory = FactoryRuntime(
            sqlite_db_uri,
            enabled_for=lambda _owner: True,
            may_be_enabled=lambda: True,
            access_provider=SqlProjectShareProvider(sqlite_db_uri),
            conversation_store=env.store,
            project_store=projects,
        )
        project_id = uuid4().hex
        projects.create(project_id, "Board", None)
        factory.settings.update(project_id, actor_user_id=None, changes={"enabled": True})
        # Wired as the app wires it.
        env.store.runner_binding_project = lambda member, read_project: runner_binding_project(
            factory, member, refuse_missing=True, read_project=read_project
        )
        env.state.factory = factory
        assert env.store.set_conversation_project(env.conv.id, project_id)
        env.conv = env.session()
        provider.block_provision = True
        task = asyncio.create_task(_start(env, "background"))
        try:
            # The sandbox is gone; cleanup fences the session while its recreation provisions.
            assert await asyncio.to_thread(provider.entered.wait, 5)
            if cleanup.startswith("archive"):
                assert env.store.archive_conversation_if_project(
                    env.conv.id, expected_project_id=project_id
                )
            if cleanup.endswith("unfile"):
                assert env.store.set_conversation_project(env.conv.id, None)
            provider.release.set()
            await asyncio.wait_for(task, 10)
        finally:
            provider.release.set()
            await asyncio.gather(task, return_exceptions=True)
            factory.close()
        assert len(provider.allocations) == 2
        assert env.session().runner_id is None
        assert all(not peer.started for peer in env.peers)


@pytest.mark.parametrize(
    "entry", ["compact", "message", "create", "bundle", "fork", "move", "create-gate-off"]
)
async def test_a_cleanup_archive_while_a_sandbox_provisions_binds_no_runner(
    db_uri: str, tmp_path: Path, runtime_init: None, monkeypatch: pytest.MonkeyPatch, entry: str
) -> None:
    """A relaunch after a wake, and a managed create, bind under the read they began with."""
    from omnigent.server.feature_flags import Feature, FeatureFlags
    from omnigent.server.routes import sessions as sessions_routes

    gate_off = entry.endswith("-gate-off")
    entry = entry.removesuffix("-gate-off")
    launches: list[dict[str, Any]] = []
    launch_runner = sessions_routes._launch_runner_on_host

    async def record_launch(*args: Any, **kwargs: Any) -> Any:
        launches.append(kwargs)
        return await launch_runner(*args, **kwargs)

    monkeypatch.setattr(sessions_routes, "_launch_runner_on_host", record_launch)
    for timeout in ("_HOST_RELAUNCH_RUNNER_CONNECT_TIMEOUT_S", "_HOST_RECONNECT_GRACE_S"):
        monkeypatch.setattr(f"omnigent.server.routes.sessions.{timeout}", 0.05)
    artifacts = LocalArtifactStore(str(tmp_path / "artifacts"))
    artifacts.put("test/bundle", build_agent_bundle("wake-test"))
    agents = SqlAlchemyAgentStore(db_uri)
    agent = agents.create(uuid4().hex, "wake-test", "test/bundle")
    projects = SqlAlchemyProjectStore(db_uri)
    app = create_app(
        feature_flags=FeatureFlags(frozenset() if gate_off else frozenset({Feature.FACTORY})),
        agent_store=agents,
        file_store=SqlAlchemyFileStore(db_uri),
        conversation_store=SqlAlchemyConversationStore(db_uri),
        artifact_store=artifacts,
        agent_cache=AgentCache(artifact_store=artifacts, cache_dir=tmp_path / "cache"),
        host_store=HostStore(db_uri),
        project_store=projects,
    )
    async with wake_environment(
        db_uri,
        provider_factory=_ProvisionBarrierProvider,
        agent_id=agent.id,
        app=app,
        owner=RESERVED_USER_LOCAL,
    ) as env:
        provider = env.provider
        assert isinstance(provider, _ProvisionBarrierProvider)
        project_id = uuid4().hex
        projects.create(project_id, "Board", None)
        app.state.factory.settings.update(
            project_id, actor_user_id=None, changes={"enabled": True}
        )
        provider.block_provision = True
        async with httpx.AsyncClient(
            transport=httpx.ASGITransport(app=app), base_url="http://server"
        ) as client:
            if entry in ("create", "fork", "move"):
                moving = env.store.create_conversation(agent_id=agent.id, project_id=project_id)
                if entry == "fork":
                    assert env.store.set_conversation_project(env.conv.id, project_id)
                managed = {"host_type": "managed"}
                path, body = {
                    "create": (
                        "/v1/sessions",
                        {**managed, "agent_id": agent.id, "project_id": project_id},
                    ),
                    "fork": (f"/v1/sessions/{env.conv.id}/fork", managed),
                    "move": (f"/v1/sessions/{moving.id}/managed-host", {}),
                }[entry]
                started = await client.post(path, json=body)
                assert started.status_code in (201, 202), started.text
                session_id, sent = started.json()["id"], None
            elif entry == "bundle":
                started = await client.post(
                    "/v1/sessions",
                    data={
                        "metadata": json.dumps({"host_type": "managed", "project_id": project_id})
                    },
                    files={
                        "bundle": (
                            "agent.tar.gz",
                            build_agent_bundle("wake-test"),
                            "application/gzip",
                        )
                    },
                )
                assert started.status_code == 201, started.text
                session_id, sent = started.json()["session_id"], None
            else:
                session_id = env.conv.id
                assert env.store.set_conversation_project(session_id, project_id)
                env.stop_host()
                event = (
                    {"type": "compact", "data": {}}
                    if entry == "compact"
                    else {
                        "type": "message",
                        "data": {
                            "role": "user",
                            "content": [{"type": "input_text", "text": "Hi"}],
                        },
                    }
                )
                sent = asyncio.create_task(
                    client.post(f"/v1/sessions/{session_id}/events", json=event)
                )
            try:
                # Cleanup archives the session while its sandbox provisions.
                assert await asyncio.to_thread(provider.entered.wait, 10)
                assert env.store.archive_conversation_if_project(
                    session_id, expected_project_id=project_id
                )
                provider.release.set()
                if sent is not None:
                    # A request that bound a runner waits on it; the asserts below report that.
                    await asyncio.wait({sent}, timeout=10)
                launch = app.state.managed_launches.get(session_id)
                if launch is not None:
                    await asyncio.wait_for(launch.settled.wait(), 10)
            finally:
                provider.release.set()
                if sent is not None:
                    sent.cancel()
                    await asyncio.gather(sent, return_exceptions=True)
        current = env.store.get_conversation(session_id)
        assert current is not None and current.archived
        if gate_off:
            # With the Factory gate off, the bind gets no launch read and cleanup refuses nothing.
            assert launches and all("original_launch" not in kwargs for kwargs in launches)
            assert current.runner_id is not None
            return
        assert current.runner_id is None
        assert all(not peer.started for peer in env.peers)


@pytest.mark.parametrize("profiled", [False, True], ids=["unprofiled", "profiled"])
@pytest.mark.parametrize("resumable", [False, True], ids=["recreate", "resume-gone"])
@pytest.mark.parametrize("mutation", ["move", "delete", "unchanged"])
async def test_pinned_recreation_cannot_overwrite_a_completed_move(
    sqlite_db_uri: str, profiled: bool, resumable: bool, mutation: str
) -> None:
    """A completed move or deletion must defeat recreation's eventual binding write."""
    provider_factory = _ProfiledProvisionBarrierProvider if profiled else _ProvisionBarrierProvider
    async with (
        wake_environment(
            sqlite_db_uri,
            resumable=resumable,
            provider_factory=provider_factory,
            profiled=profiled,
        ) as env,
        wake_environment(
            sqlite_db_uri, provider_factory=provider_factory, profiled=profiled
        ) as other,
    ):
        env.stop_host()
        provider = env.provider
        assert isinstance(provider, _ProvisionBarrierProvider)
        if mutation == "delete":
            # A sibling session keeps shared compute alive until binding admission runs.
            env.store.create_conversation(host_id=env.host_id, workspace=env.conv.workspace)
        provider.block_provision = True
        task = asyncio.create_task(_start(env, "background", expected_host_id=env.host_id))
        winner = None
        try:
            assert await asyncio.to_thread(provider.entered.wait, 5)
            if mutation == "move":
                other.store.clear_host_binding(env.conv.id, clear_profile=True)
                tracker = other.state.managed_launches
                assert tracker is not env.state.managed_launches
                tracker.begin(env.conv.id)
                moved = tracker.get(env.conv.id)
                assert moved is not None
                await _run_managed_launch(
                    session_id=env.conv.id,
                    owner="owner@example.com",
                    sandbox_config=other.state.sandbox_config,
                    repos=(),
                    tracker=tracker,
                    conversation_store=other.store,
                    host_store=other.hosts,
                    host_registry=other.state.host_registry,
                    tunnel_registry=other.state.tunnel_registry,
                    sandbox_profiles=getattr(other.state, "sandbox_profiles", None),
                )
                assert moved.settled.is_set() and moved.error is None
                winner = other.store.get_conversation(env.conv.id)
                assert winner is not None and winner.host_id != env.host_id
                assert other.peer.started == [winner.runner_id]
            elif mutation == "delete":
                assert await other.store.delete_conversation(env.conv.id)
            provider.release.set()
            outcome = await asyncio.wait_for(task, 10)
        finally:
            provider.release.set()
            task.cancel()
            await asyncio.gather(task, return_exceptions=True)
        assert outcome == ("launched" if mutation == "unchanged" else "host_changed")
        assert len(provider.allocations) == 2
        recreated = provider.allocations[-1]
        current = env.store.get_conversation(env.conv.id)
        if mutation == "move":
            assert current == winner
        elif mutation == "delete":
            assert current is None
        else:
            assert current is not None and current.host_id == env.host_id
            assert env.peer.started == [current.runner_id]
        if mutation != "unchanged":
            assert all(not peer.started for peer in env.peers)
            assert provider.terminated.count(recreated) == (1 if mutation == "move" else 0)
            assert (env.hosts.get_host(env.host_id) is None) is (mutation == "move")
        else:
            assert provider.terminated.count(recreated) == 0
        assert session_wake.wake_start_failures.get(env.conv.id) is None


async def test_move_claim_reports_runner_change_with_failure_backoff(db_uri: str) -> None:
    """A pending move must retain the binding and normal retry backoff without starting work."""
    async with wake_environment(db_uri) as env:
        claim = new_move_claim()
        assert env.store.set_runner_id(env.conv.id, claim)
        began = session_wake.wake_clock()
        assert await _start(env, "background", expected_host_id=env.host_id) == "runner_changed"
        failed = session_wake.wake_start_failures.get(env.conv.id)
        assert failed is not None
        assert failed[0] == 1 and failed[1] > began
        current = env.session()
        assert (current.host_id, current.runner_id) == (env.host_id, claim)
        assert env.peer.started == []
        assert env.provider.resumed == []
        assert len(env.provider.host_starts) == 1


@pytest.mark.parametrize("checked_host", [False, True], ids=["default", "expected-host"])
async def test_unavailable_host_deferral_retains_failure_backoff(
    db_uri: str, checked_host: bool
) -> None:
    """An ordinary unsuccessful wake must back off even when its host binding was checked."""
    async with wake_environment(db_uri) as env:
        env.stop_host()
        env.state.sandbox_config = None
        options = {"expected_host_id": env.host_id} if checked_host else {}
        began = session_wake.wake_clock()
        assert await _start(env, "background", **options) == "deferred"
        failed = session_wake.wake_start_failures.get(env.conv.id)
        assert failed is not None
        assert failed[0] == 1 and failed[1] > began
        current = env.session()
        assert (current.host_id, current.runner_id) == (env.host_id, None)
        assert env.peer.started == []
        assert env.provider.resumed == []
        assert len(env.provider.host_starts) == 1


async def test_runner_launch_exception_completes_once_with_failure_backoff(db_uri: str) -> None:
    """A peer transport exception must produce one failed result and the ordinary retry delay."""
    async with wake_environment(db_uri) as env:
        env.peer.launch_error = RuntimeError("runner launch connection failed")
        completed: list[str] = []
        began = session_wake.wake_clock()
        task = session_wake.start_session_wake(
            env.conv, env.state, env.store, env.router, failure_message="Could not wake session %s"
        )
        assert task is not None
        task.add_done_callback(lambda done: completed.append(done.result()))
        assert await asyncio.wait_for(task, 10) == "failed"
        assert completed == ["failed"]
        failed = session_wake.wake_start_failures.get(env.conv.id)
        assert failed is not None
        assert failed[0] == 1 and failed[1] > began
        assert env.session().runner_id is not None
        assert env.peer.started == []
        assert env.provider.resumed == []


@pytest.fixture
def wake_time(monkeypatch: pytest.MonkeyPatch) -> SimpleNamespace:
    """Advance the wake's monotonic clock without waiting for real cooldowns."""
    clock = SimpleNamespace(now=0.0)
    monkeypatch.setattr(session_wake, "wake_clock", lambda: clock.now)
    return clock


async def test_held_turn_connect_then_drop_keeps_one_wake_per_gap(
    db_uri: str, wake_time: SimpleNamespace, tmp_path: Path, runtime_init: None
) -> None:
    """Delivery, receipt and another input must not reopen or slide the session's wake gap."""
    artifacts = LocalArtifactStore(str(tmp_path / "artifacts"))
    artifacts.put("test/bundle", build_agent_bundle("wake-test"))
    agents = SqlAlchemyAgentStore(db_uri)
    agent = agents.create(uuid4().hex, "wake-test", "test/bundle")
    app = create_app(
        agent_store=agents,
        file_store=SqlAlchemyFileStore(db_uri),
        conversation_store=SqlAlchemyConversationStore(db_uri),
        artifact_store=artifacts,
        agent_cache=AgentCache(artifact_store=artifacts, cache_dir=tmp_path / "cache"),
        host_store=HostStore(db_uri),
        project_store=SqlAlchemyProjectStore(db_uri),
    )
    async with wake_environment(db_uri, agent_id=agent.id, app=app) as env:
        inputs = app.state.session_inputs
        first, second = "1" * 32, "2" * 32
        forwarded: list[dict[str, Any]] = []

        async def answer_runner() -> None:
            """Keep queue delivery and relay subscription real across the runner receipt."""
            runner_id = env.session().runner_id
            assert runner_id is not None
            connection = env.state.tunnel_registry.get(runner_id)
            assert connection is not None
            while True:
                outbound = await connection.outbound_queue.get()
                frame = decode_frame(outbound.data)
                if not isinstance(frame, RequestFrame):
                    continue
                streaming = frame.method == "GET" and frame.path.endswith("/stream")
                if frame.method == "POST" and frame.path.endswith("/events"):
                    forwarded.append(json.loads(decode_body(frame.body or "", frame.encoding)))
                env.state.tunnel_registry.route_response_frame(
                    runner_id,
                    ResponseHeadFrame(
                        id=frame.id,
                        status=200 if streaming else 202,
                        headers=[
                            [
                                "content-type",
                                "text/event-stream" if streaming else "application/json",
                            ]
                        ],
                    ),
                )
                env.state.tunnel_registry.route_response_frame(
                    runner_id,
                    ResponseBodyFrame(
                        id=frame.id,
                        body='data: {"type": "session.heartbeat"}\n\n'
                        if streaming
                        else '{"queued": true}',
                        encoding="utf-8",
                    ),
                )
                if not streaming:
                    env.state.tunnel_registry.route_response_frame(
                        runner_id, ResponseEndFrame(id=frame.id)
                    )

        runner: asyncio.Task[None] | None = None
        env.stop_host()
        try:
            assert (
                await deliver_turn_result(
                    app, inputs, env.conv, "First", user_id=None, stable_id=first
                )
                is None
            )
            task = session_wake.wake_starts.get(env.conv.id)
            assert task is not None
            assert await asyncio.wait_for(task, 10) == "launched"
            assert len(env.provider.resumed) == 1
            token = env.provider.host_starts[-1].token
            runner = asyncio.create_task(answer_runner())
            assert await inputs.deliver_pending(app, env.conv.id)
            await poll_until_async(lambda: bool(forwarded), timeout_s=10)
            async with httpx.AsyncClient(
                transport=httpx.ASGITransport(app=app), base_url="http://server"
            ) as client:
                receipt = await client.post(
                    f"/v1/sessions/{env.conv.id}/events",
                    json={
                        "type": "external_conversation_item",
                        "data": {
                            "item_type": "message",
                            "item_data": {
                                "role": "user",
                                "content": [{"type": "input_text", "text": "First"}],
                            },
                            "response_id": "first-receipt",
                        },
                    },
                )
                assert receipt.status_code in (200, 201, 202), receipt.text
            await poll_until_async(
                lambda: not env.store.list_pending_inputs(env.conv.id), timeout_s=10
            )
            assert [event["content"][0]["text"] for event in forwarded] == ["First"]
            receipts = [
                item
                for item in env.store.list_items(env.conv.id).data
                if item.response_id == "first-receipt"
            ]
            assert len(receipts) == 1
            assert receipts[0].data.content == [{"type": "input_text", "text": "First"}]
            env.disconnect_host_and_runner()
            runner.cancel()
            await asyncio.gather(runner, return_exceptions=True)
            before = env.provider.calls.copy()
            for instant, stable_id in ((100, second), (800, second)):
                wake_time.now = instant
                result = await deliver_turn_result(
                    app,
                    inputs,
                    env.conv,
                    "First" if stable_id == first else "Second",
                    user_id=None,
                    stable_id=stable_id,
                )
                assert result is None
                pending = session_wake.wake_starts.get(env.conv.id)
                if pending is not None:
                    await asyncio.wait_for(pending, 10)
                assert env.provider.calls == before
                assert env.hosts.resolve_launch_token(env.host_id, token) is not None
                assert [item.id for item in env.store.list_pending_inputs(env.conv.id)] == [second]
            wake_time.now = 900
            assert (
                await deliver_turn_result(
                    app, inputs, env.conv, "Second", user_id=None, stable_id=second
                )
                is None
            )
            task = session_wake.wake_starts.get(env.conv.id)
            assert task is not None
            assert await asyncio.wait_for(task, 10) == "launched"
            assert len(env.provider.resumed) == 2
            assert len(env.provider.host_starts) == 3
            assert env.hosts.resolve_launch_token(env.host_id, token) is None
            assert [item.id for item in env.store.list_pending_inputs(env.conv.id)] == [second]
            # A person's new turn wakes inside the gap and starts the next one; its retry waits.
            env.disconnect_host_and_runner()
            third = "3" * 32
            wake_time.now = 1000
            assert (
                await deliver_turn_result(
                    app,
                    inputs,
                    env.conv,
                    "Third",
                    user_id=None,
                    stable_id=third,
                    person_authored=True,
                )
                is None
            )
            task = session_wake.wake_starts.get(env.conv.id)
            assert task is not None
            assert await asyncio.wait_for(task, 10) == "launched"
            assert len(env.provider.resumed) == 3
            env.disconnect_host_and_runner()
            before = env.provider.calls.copy()
            for instant, stable_id, person in ((1100, third, True), (1850, second, False)):
                wake_time.now = instant
                result = await deliver_turn_result(
                    app,
                    inputs,
                    env.conv,
                    "Third" if person else "Second",
                    user_id=None,
                    stable_id=stable_id,
                    person_authored=person,
                )
                assert result is None
                pending = session_wake.wake_starts.get(env.conv.id)
                if pending is not None:
                    await asyncio.wait_for(pending, 10)
                assert env.provider.calls == before
            # A concurrent retry reads before the first save, so only its save sees the duplicate.
            with patch.object(inputs.conversations, "get_item", return_value=None):
                assert (
                    await deliver_turn_result(
                        app,
                        inputs,
                        env.conv,
                        "Third",
                        user_id=None,
                        stable_id=third,
                        person_authored=True,
                    )
                    is None
                )
            pending = session_wake.wake_starts.get(env.conv.id)
            if pending is not None:
                await asyncio.wait_for(pending, 10)
            assert env.provider.calls == before
            pending_ids = [item.id for item in env.store.list_pending_inputs(env.conv.id)]
            assert pending_ids.count(third) == 1
        finally:
            await inputs.shutdown()
            if runner is not None:
                runner.cancel()
                await asyncio.gather(runner, return_exceptions=True)


@pytest.mark.parametrize("blocked_by", ["dedupe", "failure"])
async def test_unscheduled_held_wake_sets_no_gap(
    db_uri: str, wake_time: SimpleNamespace, blocked_by: str
) -> None:
    """An existing flight or longer failure backoff must not spend a held wake's gap."""
    async with wake_environment(db_uri) as env:
        env.stop_host()
        env.provider.fail_on_resume = blocked_by == "failure"
        ordinary = session_wake.start_session_wake(
            env.conv, env.state, env.store, env.router, failure_message="Could not wake %s"
        )
        assert ordinary is not None
        inputs = ManagedStartupInputs(env.store, env.state.host_registry)
        app = SimpleNamespace(state=env.state)
        try:
            if blocked_by == "failure":
                assert await ordinary == "failed"
                assert session_wake.wake_start_failures[env.conv.id] == (1, 900)
            wake_time.now = 100
            with recorded_statements(db_uri, own_work_only=True) as sql:
                _wake_held_turn(app, inputs, env.conv)
            assert sql == []
            if blocked_by == "dedupe":
                assert session_wake.wake_starts.get(env.conv.id) is ordinary
                assert await ordinary == "launched"
                env.disconnect_host_and_runner()
            else:
                wake_time.now = 900
            assert await _start(env, "held") == (
                "failed" if blocked_by == "failure" else "launched"
            )
            if blocked_by == "failure":
                assert session_wake.wake_start_failures[env.conv.id] == (2, 2700)
                wake_time.now = 2600
                before = env.provider.calls.copy()
                assert await _start(env, "held") == "blocked"
                assert env.provider.calls == before
                wake_time.now = 2700
                env.provider.fail_on_resume = False
                assert await _start(env, "held") == "launched"
                assert len(env.provider.resumed) == 1
            else:
                assert len(env.provider.resumed) == 2
            assert session_wake.wake_start_failures.get(env.conv.id) is None
        finally:
            await inputs.shutdown()


async def test_persons_held_wake_retries_through_failure_backoff_once(
    db_uri: str, wake_time: SimpleNamespace
) -> None:
    """A person's turn retries a failed wake now, like a message, but never twice at once."""
    async with wake_environment(db_uri) as env:
        env.stop_host()
        env.provider.fail_on_resume = True
        inputs = ManagedStartupInputs(env.store, env.state.host_registry)
        app = SimpleNamespace(state=env.state)
        try:
            assert await _start(env, "background") == "failed"
            assert session_wake.wake_start_failures[env.conv.id] == (1, 900)
            assert env.state.managed_launches.unattended_backoff(env.conv.id) is not None
            wake_time.now = 60
            assert await _start(env, "held") == "blocked"
            assert env.provider.calls["resume"] == 1
            # Reaching the provider means neither failure backoff refused the person's turn.
            _wake_held_turn(app, inputs, env.conv, person_authored=True)
            task = session_wake.wake_starts.get(env.conv.id)
            assert task is not None and await asyncio.wait_for(task, 10) == "failed"
            assert env.provider.calls["resume"] == 2
            assert session_wake.wake_start_failures[env.conv.id] == (2, 1860)
            wake_time.now = 1800
            assert await _start(env, "held") == "blocked"
            env.provider.fail_on_resume = False
            _wake_held_turn(app, inputs, env.conv, person_authored=True)
            running = session_wake.wake_starts.get(env.conv.id)
            assert running is not None
            _wake_held_turn(app, inputs, env.conv, person_authored=True)
            assert session_wake.wake_starts.get(env.conv.id) is running
            assert await asyncio.wait_for(running, 10) == "launched"
            assert env.provider.calls["resume"] == 3
            assert len(env.provider.resumed) == 1
            assert session_wake.wake_start_failures.get(env.conv.id) is None
        finally:
            await inputs.shutdown()


@pytest.mark.parametrize("minutes_since_held_wake", [20, 10])
async def test_board_wake_resumes_the_leads_stopped_sandbox(
    db_uri: str,
    wake_time: SimpleNamespace,
    tmp_path: Path,
    runtime_init: None,
    minutes_since_held_wake: int,
) -> None:
    """A person's Wake from a stalled card resumes the Lead even inside the held-turn gap."""
    from omnigent.factory.identity_store import LEAD_IDENTITY_UUID
    from omnigent.server.auth import LEVEL_OWNER, UnifiedAuthProvider
    from omnigent.server.feature_flags import resolve_feature_flags
    from omnigent.stores.conversation_store import PROJECT_IDENTITY_LABEL_KEY
    from omnigent.stores.permission_store.sqlalchemy_store import SqlAlchemyPermissionStore

    owner = "alice@example.com"

    artifacts = LocalArtifactStore(str(tmp_path / "artifacts"))
    artifacts.put("test/bundle", build_agent_bundle("lead"))
    agents = SqlAlchemyAgentStore(db_uri)
    agent = agents.create(uuid4().hex, "lead", "test/bundle")
    app = create_app(
        feature_flags=resolve_feature_flags({"OMNIGENT_FEATURES": "factory"}),
        agent_store=agents,
        file_store=SqlAlchemyFileStore(db_uri),
        conversation_store=SqlAlchemyConversationStore(db_uri),
        artifact_store=artifacts,
        agent_cache=AgentCache(artifact_store=artifacts, cache_dir=tmp_path / "cache"),
        host_store=HostStore(db_uri),
        project_store=SqlAlchemyProjectStore(db_uri),
        permission_store=(permissions := SqlAlchemyPermissionStore(db_uri)),
        auth_provider=UnifiedAuthProvider(source="header"),
    )
    async with (
        wake_environment(db_uri, agent_id=agent.id, app=app, owner=owner) as env,
        httpx.AsyncClient(
            transport=httpx.ASGITransport(app=app),
            base_url="http://server",
            headers={"X-Forwarded-Email": owner},
        ) as client,
    ):
        permissions.ensure_user(owner)
        permissions.grant(owner, env.conv.id, LEVEL_OWNER)
        project_id = (await client.post("/v1/projects", json={"name": "Board"})).json()["id"]
        app.state.factory.settings.update(
            project_id, actor_user_id=owner, changes={"enabled": True}
        )
        filed = await client.patch(f"/v1/sessions/{env.conv.id}", json={"project_id": project_id})
        assert filed.status_code == 200, filed.text
        lead = app.state.factory.identities.get_identity(project_id, LEAD_IDENTITY_UUID)
        env.store.set_labels(env.conv.id, {PROJECT_IDENTITY_LABEL_KEY: lead.id})
        assert app.state.factory.identities.set_active_session(project_id, lead.id, env.conv.id)

        env.disconnect_host_and_runner()
        tickets = f"/v1/projects/{project_id}/tickets"
        ticket = await client.post(tickets, json={"title": "Stalled work"})
        assert ticket.status_code < 300, ticket.text
        earlier = session_wake.wake_starts.get(env.conv.id)
        assert earlier is not None and await asyncio.wait_for(earlier, 10) == "launched"
        await poll_until_async(lambda: env.hosts.is_online(env.host_id))
        env.disconnect_host_and_runner()
        wake_time.now = minutes_since_held_wake * 60

        wake = await client.post(
            f"{tickets}/{ticket.json()['id']}/comments",
            json={
                "text": "@Lead\nWake from the board: this ticket has had no one on it for 30m. "
                "Please find out why and get it moving."
            },
        )
        assert wake.status_code == 200, wake.text
        await poll_until_async(
            lambda: len(env.provider.resumed) == 2 and env.hosts.is_online(env.host_id),
            timeout_s=15,
        )


async def test_held_wake_gap_isolates_sessions_workspaces_and_ordinary_starts(
    db_uri: str, wake_time: SimpleNamespace
) -> None:
    """A held cooldown must not suppress another session, workspace or ordinary start."""
    with workspace_scope(17):
        async with wake_environment(db_uri) as first:
            first.stop_host()
            assert await _start(first, "held") == "launched"
            first.disconnect_host_and_runner()
            assert await _start(first, "held") == "blocked"
            assert await _start(first, "background") == "launched"
            assert len(first.provider.resumed) == 2
            first.disconnect_host_and_runner()
            assert await _start(first, "held") == "blocked"
            async with wake_environment(db_uri) as other:
                other.stop_host()
                assert await _start(other, "held") == "launched"
                assert len(other.provider.resumed) == 1
            with workspace_scope(18):
                async with wake_environment(db_uri, conversation_id=first.conv.id) as other:
                    other.stop_host()
                    assert await _start(other, "held") == "launched"
                    assert len(other.provider.resumed) == 1


@pytest.mark.parametrize(
    ("case", "sql_count", "outcome"),
    [
        ("default-live", 32, "launched"),
        ("default-stopped", 59, "launched"),
        ("host-changed", 5, "host_changed"),
        ("runner-only-stopped", 5, "host_not_ready"),
        ("expected-dead", 37, "launched"),
        ("both-dead", 34, "launched"),
        ("expected-alive", 9, "deferred"),
        ("expected-stopped", 67, "launched"),
        ("held-gap-blocked", 0, "blocked"),
    ],
)
async def test_wake_sql_statement_budget(
    tmp_path: Path, case: str, sql_count: int, outcome: str
) -> None:
    """Unexpected SQL on an ordinary or rejected wake must fail the SQLite load budget."""
    db_uri = f"sqlite:///{tmp_path / 'wake-budget.db'}"
    async with wake_environment(db_uri) as env:
        options: dict[str, Any] = {}
        if case == "held-gap-blocked":
            assert await _start(env, "held") == "launched"
            env.disconnect_host_and_runner()
        before = env.provider.calls.copy()
        if case in {"default-stopped", "runner-only-stopped", "expected-stopped"}:
            env.stop_host()
        if case == "runner-only-stopped":
            options["runner_only"] = True
        elif case == "expected-stopped":
            options["expected_host_id"] = env.host_id
        elif case == "host-changed":
            options["expected_host_id"] = env.host_id
            env.store.set_host_id(env.conv.id, "b" * 32, workspace="/other")
        elif case in {"expected-dead", "both-dead", "expected-alive"}:
            options["expected_host_id"] = env.host_id
            options["runner_only"] = case == "both-dead"
            env.store.set_runner_id(env.conv.id, "existing-runner")
            env.peer.status = "alive" if case == "expected-alive" else "dead"
        with recorded_statements(db_uri, own_work_only=True) as statements:
            result = await _start(
                env, "held" if case == "held-gap-blocked" else "background", **options
            )
        assert result == outcome
        assert len(statements) == sql_count, statements
        if case == "held-gap-blocked":
            assert env.provider.calls == before
