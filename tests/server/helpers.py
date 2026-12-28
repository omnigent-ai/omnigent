"""Shared helper functions for server integration tests."""

from __future__ import annotations

import asyncio
import io
import json
import re
import tarfile
import threading
from collections.abc import Awaitable, Callable
from dataclasses import dataclass, field, replace
from typing import Any, ClassVar

import click
import httpx
import pytest
import yaml
from asgiref.testing import ApplicationCommunicator
from fastapi import FastAPI
from starlette.requests import Request

from omnigent.host.frames import HostFrame, decode_host_frame
from omnigent.onboarding.sandboxes import (
    RemoteCommandResult,
    RemoteProcess,
    SandboxLauncher,
)
from omnigent.onboarding.sandboxes.types import SandboxCapabilities
from omnigent.runner.transports.ws_tunnel.frames import HelloFrame
from omnigent.runner.transports.ws_tunnel.registry import TunnelRegistry
from omnigent.runtime import session_stream
from omnigent.server.activity_logging import ActivityLog, install_server_activity_observer
from omnigent.server.host_registry import HostConnection, HostRegistry
from omnigent.server.smart_routing import RoutingResult, RoutingSettings
from tests._helpers.polling import poll_until_async
from tests.budgets import budget


def session_create_request(app: FastAPI) -> Request:
    """A POST request for calling the app's session creation handler directly."""
    return Request(
        {
            "type": "http",
            "method": "POST",
            "path": "/",
            "query_string": b"",
            "headers": [],
            "app": app,
        }
    )


def all_session_ids(db_uri: str) -> set[str]:
    """Every stored session, side chats and children included."""
    from sqlalchemy import select

    from omnigent.db.db_models import SqlConversation, current_workspace_id
    from omnigent.db.utils import get_or_create_engine

    with get_or_create_engine(db_uri).connect() as connection:
        return set(
            connection.execute(
                select(SqlConversation.id).where(
                    SqlConversation.workspace_id == current_workspace_id()
                )
            ).scalars()
        )


# Sentinel ready event so a stream collector's registration is a
# deterministic sync point (first delivered item) rather than a
# sleep-and-hope. Never validated at the SSE wire (the collector
# subscribes to the in-process pub/sub directly).
_COLLECTOR_READY = {"type": "_collector_ready"}


async def wait_for_tunnel_registration(
    communicator: ApplicationCommunicator,
    registry: HostRegistry | TunnelRegistry,
    peer_id: str,
) -> None:
    """Wait for durable registration, surfacing a failed or closed ASGI task."""
    try:
        # Registration includes off-thread database work; use the shared setup polling budget.
        await poll_until_async(
            lambda: communicator.future.done() or registry.get(peer_id) is not None,
            timeout_s=budget(15.0),
            interval_s=0.01,
        )
    except AssertionError as exc:
        stack = io.StringIO()
        communicator.future.print_stack(file=stack)
        raise AssertionError(
            f"Tunnel {peer_id} did not register; ASGI task:\n{stack.getvalue()}"
        ) from exc
    if communicator.future.done():
        communicator.future.result()
        raise AssertionError(f"Tunnel {peer_id} closed before registration")


@dataclass
class SessionStreamCollector:
    """
    A live ``session_stream`` subscriber capturing published events.

    Used by presence tests to observe broadcasts through the same
    pub/sub path the SSE route consumes — every assertion exercises
    the real publish pipeline, not a mock.

    :param queue: Events delivered to this subscriber, in order.
    :param task: The pump task draining ``subscribe`` into ``queue``.
    """

    queue: asyncio.Queue[dict[str, Any]]
    task: asyncio.Task[None]

    async def next_event(self, timeout: float | None = None) -> dict[str, Any]:
        """
        Await the next published event.

        :param timeout: Explicit seconds before failing; defaults to ``budget(2.0)``.
            Caller-supplied timeouts are not scaled again.
        :returns: The event dict as published.
        """
        if timeout is None:
            timeout = budget(2.0)
        return await asyncio.wait_for(self.queue.get(), timeout)

    async def assert_no_event(self, within: float) -> None:
        """
        Assert no event is published within the window.

        :param within: Seconds to wait, e.g. ``0.2``. Chosen per test
            to comfortably cover the (shrunken) timer under test, so
            a spurious broadcast — the breakage being tested for —
            lands inside the window deterministically.
        """
        try:
            event = await asyncio.wait_for(self.queue.get(), within)
        except TimeoutError:
            return
        raise AssertionError(f"unexpected broadcast: {event!r}")

    async def stop(self) -> None:
        """Cancel the pump task and await its teardown."""
        self.task.cancel()
        await asyncio.gather(self.task, return_exceptions=True)


async def start_session_stream_collector(conv_id: str) -> SessionStreamCollector:
    """
    Subscribe to a conversation's live stream and pump into a queue.

    Returns only after the subscriber slot is registered (signalled by
    the ready sentinel), so an event published right after this call
    is guaranteed to fan out to the collector.

    :param conv_id: Conversation to subscribe to, e.g. ``"conv_abc"``.
    :returns: The running collector.
    """
    queue: asyncio.Queue[dict[str, Any]] = asyncio.Queue()
    registered = asyncio.Event()

    async def _pump() -> None:
        async for event in session_stream.subscribe(conv_id, ready_event=_COLLECTOR_READY):
            if event is _COLLECTOR_READY:
                registered.set()
                continue
            queue.put_nowait(event)

    task = asyncio.create_task(_pump())
    await asyncio.wait_for(registered.wait(), 2.0)
    return SessionStreamCollector(queue=queue, task=task)


@dataclass
class HostStartInvocation:
    """
    The managed-host start command a fake launcher observed.

    Parsed from the ``omnigent host`` start command the managed-launch
    orchestration runs inside the sandbox, so tests can assert on (and
    act with) the exact identity + credential the server injected.

    :param host_id: Value of the injected ``OMNIGENT_HOST_ID``.
    :param host_name: Value of the injected ``OMNIGENT_HOST_NAME``.
    :param token: Value of the injected ``OMNIGENT_HOST_TOKEN`` — the
        raw launch token.
    :param command: The full shell command, for free-form assertions.
    """

    host_id: str
    host_name: str
    token: str
    command: str


class FakeSandboxLauncher(SandboxLauncher):
    """
    Recording :class:`SandboxLauncher` for managed-host tests.

    Provisions nothing: ``provision`` returns a fixed sandbox id,
    ``run`` records commands and answers the two the managed flow
    issues (the ``$HOME`` probe and the host start). When the start
    command arrives, its injected identity/token are parsed into a
    :class:`HostStartInvocation` and handed to ``on_host_start`` so the
    test can simulate the sandbox host registering (directly via the
    host store, or through a real tunnel connection).

    Primitives the managed flow never touches raise ``AssertionError``
    so an unintended call fails the test loudly.

    :param on_host_start: Callback invoked with the parsed
        :class:`HostStartInvocation` when the host start command runs.
        ``None`` records the invocation without side effects.
    :param fail_on_host_start: When ``True``, the host start command
        raises ``click.ClickException`` (simulates the in-sandbox
        start failing).
    :param fail_on_command: Substring that makes a matching ``run``
        command raise ``click.ClickException``, e.g. ``"git clone"``
        (simulates an in-sandbox command failing). ``None`` disables.
    :param home: ``$HOME`` the fake sandbox reports, e.g. ``"/root"``.
    :param can_resume: Whether this fake advertises in-place sandbox resume.
    :param fail_on_resume: When ``True``, ``resume`` raises
        ``click.ClickException``.
    :param provision_gate: When set, ``provision`` blocks until the
        event is set — a deterministic hold-the-launch-mid-provision
        point for tests of the background managed launch (``provision``
        runs on an ``asyncio.to_thread`` worker, so a
        ``threading.Event`` is the correct primitive). ``None``
        provisions immediately.
    """

    provider: ClassVar[str] = "modal"

    def __init__(
        self,
        *,
        on_host_start: Callable[[HostStartInvocation], None] | None = None,
        fail_on_host_start: bool = False,
        fail_on_command: str | None = None,
        home: str = "/root",
        can_resume: bool = False,
        resume_preserves_host: bool = False,
        started_sandbox_id: str | None = None,
        fail_on_resume: bool = False,
        provision_gate: threading.Event | None = None,
    ) -> None:
        self._on_host_start = on_host_start
        # Public + mutable: relaunch tests flip the failure mode between
        # the first launch and the relaunch under test.
        self.fail_on_host_start = fail_on_host_start
        self._fail_on_command = fail_on_command
        self._home = home
        self.can_resume = can_resume
        self._resume_preserves_host = resume_preserves_host
        # When set, the host start surfaces this as the provider-assigned id (the
        # Lambda MicroVMs shape: a real id only known at start, which the
        # framework must persist over the reserved provision name).
        self._started_sandbox_id = started_sandbox_id
        self.fail_on_resume = fail_on_resume
        self._provision_gate = provision_gate
        # Image reference / secret names / env names the production code
        # constructed the launcher with (captured by the
        # ctor-monkeypatch shims).
        self.image: str | None = None
        self.template: str | None = None
        self.secrets: list[str] | None = None
        self.env: list[str] | None = None
        self.region: str | None = None
        self.ttl: str | None = None
        self.endpoint: str | None = None
        self.home_dir: str | None = None
        self.registry: dict[str, object] | None = None
        self.disk_size_gb: int | None = None
        self.cpus: int | None = None
        self.memory_mib: int | None = None
        self.base_url: str | None = None
        self.gateway_profile: str | None = None
        self.snapshot_name: str | None = None
        self.workdir: str | None = None
        self.vcpus: int | None = None
        self.memory_mb: int | None = None
        self.disk_gb: int | None = None
        self.idle_pause_after_s: int | None = None
        self.cluster: str | None = None
        # Microsandbox ctor wiring (captured by
        # install_fake_microsandbox_launcher).
        self.cpus: int | None = None
        self.memory_mib: int | None = None
        self.idle_timeout_s: int | None = None
        self.network: str | None = None
        self.host_ports: list[int] | None = None
        # Daytona ctor wiring (captured by install_fake_daytona_launcher).
        self.snapshot: str | None = None
        self.cpu: int | None = None
        self.memory: int | None = None
        self.disk: int | None = None
        self.auto_stop_minutes: int | None = None
        self.auto_delete_interval: int | None = None
        self.daytona_secrets: dict[str, str] | None = None
        # Kubernetes ctor wiring (captured by install_fake_kubernetes_launcher).
        self.namespace: str | None = None
        self.secret_name: str | None = None
        self.service_account: str | None = None
        self.node_selector: dict[str, str] | None = None
        self.kubeconfig: str | None = None
        self.in_cluster: bool | None = None
        self.resources: dict[str, object] | None = None
        self.pvc_mounts: list[dict[str, object]] | None = None
        self.secret_mounts: list[dict[str, object]] | None = None
        self.tolerations: list[dict[str, object]] | None = None
        self.pod_ready_timeout_s: int | None = None
        self.runtime_class: str | None = None
        self.home_size_limit: str | None = None
        self.agent_images: dict[str, str] | None = None
        self.agent_service_accounts: dict[str, str] | None = None
        # Lambda MicroVM ctor wiring (captured by
        # install_fake_lambda_microvm_launcher).
        self.region: str | None = None
        self.image_identifier: str | None = None
        self.image_version: str | None = None
        self.execution_role_arn: str | None = None
        self.egress_network_connectors: list[str] | None = None
        self.prepared = False
        self.provisioned_names: list[str] = []
        self.commands: list[str] = []
        self.host_starts: list[HostStartInvocation] = []
        self.terminated: list[str] = []
        self.resumed: list[str] = []
        self.stopped: list[str] = []

    @property
    def capabilities(self) -> SandboxCapabilities:
        """The base flags, plus the host-preserving resume this fake can claim."""
        return replace(super().capabilities, resume_preserves_host=self._resume_preserves_host)

    def prepare(self) -> None:
        """Record the preflight call (no real SDK/credential check)."""
        self.prepared = True

    def provision(self, name: str) -> str:
        """Record provisioning and return a per-generation sandbox id.

        Ids increment per call (``sb-fake-1``, ``sb-fake-2``, …) so
        relaunch tests can tell sandbox generations apart.
        """
        if self._provision_gate is not None:
            # Bounded so a test that forgets to release the gate fails
            # with a clear message instead of hanging into the pytest
            # timeout.
            assert self._provision_gate.wait(timeout=30), "test never released the provision gate"
        self.provisioned_names.append(name)
        return f"sb-fake-{len(self.provisioned_names)}"

    def attach(self, sandbox_id: str) -> None:
        """Unused by the managed flow — fail loud if reached."""
        raise AssertionError("managed launch must not attach to existing sandboxes")

    def keep_alive(self, sandbox_id: str) -> None:
        """Unused by the managed flow — fail loud if reached."""
        raise AssertionError("managed launch must not call keep_alive")

    def run(self, sandbox_id: str, command: str, *, check: bool = True) -> RemoteCommandResult:
        """Record the command and answer the managed flow's probes."""
        self.commands.append(command)
        if self._fail_on_command is not None and self._fail_on_command in command:
            raise click.ClickException(f"simulated failure of: {command}")
        if 'printf %s "$HOME"' in command:
            return RemoteCommandResult(returncode=0, stdout=self._home, stderr="")
        if "omnigent host" in command:
            if self.fail_on_host_start:
                raise click.ClickException("simulated in-sandbox host start failure")
            invocation = _parse_host_start(command)
            self.host_starts.append(invocation)
            # Surface a provider-assigned id (known only at start) for the
            # framework's write-back, mirroring Lambda MicroVMs' run-microvm.
            if self._started_sandbox_id is not None:
                self.started_sandbox_id = self._started_sandbox_id
            if self._on_host_start is not None:
                self._on_host_start(invocation)
        return RemoteCommandResult(returncode=0, stdout="", stderr="")

    def put(self, sandbox_id: str, local_path: Any, remote_path: str) -> None:
        """Unused by the managed flow — fail loud if reached."""
        raise AssertionError("managed launch must not ship files (image is pre-baked)")

    def stream_exec(self, sandbox_id: str, command: str, *, pty: bool = False) -> RemoteProcess:
        """Unused by the managed flow — fail loud if reached."""
        raise AssertionError("managed launch must not stream_exec")

    def exec_foreground(self, sandbox_id: str, command: str) -> int:
        """Unused by the managed flow — fail loud if reached."""
        raise AssertionError("managed launch must not exec_foreground")

    def wheel_install_command(self, remote_tgz_path: str) -> str:
        """Unused by the managed flow — fail loud if reached."""
        raise AssertionError("managed launch must not install wheels (image is pre-baked)")

    def terminate(self, sandbox_id: str) -> None:
        """Record the termination."""
        self.terminated.append(sandbox_id)

    def stop(self, sandbox_id: str) -> None:
        """Record the stop."""
        self.stopped.append(sandbox_id)

    def resume(self, sandbox_id: str) -> None:
        """Record the resume."""
        if self.fail_on_resume:
            raise click.ClickException("simulated provider resume failure")
        self.resumed.append(sandbox_id)


def _parse_host_start(command: str) -> HostStartInvocation:
    """
    Parse the injected identity/token out of a host start command.

    The managed flow injects ``OMNIGENT_HOST_TOKEN`` / ``_HOST_ID`` /
    ``_HOST_NAME`` as inline env assignments; the values are
    shell-safe tokens (``shlex.quote`` leaves them unquoted), so a
    plain non-space match recovers them.

    :param command: The recorded shell command.
    :returns: The parsed invocation.
    :raises AssertionError: If any of the three env vars is missing —
        the production command regressed.
    """
    values: dict[str, str] = {}
    for var in ("OMNIGENT_HOST_TOKEN", "OMNIGENT_HOST_ID", "OMNIGENT_HOST_NAME"):
        match = re.search(rf"{var}=(\S+)", command)
        assert match is not None, f"host start command missing {var}: {command}"
        values[var] = match.group(1)
    return HostStartInvocation(
        host_id=values["OMNIGENT_HOST_ID"],
        host_name=values["OMNIGENT_HOST_NAME"],
        token=values["OMNIGENT_HOST_TOKEN"],
        command=command,
    )


def install_fake_modal_launcher(
    monkeypatch: Any,  # pytest.MonkeyPatch — Any avoids importing pytest in a helpers module
    fake: FakeSandboxLauncher,
) -> None:
    """
    Substitute the fake for ``ModalSandboxLauncher`` at its public seam.

    The managed flow constructs ``ModalSandboxLauncher(image=…)`` (and
    the terminate path constructs it bare); the shim records the image
    on the fake and hands the fake back, so production code runs
    unmodified against it.

    :param monkeypatch: The test's ``pytest.MonkeyPatch``.
    :param fake: The fake launcher to substitute.
    """
    import omnigent.onboarding.sandboxes.modal as modal_mod

    def _ctor(
        *, image: str | None = None, secrets: list[str] | None = None
    ) -> FakeSandboxLauncher:
        """Stand-in constructor recording the construction wiring."""
        fake.image = image
        fake.secrets = secrets
        return fake

    monkeypatch.setattr(modal_mod, "ModalSandboxLauncher", _ctor)


def install_fake_daytona_launcher(
    monkeypatch: Any,  # pytest.MonkeyPatch — Any avoids importing pytest in a helpers module
    fake: FakeSandboxLauncher,
) -> None:
    """
    Substitute the fake for ``DaytonaSandboxLauncher`` at its public seam.

    The managed flow constructs ``DaytonaSandboxLauncher(image=…,
    env=…, cpu=…, …)``; the shim records each on the fake and hands the
    fake back, so production code runs unmodified against it.

    :param monkeypatch: The test's ``pytest.MonkeyPatch``.
    :param fake: The fake launcher to substitute.
    """
    import omnigent.onboarding.sandboxes.daytona as daytona_mod

    def _ctor(
        *,
        image: str | None = None,
        snapshot: str | None = None,
        env: list[str] | None = None,
        cpu: int | None = None,
        memory: int | None = None,
        disk: int | None = None,
        auto_stop_minutes: int | None = None,
        auto_delete_interval: int | None = None,
        secrets: dict[str, str] | None = None,
    ) -> FakeSandboxLauncher:
        """Stand-in constructor recording the construction wiring."""
        fake.image = image
        fake.env = env
        fake.cpu = cpu
        fake.snapshot = snapshot
        fake.memory = memory
        fake.disk = disk
        fake.auto_stop_minutes = auto_stop_minutes
        fake.auto_delete_interval = auto_delete_interval
        fake.daytona_secrets = secrets
        return fake

    monkeypatch.setattr(daytona_mod, "DaytonaSandboxLauncher", _ctor)


def install_fake_blaxel_launcher(
    monkeypatch: Any,
    fake: FakeSandboxLauncher,
) -> None:
    """Substitute the fake for ``BlaxelSandboxLauncher``."""
    import omnigent.onboarding.sandboxes.blaxel as blaxel_mod

    def _ctor(
        *,
        image: str | None = None,
        env: list[str] | None = None,
        region: str | None = None,
        memory_mb: int | None = None,
        ttl: str | None = None,
    ) -> FakeSandboxLauncher:
        fake.image = image
        fake.env = env
        fake.region = region
        fake.memory_mb = memory_mb
        fake.ttl = ttl
        return fake

    monkeypatch.setattr(blaxel_mod, "BlaxelSandboxLauncher", _ctor)


def install_fake_boxlite_launcher(
    monkeypatch: Any,  # pytest.MonkeyPatch — Any avoids importing pytest in a helpers module
    fake: FakeSandboxLauncher,
) -> None:
    """
    Substitute the fake for ``BoxliteSandboxLauncher`` at its public seam.

    The managed flow constructs ``BoxliteSandboxLauncher(endpoint=…,
    image=…, env=…)``; the shim records all three on the fake and hands
    the fake back, so production code runs unmodified against it.

    :param monkeypatch: The test's ``pytest.MonkeyPatch``.
    :param fake: The fake launcher to substitute.
    """
    import omnigent.onboarding.sandboxes.boxlite as boxlite_mod

    def _ctor(
        *,
        endpoint: str | None = None,
        image: str | None = None,
        env: list[str] | None = None,
        home_dir: str | None = None,
        registry: dict[str, object] | None = None,
        disk_size_gb: int | None = None,
        cpus: int | None = None,
        memory_mib: int | None = None,
    ) -> FakeSandboxLauncher:
        """Stand-in constructor recording the construction wiring."""
        fake.endpoint = endpoint
        fake.image = image
        fake.env = env
        fake.home_dir = home_dir
        fake.registry = registry
        fake.disk_size_gb = disk_size_gb
        fake.cpus = cpus
        fake.memory_mib = memory_mib
        return fake

    monkeypatch.setattr(boxlite_mod, "BoxliteSandboxLauncher", _ctor)


def install_fake_islo_launcher(
    monkeypatch: Any,  # pytest.MonkeyPatch — Any avoids importing pytest in a helpers module
    fake: FakeSandboxLauncher,
) -> None:
    """
    Substitute the fake for ``IsloSandboxLauncher`` at its public seam.

    The managed flow constructs ``IsloSandboxLauncher(image=…, env=…,
    base_url=…, gateway_profile=…, snapshot_name=…, workdir=…,
    vcpus=…, memory_mb=…, disk_gb=…, idle_pause_after_s=…)``; the shim
    records those constructor args on the fake and hands it back, so
    production code runs unmodified against it.

    :param monkeypatch: The test's ``pytest.MonkeyPatch``.
    :param fake: The fake launcher to substitute.
    """
    import omnigent.onboarding.sandboxes.islo as islo_mod

    def _ctor(
        *,
        image: str | None = None,
        env: list[str] | None = None,
        base_url: str | None = None,
        gateway_profile: str | None = None,
        snapshot_name: str | None = None,
        workdir: str | None = None,
        vcpus: int | None = None,
        memory_mb: int | None = None,
        disk_gb: int | None = None,
        idle_pause_after_s: int | None = None,
    ) -> FakeSandboxLauncher:
        """Stand-in constructor recording the construction wiring."""
        fake.image = image
        fake.env = env
        fake.base_url = base_url
        fake.gateway_profile = gateway_profile
        fake.snapshot_name = snapshot_name
        fake.workdir = workdir
        fake.vcpus = vcpus
        fake.memory_mb = memory_mb
        fake.disk_gb = disk_gb
        fake.idle_pause_after_s = idle_pause_after_s
        return fake

    monkeypatch.setattr(islo_mod, "IsloSandboxLauncher", _ctor)


def install_fake_microsandbox_launcher(
    monkeypatch: Any,  # Avoid importing pytest in a helpers module.
    fake: FakeSandboxLauncher,
) -> None:
    """
    Substitute the fake for ``MicrosandboxSandboxLauncher`` at its public seam.

    The managed flow constructs ``MicrosandboxSandboxLauncher(image=…,
    env=…, cpus=…, memory_mib=…, idle_timeout_s=…, network=…)``; the shim
    records those constructor args on the fake and hands it back, so
    production code runs unmodified against it.

    :param monkeypatch: The test's ``pytest.MonkeyPatch``.
    :param fake: The fake launcher to substitute.
    """
    import omnigent.onboarding.sandboxes.microsandbox as microsandbox_mod

    def _ctor(
        *,
        image: str | None = None,
        env: list[str] | None = None,
        cpus: int | None = None,
        memory_mib: int | None = None,
        idle_timeout_s: int | None = None,
        network: str | None = None,
        host_ports: list[int] | None = None,
    ) -> FakeSandboxLauncher:
        """Stand-in constructor recording the construction wiring."""
        fake.image = image
        fake.env = env
        fake.cpus = cpus
        fake.memory_mib = memory_mib
        fake.idle_timeout_s = idle_timeout_s
        fake.network = network
        fake.host_ports = host_ports
        return fake

    monkeypatch.setattr(microsandbox_mod, "MicrosandboxSandboxLauncher", _ctor)


def install_fake_e2b_launcher(
    monkeypatch: Any,  # pytest.MonkeyPatch — Any avoids importing pytest in a helpers module
    fake: FakeSandboxLauncher,
) -> None:
    """
    Substitute the fake for ``E2BSandboxLauncher`` at its public seam.

    The managed flow constructs ``E2BSandboxLauncher(template=…, env=…)``;
    the shim records the template name and env names on the fake and
    hands the fake back, so production code runs unmodified against it.

    :param monkeypatch: The test's ``pytest.MonkeyPatch``.
    :param fake: The fake launcher to substitute.
    """
    import omnigent.onboarding.sandboxes.e2b as e2b_mod

    def _ctor(*, template: str | None = None, env: list[str] | None = None) -> FakeSandboxLauncher:
        """Stand-in constructor recording the construction wiring."""
        fake.template = template
        fake.env = env
        # Report the e2b provider so managed-host teardown's provider match
        # (launcher.provider vs host.sandbox_provider) exercises the real path
        # instead of the FakeSandboxLauncher default ("modal").
        fake.provider = "e2b"  # type: ignore[misc]  # shadow the ClassVar per-instance
        return fake

    monkeypatch.setattr(e2b_mod, "E2BSandboxLauncher", _ctor)


def install_fake_openshell_launcher(
    monkeypatch: Any,  # pytest.MonkeyPatch — Any avoids importing pytest in a helpers module
    fake: FakeSandboxLauncher,
) -> None:
    """
    Substitute the fake for ``OpenShellSandboxLauncher`` at its public seam.

    The managed flow constructs ``OpenShellSandboxLauncher(image=…,
    env=…, cluster=…)``; the shim records those constructor args on the
    fake and hands it back, so production code runs unmodified against it.

    :param monkeypatch: The test's ``pytest.MonkeyPatch``.
    :param fake: The fake launcher to substitute.
    """
    import omnigent.onboarding.sandboxes.openshell as openshell_mod

    def _ctor(
        *,
        image: str | None = None,
        env: list[str] | None = None,
        cluster: str | None = None,
        workspace: str | None = None,
        providers: list[str] | None = None,
        node_selector: dict[str, str] | None = None,
        runtime_class: str | None = None,
    ) -> FakeSandboxLauncher:
        """Stand-in constructor recording the construction wiring."""
        fake.image = image
        fake.env = env
        fake.cluster = cluster
        fake.workspace = workspace
        fake.providers = providers
        fake.node_selector = node_selector
        fake.runtime_class = runtime_class
        return fake

    monkeypatch.setattr(openshell_mod, "OpenShellSandboxLauncher", _ctor)


def install_fake_kubernetes_launcher(
    monkeypatch: Any,  # pytest.MonkeyPatch — Any avoids importing pytest in a helpers module
    fake: FakeSandboxLauncher,
) -> None:
    """
    Substitute the fake for ``KubernetesSandboxLauncher`` at its public seam.

    The managed flow constructs ``KubernetesSandboxLauncher(image=…, env=…,
    namespace=…, secret_name=…, service_account=…, node_selector=…,
    kubeconfig=…, in_cluster=…, resources=…, pvc_mounts=…, secret_mounts=…,
    tolerations=…, pod_ready_timeout_s=…, runtime_class=…, home_size_limit=…)``;
    the shim records those constructor args on the
    fake and hands it back, so production code runs unmodified against it.

    :param monkeypatch: The test's ``pytest.MonkeyPatch``.
    :param fake: The fake launcher to substitute.
    """
    import omnigent.onboarding.sandboxes.kubernetes as kubernetes_mod

    def _ctor(
        *,
        image: str | None = None,
        env: list[str] | None = None,
        namespace: str | None = None,
        secret_name: str | None = None,
        service_account: str | None = None,
        node_selector: dict[str, str] | None = None,
        kubeconfig: str | None = None,
        in_cluster: bool | None = None,
        resources: dict[str, object] | None = None,
        pvc_mounts: list[dict[str, object]] | None = None,
        secret_mounts: list[dict[str, object]] | None = None,
        tolerations: list[dict[str, object]] | None = None,
        pod_ready_timeout_s: int | None = None,
        runtime_class: str | None = None,
        home_size_limit: str | None = None,
        agent_images: dict[str, str] | None = None,
        agent_service_accounts: dict[str, str] | None = None,
    ) -> FakeSandboxLauncher:
        """Stand-in constructor recording the construction wiring."""
        fake.image = image
        fake.env = env
        fake.namespace = namespace
        fake.secret_name = secret_name
        fake.service_account = service_account
        fake.node_selector = node_selector
        fake.kubeconfig = kubeconfig
        fake.in_cluster = in_cluster
        fake.resources = resources
        fake.pvc_mounts = pvc_mounts
        fake.secret_mounts = secret_mounts
        fake.tolerations = tolerations
        fake.pod_ready_timeout_s = pod_ready_timeout_s
        fake.runtime_class = runtime_class
        fake.home_size_limit = home_size_limit
        fake.agent_images = agent_images
        fake.agent_service_accounts = agent_service_accounts
        return fake

    monkeypatch.setattr(kubernetes_mod, "KubernetesSandboxLauncher", _ctor)


def install_fake_lambda_microvm_launcher(
    monkeypatch: Any,  # pytest.MonkeyPatch — Any avoids importing pytest in a helpers module
    fake: FakeSandboxLauncher,
) -> None:
    """
    Substitute the fake for ``LambdaMicroVMSandboxLauncher`` at its public seam.

    The managed flow constructs ``LambdaMicroVMSandboxLauncher(region=…,
    image_identifier=…, image_version=…, execution_role_arn=…, env=…,
    egress_network_connectors=…)``; the shim records those constructor args on
    the fake and hands it back, so production code runs unmodified against it.

    :param monkeypatch: The test's ``pytest.MonkeyPatch``.
    :param fake: The fake launcher to substitute.
    """
    import omnigent.onboarding.sandboxes.lambda_microvm as lambda_microvm_mod

    def _ctor(
        *,
        region: str | None = None,
        image_identifier: str | None = None,
        image_version: str | None = None,
        execution_role_arn: str | None = None,
        env: list[str] | None = None,
        egress_network_connectors: list[str] | None = None,
    ) -> FakeSandboxLauncher:
        """Stand-in constructor recording the construction wiring."""
        fake.region = region
        fake.image_identifier = image_identifier
        fake.image_version = image_version
        fake.execution_role_arn = execution_role_arn
        fake.env = env
        fake.egress_network_connectors = egress_network_connectors
        # Report the lambda_microvm provider so managed-host teardown's provider
        # match (launcher.provider vs host.sandbox_provider) exercises the real
        # path instead of the FakeSandboxLauncher default ("modal").
        fake.provider = "lambda_microvm"  # type: ignore[misc]  # shadow ClassVar per-instance
        return fake

    monkeypatch.setattr(lambda_microvm_mod, "LambdaMicroVMSandboxLauncher", _ctor)


async def wait_for_completion(
    client: httpx.AsyncClient,
    response_id: str,
) -> dict[str, Any]:
    """Poll ``/v1/responses/{response_id}`` until terminal.

    ~60s cap; sized for CI cold-start under managed Python + DBOS init.
    """
    for _ in range(600):
        resp = await client.get(f"/v1/responses/{response_id}")
        body = resp.json()
        if body["status"] in ("completed", "failed", "cancelled"):
            return body
        await asyncio.sleep(0.1)
    raise AssertionError(f"Response {response_id} did not reach terminal status")


class FakeRunnerWebSocket:
    """
    Minimal WebSocket object accepted by ``TunnelRegistry.register``.

    The runner registry only stores the object in tests that do not
    actually exchange tunnel frames.
    """

    async def send_text(self, data: str) -> None:
        """
        Accept a text frame.

        :param data: Encoded tunnel frame.
        :returns: None.
        """
        del data

    async def receive_text(self) -> str:
        """
        Return an empty frame.

        :returns: Empty string.
        """
        return ""


def register_test_runner(
    app: FastAPI,
    runner_id: str,
    *,
    harnesses: list[str] | None = None,
    owner: str | None = None,
    capabilities: list[str] | None = None,
) -> None:
    """
    Register a runner in the app's live tunnel registry.

    :param app: FastAPI app built by the shared server fixture.
    :param runner_id: Runner id to register, e.g.
        ``"runner_alpha"``.
    :param harnesses: Harnesses advertised in the runner hello
        frame, e.g. ``["codex"]``. ``None`` advertises
        ``["default"]``.
    :param owner: Authenticated user who owns this runner, e.g.
        ``"alice@example.com"``. ``None`` for single-user mode.
    :param capabilities: Optional capabilities advertised in the hello frame.
    :returns: None.
    """
    app.state.tunnel_registry.register(
        runner_id,
        FakeRunnerWebSocket(),
        HelloFrame(
            runner_version="0.1.0-test",
            frame_protocol_version=1,
            harnesses=harnesses or ["default"],
            envs=["os_sandbox"],
            capabilities=capabilities or [],
        ),
        owner=owner,
    )


def build_agent_bundle(
    name: str,
    description: str | None = None,
    sub_agents: list[dict[str, Any]] | None = None,
    max_iterations: int | None = None,
    executor: dict[str, Any] | None = None,
    skills: list[dict[str, str]] | None = None,
    guardrails: dict[str, Any] | None = None,
    terminals: dict[str, Any] | None = None,
    include_llm: bool = True,
    tool_groups: dict[str, bool] | None = None,
    os_env: dict[str, Any] | None = None,
) -> bytes:
    """
    Build a minimal valid agent bundle (tar.gz) for testing.

    The bundle contains a single config.yaml with the given spec
    fields. When ``sub_agents`` is provided, each entry is added as
    ``agents/<dir>/config.yaml`` and the parent's
    ``tools.agents`` list is populated.

    :param name: Agent name, e.g. ``"test-agent"``.
    :param description: Optional description.
    :param sub_agents: Optional list of sub-agent config dicts.
        Each must have at least a ``"name"`` key, e.g.
        ``[{"name": "researcher", "description": "..."}]``. An optional
        ``"skills"`` list, shaped like ``skills``, is bundled under the
        sub-agent's directory.
    :param max_iterations: Optional override for
        ``executor.max_iterations`` — useful for tests that want
        to force an ``incomplete`` terminal state after a known
        number of LLM turns. ``None`` uses the spec default.
    :param executor: Optional executor block to write verbatim,
        e.g. ``{"type": "omnigent", "config": {"harness":
        "codex"}}``. ``None`` uses the default in-process LLM
        executor.
    :param skills: Optional bundled skills. Each dict must include
        ``"name"``, ``"description"``, and ``"content"``, e.g.
        ``{"name": "triage", "description": "Triage issues",
        "content": "Ask one question."}``. An optional ``"dir"`` names
        the skill directory when it differs from ``"name"``.
    :param guardrails: Optional ``guardrails:`` block written verbatim
        into the spec, e.g. ``{"policies": {"cost_guard": {"type":
        "function", "function": {"path": "...cost_budget",
        "arguments": {"max_cost_usd": 1.0}}}}}``. ``None`` omits it.
    :param terminals: Optional ``terminals:`` block written verbatim
        into the spec, e.g. ``{"shell": {"command": "bash"}}``.
        ``None`` omits it (the agent has no terminal access).
    :param os_env: Optional explicit OS environment for the root agent.
    :param include_llm: Whether to include the default ``llm:`` block.
        Set ``False`` for model-less harness tests.
    :param tool_groups: Optional ``tool_groups:`` block written verbatim,
        e.g. ``{"user_inbox": True}``. ``None`` omits it.
    :returns: A gzipped tar archive containing the generated
        ``config.yaml`` plus optional sub-agent and skill files.
    """
    # Any: YAML config values are heterogeneous (str, int, etc.)
    config: dict[str, Any] = {
        "spec_version": 1,
        "name": name,
    }
    if include_llm:
        # LLM config is required for the real workflow to execute.
        # The model value must match the agent name used by tests.
        config["llm"] = {
            "model": name,
            # api_key is required by spec validation; the workflow
            # uses the mock LLM client so it's never actually sent.
            "connection": {"api_key": "test-key"},
        }
    if description is not None:
        config["description"] = description
    if guardrails is not None:
        config["guardrails"] = guardrails
    if os_env is not None:
        config["os_env"] = os_env
    if terminals is not None:
        config["terminals"] = terminals
    if tool_groups is not None:
        config["tool_groups"] = tool_groups
    if executor is not None:
        config["executor"] = dict(executor)
        config["executor"].setdefault("config", {}).setdefault("harness", "claude-sdk")
        if max_iterations is not None:
            config["executor"]["max_iterations"] = max_iterations
    elif max_iterations is not None:
        config["executor"] = {
            "max_iterations": max_iterations,
            "config": {"harness": "claude-sdk"},
        }
    else:
        config["executor"] = {"config": {"harness": "claude-sdk"}}
    if sub_agents:
        config["tools"] = {
            "agents": [sa["name"] for sa in sub_agents],
        }
    # sort_keys=False: write the config in the order built above so
    # order-sensitive projections (e.g. the AgentObject ``terminals``
    # list, which mirrors the spec's declaration order) see the same
    # order the test declared, not an alphabetized rewrite.
    config_bytes = yaml.dump(config, sort_keys=False).encode()

    buf = io.BytesIO()
    with tarfile.open(fileobj=buf, mode="w:gz") as tf:
        info = tarfile.TarInfo(name="config.yaml")
        info.size = len(config_bytes)
        tf.addfile(info, io.BytesIO(config_bytes))
        # Add sub-agent config files
        for sa in sub_agents or []:
            sa_config: dict[str, Any] = {
                "spec_version": 1,
                "name": sa["name"],
                "llm": {
                    "model": sa["name"],
                    "connection": {"api_key": "test-key"},
                },
                # A ``config.yaml`` sub-agent goes through the strict
                # spec_version:1 parser, which requires an explicit
                # harness for an omnigent executor. Default to the same
                # harness the parent uses; callers may override via
                # ``sa["executor"]``.
                "executor": sa.get("executor", {"config": {"harness": "claude-sdk"}}),
            }
            for key in ("os_env", "terminals"):
                if key in sa:
                    sa_config[key] = sa[key]
            if "description" in sa:
                sa_config["description"] = sa["description"]
            sa_bytes = yaml.dump(sa_config).encode()
            sa_info = tarfile.TarInfo(
                name=f"agents/{sa['name']}/config.yaml",
            )
            sa_info.size = len(sa_bytes)
            tf.addfile(sa_info, io.BytesIO(sa_bytes))
        bundled_skills = [("", skill) for skill in skills or []] + [
            (f"agents/{sa['name']}/", skill)
            for sa in sub_agents or []
            for skill in sa.get("skills", [])
        ]
        for prefix, skill in bundled_skills:
            skill_doc = (
                "---\n"
                + yaml.dump(
                    {
                        "name": skill["name"],
                        "description": skill["description"],
                    },
                    sort_keys=False,
                )
                + "---\n\n"
                + skill["content"]
            )
            skill_bytes = skill_doc.encode()
            skill_info = tarfile.TarInfo(
                name=f"{prefix}skills/{skill.get('dir', skill['name'])}/SKILL.md",
            )
            skill_info.size = len(skill_bytes)
            tf.addfile(skill_info, io.BytesIO(skill_bytes))
    return buf.getvalue()


async def create_test_agent(
    client: httpx.AsyncClient,
    name: str = "test-agent",
    description: str | None = None,
    max_iterations: int | None = None,
    executor: dict[str, Any] | None = None,
    skills: list[dict[str, str]] | None = None,
    user: str | None = None,
    guardrails: dict[str, Any] | None = None,
    terminals: dict[str, Any] | None = None,
    include_llm: bool = True,
    sub_agents: list[dict[str, Any]] | None = None,
) -> dict[str, Any]:
    """
    Create an agent via multipart session create and return the agent JSON.

    Uses ``POST /v1/sessions`` (multipart) to upload the bundle and
    create a session in one step, then fetches the agent metadata via
    ``GET /v1/sessions/{session_id}/agent``.

    :param client: Test HTTP client.
    :param name: Agent name to write into the bundle, e.g.
        ``"test-agent"``.
    :param description: Optional agent description.
    :param max_iterations: Optional executor iteration cap.
    :param executor: Optional executor block to write verbatim,
        e.g. ``{"type": "omnigent", "config": {"harness":
        "codex"}}``.
    :param skills: Optional bundled skills. Each dict must include
        ``"name"``, ``"description"``, and ``"content"``.
    :param user: Optional user identity for ``X-Forwarded-Email``
        header. When set, the owning session is created as this
        user so subsequent sessions referencing the agent pass
        session-scoped access checks.
    :param guardrails: Optional ``guardrails:`` block for the agent
        spec (e.g. a ``cost_budget`` policy). Passed verbatim to
        :func:`build_agent_bundle`. ``None`` omits guardrails.
    :param terminals: Optional ``terminals:`` block written verbatim
        into the agent spec.
    :param include_llm: Whether to include the default ``llm:`` block.
        Set ``False`` for model-less harness tests.
    :param sub_agents: Optional sub-agent config dicts declared in the
        bundle, each with at least a ``"name"`` key, e.g.
        ``[{"name": "worker"}]``. Required for tests that create a child
        session with a ``sub_agent_name`` — the create route rejects an
        undeclared name.
    :returns: Parsed agent response body from the session agent
        endpoint, with an extra ``_session_id`` key for the owning
        session.
    """
    bundle = build_agent_bundle(
        name=name,
        description=description,
        max_iterations=max_iterations,
        executor=executor,
        skills=skills,
        guardrails=guardrails,
        terminals=terminals,
        include_llm=include_llm,
        sub_agents=sub_agents,
    )
    metadata: dict[str, Any] = {}
    headers: dict[str, str] = {}
    if user is not None:
        headers["X-Forwarded-Email"] = user
    resp = await client.post(
        "/v1/sessions",
        data={"metadata": json.dumps(metadata)},
        files={"bundle": ("agent.tar.gz", bundle, "application/gzip")},
        headers=headers,
    )
    assert resp.status_code == 201, f"create_test_agent session create failed: {resp.text}"
    session_id = resp.json()["session_id"]
    agent_resp = await client.get(f"/v1/sessions/{session_id}/agent", headers=headers)
    assert agent_resp.status_code == 200, (
        f"create_test_agent agent lookup failed: {agent_resp.text}"
    )
    agent_data = agent_resp.json()
    # Include the owning session_id so callers can reference it
    # when creating additional sessions with this agent.
    agent_data["_session_id"] = session_id
    return agent_data


async def create_test_session(
    client: httpx.AsyncClient,
    name: str = "test-agent",
    description: str | None = None,
    title: str | None = None,
    labels: dict[str, str] | None = None,
    max_iterations: int | None = None,
    executor: dict[str, Any] | None = None,
    skills: list[dict[str, str]] | None = None,
    bundle: bytes | None = None,
) -> dict[str, Any]:
    """
    Create a session via multipart ``POST /v1/sessions``.

    The Alpha runner-state create endpoint derives the agent from the
    uploaded bundle; request metadata carries only session fields.
    This helper returns the hydrated session snapshot so tests can
    assert on the durable agent/session linkage.

    :param client: Test HTTP client.
    :param name: Agent name to write into the uploaded bundle, e.g.
        ``"test-agent"``.
    :param description: Optional agent description.
    :param title: Optional session title, e.g. ``"debug run"``.
    :param labels: Optional initial labels, e.g.
        ``{"env": "test"}``.
    :param max_iterations: Optional executor iteration cap.
    :param executor: Optional executor block to write verbatim,
        e.g. ``{"type": "omnigent", "config": {"harness":
        "codex"}}``.
    :param skills: Optional bundled skills. Each dict must include
        ``"name"``, ``"description"``, and ``"content"``.
    :param bundle: Optional caller-authored bundle instead of the default fixture.
    :returns: Parsed ``GET /v1/sessions/{id}`` snapshot.
    """
    metadata: dict[str, Any] = {}
    if title is not None:
        metadata["title"] = title
    if labels is not None:
        metadata["labels"] = labels
    bundle = (
        bundle
        if bundle is not None
        else build_agent_bundle(
            name=name,
            description=description,
            max_iterations=max_iterations,
            executor=executor,
            skills=skills,
        )
    )
    resp = await client.post(
        "/v1/sessions",
        data={"metadata": json.dumps(metadata)},
        files={"bundle": ("agent.tar.gz", bundle, "application/gzip")},
    )
    assert resp.status_code == 201, f"create_test_session failed: {resp.text}"
    session_id = resp.json()["session_id"]
    snapshot = await client.get(f"/v1/sessions/{session_id}")
    assert snapshot.status_code == 200, f"session snapshot failed: {snapshot.text}"
    return snapshot.json()


class CapturingRunnerClient:
    """
    Real stub for the in-process runner client used by popup-forward tests.

    Records every control event the Omnigent server POSTs to the runner's
    ``/events`` and signals when a ``cost_approval_popup`` arrives. A real
    class (not MagicMock) so an unexpected call shape fails loud rather than
    silently returning a mock. Install it as the global runner client with
    ``monkeypatch.setattr("omnigent.runtime._globals._runner_client", c)``;
    the server's forward falls back to it when no runner is bound.

    :param posted: Accumulated ``{"url", "json"}`` records of each POST.
    :param popup_seen: Set once a ``cost_approval_popup`` event is posted.
    """

    def __init__(self) -> None:
        self.posted: list[dict[str, Any]] = []
        self.popup_seen = asyncio.Event()

    async def post(
        self,
        url: str,
        json: dict[str, Any] | None = None,
        timeout: float | None = None,
    ) -> httpx.Response:
        """
        Record a forwarded control event and ack it 202 like the runner.

        :param url: Runner path, e.g. ``"/v1/sessions/conv_x/events"``.
        :param json: The forwarded event body, e.g.
            ``{"type": "cost_approval_popup", "elicitation_id": "..."}``.
        :param timeout: Ignored; present to match the real client call.
        :returns: A 202 response so the forward's status check passes.
        """
        body = json or {}
        self.posted.append({"url": url, "json": body})
        if body.get("type") == "cost_approval_popup":
            self.popup_seen.set()
        return httpx.Response(202, request=httpx.Request("POST", f"http://runner{url}"))


# ── Routing stubs ───────────────────────────────────────────────────
#
# Shared by the routing suites (unit, endpoint, integration) so the
# router double has one definition instead of one per file.


class FakeRoutingClient:
    """Routing-client double: canned verdict, recorded offers, optional error.

    :param result: The verdict :meth:`route` returns, or ``None`` for a
        no-decision (router declined).
    :param error: Raised from :meth:`route` instead of returning, to
        exercise the fail-open paths.
    :param last_error: Seeds the protocol's ``last_error`` reason field.
    :ivar calls: ``(message, offered_models)`` per :meth:`route` call.
    :ivar offered: The ``available_models`` mapping per call.
    """

    def __init__(
        self,
        result: RoutingResult | None = None,
        *,
        error: Exception | None = None,
        last_error: str | None = None,
    ) -> None:
        self._result = result
        self._error = error
        self.last_error = last_error
        self.calls: list[tuple[str, dict[str, list[str]]]] = []
        self.offered: list[dict[str, list[str]]] = []

    async def route(
        self, message: str, available_models: dict[str, list[str]]
    ) -> RoutingResult | None:
        """Record the offer and return the canned verdict (or raise)."""
        offer = dict(available_models)
        self.calls.append((message, offer))
        self.offered.append(offer)
        if self._error is not None:
            raise self._error
        return self._result


@dataclass
class FakeCaps:
    """Caps double carrying only what the routing code reads off it.

    ``routing_backends`` left ``None`` makes the routing seam derive the pair
    from ``routing_client``, which classifies any non-``ExternalRoutingClient``
    as the built-in judge — the shape most tests want.
    """

    routing_client: Any = None  # type: ignore[explicit-any]
    routing_backends: Any = None  # type: ignore[explicit-any]
    routing_settings: Any = field(default_factory=RoutingSettings)  # type: ignore[explicit-any]


def echo_runner_client() -> httpx.AsyncClient:
    """A runner client that acks every forwarded turn 202, like the runner."""

    def _handler(request: httpx.Request) -> httpx.Response:
        del request
        return httpx.Response(202, json={"queued": True})

    return httpx.AsyncClient(
        base_url="http://runner.test",
        transport=httpx.MockTransport(_handler),
    )


def websocket_scope(path: str) -> dict[str, object]:
    """Build a minimal ASGI WebSocket scope for the host tunnel."""
    return {
        "type": "websocket",
        "asgi": {"version": "3.0"},
        "scheme": "ws",
        "path": path,
        "raw_path": path.encode("ascii"),
        "query_string": b"",
        "headers": [],
        "client": ("127.0.0.1", 50000),
        "server": ("testserver", 80),
        "subprotocols": [],
    }


async def create_session_for_agent(client: httpx.AsyncClient, agent_id: str) -> str:
    """
    Create a session bound to an agent.

    :param client: Test HTTP client.
    :param agent_id: Agent to bind.
    :returns: New session id.
    """
    resp = await client.post("/v1/sessions", json={"agent_id": agent_id})
    assert resp.status_code == 201, f"create failed: {resp.status_code} {resp.text}"
    return resp.json()["id"]


def policy_tool_call_request(
    tool_name: str = "Bash",
    arguments: dict[str, Any] | None = None,
) -> dict[str, Any]:
    """
    Build a ``PHASE_TOOL_CALL`` policy-evaluate request.

    :param tool_name: Tool name, e.g. ``"Bash"``.
    :param arguments: Tool arguments dict.
    :returns: JSON body for ``POST /v1/sessions/{id}/policies/evaluate``.
    """
    return {
        "event": {
            "type": "PHASE_TOOL_CALL",
            "target": "",
            "data": {
                "name": tool_name,
                "arguments": arguments or {},
            },
            "context": {},
        },
    }


async def sent_to_host(
    conn: HostConnection,
    request: asyncio.Task[httpx.Response],
    *,
    timeout: float | None = None,
) -> HostFrame:
    """Wait for the frame a host route sends while ``request`` is in flight.

    A host route looks up the host's owner in a worker thread before it sends,
    and on a loaded test machine that can take seconds. So this waits for the
    frame for as long as it takes, up to ``timeout`` (default ``budget(30)``,
    scaled by ``OMNIGENT_TEST_TIMEOUT_SCALE``). If the request ends first, the
    route answered without asking the host, and the assertion says what it
    answered.
    """
    if timeout is None:
        timeout = budget(30.0)
    sent = asyncio.ensure_future(conn.outbound_queue.get())
    try:
        await asyncio.wait({sent, request}, timeout=timeout, return_when=asyncio.FIRST_COMPLETED)
    finally:
        if not sent.done():
            sent.cancel()
    if sent.done() and not sent.cancelled():
        frame = sent.result()
        assert frame is not None, "the host's connection closed instead of sending"
        return decode_host_frame(frame.data)
    if request.done():
        response = request.result()
        raise AssertionError(
            f"the route answered {response.status_code} without asking the host: {response.text}"
        )
    raise AssertionError(f"the route didn't ask the host within {timeout:g}s")


@dataclass
class RecordingRunner:
    """The one runner every server runner lookup returns, and what it was asked."""

    client: httpx.AsyncClient
    # Each request the server sent it, as ``(method, path)``.
    requests: list[tuple[str, str]] = field(default_factory=list)
    # Each lookup, as ``(session_id, routed runner_id, for_control)``.
    lookups: list[tuple[str, str | None, bool]] = field(default_factory=list)


def install_recording_runner(
    monkeypatch: Any,  # pytest.MonkeyPatch — Any avoids importing pytest in a helpers module
    answer: Callable[[httpx.Request], Awaitable[httpx.Response]] | None = None,
) -> RecordingRunner:
    """Route the server's runner lookups to one client that records each call.

    :param monkeypatch: The test's ``pytest.MonkeyPatch``.
    :param answer: Builds the response to each recorded request. By default the
        runner queues it with a 202.
    :returns: The runner. The test closes its ``client``.
    """

    async def respond(request: httpx.Request) -> httpx.Response:
        runner.requests.append((request.method, request.url.path))
        if answer is not None:
            return await answer(request)
        return httpx.Response(202, json={"queued": True})

    runner = RecordingRunner(
        httpx.AsyncClient(transport=httpx.MockTransport(respond), base_url="http://runner")
    )

    async def get_runner_client(
        session_id: str,
        *_: Any,
        conversation: Any = None,
        for_control: bool = False,
        **__: Any,
    ) -> httpx.AsyncClient:
        runner.lookups.append((session_id, getattr(conversation, "runner_id", None), for_control))
        return runner.client

    monkeypatch.setattr("omnigent.server.routes.sessions._get_runner_client", get_runner_client)
    return runner


def record_calling_threads(
    monkeypatch: pytest.MonkeyPatch,
    target: object,
    *method_names: str,
) -> list[int]:
    """Wrap instance methods so every call records the thread it runs on.

    Lets a test assert that a store or artifact call made from an async handler ran
    off the event loop thread, e.g. ``assert loop_thread not in recorded``.

    :param monkeypatch: Pytest fixture that restores the original methods after the test.
    :param target: The store instance whose methods are wrapped.
    :param method_names: Names of the methods to record, e.g. ``"list"``.
    :returns: The list the wrappers append thread identifiers to, in call order.
    """
    calling_threads: list[int] = []
    for method_name in method_names:
        real_method = getattr(target, method_name)

        def recording(*args: Any, _real: Callable[..., Any] = real_method, **kwargs: Any) -> Any:
            calling_threads.append(threading.get_ident())
            return _real(*args, **kwargs)

        monkeypatch.setattr(target, method_name, recording)
    return calling_threads


class RecordingObserver:
    """A server activity observer that records every log it's handed."""

    def __init__(self) -> None:
        self.logs: list[ActivityLog] = []

    def handle(self, activity: ActivityLog) -> None:
        self.logs.append(activity)

    def named(self, name: str) -> list[ActivityLog]:
        """The recorded logs of the operation *name*, in the order they were logged."""
        return [r for r in self.logs if r.name == name]


def observe_activity(observer: RecordingObserver | None = None) -> RecordingObserver:
    """Install *observer*, or a new one, to record the server's activity logs.

    ``create_app`` installs the observer it was passed, so call this once the app is built.
    """
    observer = observer if observer is not None else RecordingObserver()
    install_server_activity_observer(observer)
    return observer
