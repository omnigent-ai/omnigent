"""Tests for :mod:`omnigent.onboarding.sandboxes.daytona`."""

from __future__ import annotations

import dataclasses
import inspect
import os
import re
import sys
import types
from collections.abc import Callable, Iterator, Sequence
from dataclasses import dataclass, field
from pathlib import Path

import click
import pytest

from omnigent.harnesses.opencode_native.app_server import filtered_server_env
from omnigent.host.connect import _build_runner_env
from omnigent.onboarding.sandboxes.base import (
    DEFAULT_HOST_IMAGE,
    SandboxCapabilityError,
    SandboxGoneError,
)
from omnigent.onboarding.sandboxes.daytona import (
    HOST_IMAGE_ENV_VAR,
    OUTBOUND_PROXY_CREDENTIALS_SECRET_ENV_VAR,
    OUTBOUND_PROXY_URL_ENV_VAR,
    SANDBOX_ENV_PASSTHROUGH_ENV_VAR,
    DaytonaSandboxLauncher,
    registered_image_name,
)

# ── Fake Daytona SDK ────────────────────────────────────────
#
# The Daytona SDK is an optional dependency the test environment may
# not install, and real Sandbox objects only exist server-side anyway —
# so these are hand-rolled stub classes (never MagicMock: the
# launcher's attribute access must hit explicitly defined recorders,
# not silently succeed). The fake modules are injected via sys.modules so
# the launcher's function-local `import daytona` / `from daytona import v2`
# resolve to them.

_DISABLED = -1
_PROXY_PASSTHROUGH = (
    "HTTP_PROXY,HTTPS_PROXY,NO_PROXY,http_proxy,https_proxy,no_proxy,"
    "SSL_CERT_FILE,NODE_EXTRA_CA_CERTS,REQUESTS_CA_BUNDLE,CURL_CA_BUNDLE,GIT_SSL_CAINFO"
)


class _FakeDaytonaError(Exception):
    """Stands in for ``daytona.v2.DaytonaError`` (the SDK error base)."""


class _FakeNotFoundError(_FakeDaytonaError):
    """Stands in for ``daytona.v2.NotFoundError``."""


class _FakeConflictError(_FakeDaytonaError):
    """Stands in for ``daytona.v2.ConflictError``."""


class _FakeRequestTimeoutError(_FakeDaytonaError):
    """Stands in for ``daytona.v2.RequestTimeoutError``, raised when a wait runs out."""


class _FakeTerminalStateError(_FakeConflictError):
    """Stands in for ``daytona.v2.SandboxTerminalStateError``."""

    def __init__(
        self,
        sandbox_id: str,
        state: str,
        *,
        reason: str | None = None,
        operation: str | None = None,
    ) -> None:
        super().__init__(
            f"{operation} did not complete: sandbox {sandbox_id} is {state}"
            if operation
            else f"sandbox {sandbox_id} reached terminal state {state}"
        )
        self.sandbox_id = sandbox_id
        self.state = state
        self.reason = reason
        self.operation = operation


class _FakeQueueTimeoutError(_FakeTerminalStateError):
    """Stands in for ``daytona.v2.QueueTimeoutError``."""


@dataclass
class _FakeResources:
    """Stands in for ``daytona.v2.Resources``."""

    cpu: float | None = None
    memory_mib: int | None = None
    disk_mib: int | None = None


@dataclass
class _ProcessResult:
    """Canned stand-in for ``daytona.v2.ProcessResult``."""

    exit_code: int | None
    stdout: str = ""
    stderr: str = ""
    output: str = ""
    reason: str = "exited"


@dataclass
class _WaitResult:
    """Canned stand-in for ``daytona.v2.WaitResult``."""

    exit_code: int | None
    reason: str = "exited"


@dataclass
class _KillCall:
    """One recorded ``ProcessHandle.kill`` invocation."""

    signal: str
    escalate_after: float | None


class _FakeProcessHandle:
    """Recording stand-in for a PTY's ``ProcessHandle``."""

    def __init__(self, result: _WaitResult) -> None:
        self.result = result
        self.kills: list[_KillCall] = []

    def wait(self) -> _WaitResult:
        """Return the canned outcome."""
        return self.result

    def kill(self, *, signal: str = "TERM", escalate_after: float | None = None) -> None:
        """Record the signal."""
        self.kills.append(_KillCall(signal, escalate_after))


class _FakePtyConnection:
    """
    Recording stand-in for ``daytona.v2.PtyConnection``.

    :param chunks: Output chunks iteration yields.
    :param handle: The started PTY's process handle.
    :param read_raises: Exception raised after the chunks (models Ctrl-C or
        a dropped connection), or ``None`` when the terminal closes normally.
    """

    def __init__(
        self,
        chunks: list[bytes],
        handle: _FakeProcessHandle,
        read_raises: BaseException | None = None,
    ) -> None:
        self._chunks = chunks
        self.handle = handle
        self._read_raises = read_raises
        self.close_calls = 0

    def __iter__(self) -> Iterator[bytes]:
        yield from self._chunks
        if self._read_raises is not None:
            raise self._read_raises

    def close(self) -> None:
        """Record the disconnect."""
        self.close_calls += 1


@dataclass
class _PtyAttachCall:
    """One recorded ``pty.attach`` invocation."""

    command: str
    name: str
    keep_logs: str


class _FakePty:
    """Recorder for the sandbox ``pty`` namespace."""

    def __init__(self) -> None:
        self.attach_calls: list[_PtyAttachCall] = []
        self.connection = _FakePtyConnection([], _FakeProcessHandle(_WaitResult(exit_code=0)))
        self.attach_raises: Exception | None = None

    def attach(self, command: str, *, name: str, keep_logs: str) -> _FakePtyConnection:
        """Record the PTY start and hand back the configured connection."""
        if self.attach_raises is not None:
            raise self.attach_raises
        self.attach_calls.append(_PtyAttachCall(command, name, keep_logs))
        return self.connection


class _FakeProcess:
    """
    Recorder for the sandbox ``process`` namespace.

    :param is_running: Reports whether the sandbox is started; Daytona
        refuses process calls otherwise.
    """

    def __init__(self, is_running: Callable[[], bool]) -> None:
        self._is_running = is_running
        self.run_calls: list[str] = []
        # Results handed back by successive run() calls, in order; an empty
        # queue yields a default success.
        self.run_queue: list[_ProcessResult] = []
        self.run_raises: Exception | None = None

    def run(self, command: str) -> _ProcessResult:
        """Record the call and pop the next canned result."""
        if not self._is_running():
            raise _FakeDaytonaError("SANDBOX_NOT_RUNNING: sandbox not running")
        self.run_calls.append(command)
        if self.run_raises is not None:
            raise self.run_raises
        return self.run_queue.pop(0) if self.run_queue else _ProcessResult(exit_code=0)


@dataclass
class _UploadCall:
    """One recorded ``fs.upload_file`` invocation."""

    src: str
    dst: str


class _FakeFileSystem:
    """Recorder for the sandbox ``fs`` namespace."""

    def __init__(self) -> None:
        self.uploads: list[_UploadCall] = []
        self.upload_raises: Exception | None = None

    def upload_file(self, src: str, dst: str) -> None:
        """Record the transfer."""
        if self.upload_raises is not None:
            raise self.upload_raises
        self.uploads.append(_UploadCall(src=src, dst=dst))


@dataclass
class _LifecyclePolicy:
    """Stands in for ``daytona.v2.SandboxLifecycle``: the stop and idle timer lengths."""

    timeout_seconds: int | None
    idle_expiry_seconds: int | None = None


@dataclass
class _WaitCall:
    """One recorded ``Sandbox.wait`` invocation."""

    until: str | tuple[str, ...]
    timeout: float


@dataclass
class _StartCall:
    """One recorded ``Sandbox.start`` invocation."""

    timeout: float
    queue_timeout_seconds: int | None


# Daytona gives up a queued start before the client stops waiting for it.
_START = _StartCall(timeout=900.0, queue_timeout_seconds=600)


class _FakeSandbox:
    """
    Recording stand-in for a Daytona v2 ``Sandbox`` handle.

    :param sandbox_id: The sandbox id, e.g. ``"sbx-1"``.
    :param state: The sandbox's last observed state.
    """

    def __init__(self, sandbox_id: str, state: str = "started") -> None:
        self.id = sandbox_id
        self.state = state
        self.error: str | None = None
        # A start Daytona accepted that has not run the sandbox yet. The state
        # still reads as stopped while it waits for capacity.
        self.start_pending = False
        self.last_error: str | None = None
        # What successive reads show of a pending start, front-first: "pending",
        # "cancelled", "QUEUE_TIMEOUT" or "502" (the read fails). Empty lets the
        # next wait see it run.
        self.pending_reads: list[str] = []
        self.wait_timeout_error: type[Exception] = _FakeRequestTimeoutError
        self.read_error: type[Exception] = _FakeDaytonaError
        self.start_raises: Exception | None = None
        self.process = _FakeProcess(lambda: self.state == "started")
        self.fs = _FakeFileSystem()
        self.pty = _FakePty()
        # States successive transitions settle in, front-first; empty settles
        # each transition in its target.
        self.settle_states: list[str] = []
        self.waits: list[_WaitCall] = []
        self.start_calls: list[_StartCall] = []
        self.stop_calls: list[float] = []
        self.lifecycle_policy: _LifecyclePolicy | None = None
        self.lifecycle_updates: list[int] = []
        self.idle_resets = 0
        self.lifecycle_raises: Exception | None = None

    def _settle(self, target: str) -> None:
        """Take the next scripted state, raising as the SDK does on terminal states."""
        self.state = self.settle_states.pop(0) if self.settle_states else target
        if self.state in {"destroyed", "error"}:
            raise _FakeTerminalStateError(self.id, self.state)

    def wait(self, *, until: str | Sequence[str], timeout: float) -> _FakeSandbox:
        """Record the wait and settle in its (first) target state."""
        recorded = until if isinstance(until, str) else tuple(until)
        self.waits.append(_WaitCall(recorded, timeout))
        if self.pending_reads:
            raise self.wait_timeout_error("sandbox failed to reach the requested state")
        self.start_pending = False
        self._settle(until if isinstance(until, str) else until[0])
        return self

    def refresh_data(self) -> None:
        """Show the next scripted read of a pending start."""
        read = self.pending_reads.pop(0)
        if read == "502":
            raise self.read_error("bad gateway")
        self.start_pending = read == "pending"
        if read == "QUEUE_TIMEOUT":
            self.last_error = read

    def start(self, *, timeout: float = 60, queue_timeout_seconds: int | None = None) -> None:
        """Record the start and settle it."""
        self.start_calls.append(_StartCall(timeout, queue_timeout_seconds))
        if self.start_raises is not None:
            raise self.start_raises
        self._settle("started")

    def stop(self, *, timeout: float = 60) -> None:
        """Record the stop, which also cancels a pending start, and settle it."""
        self.stop_calls.append(timeout)
        self.start_pending = False
        self._settle("stopped")

    def update_lifecycle_policy(
        self, *, timeout_seconds: int, idle_expiry_seconds: int | None = None
    ) -> None:
        """Record the re-anchored lifetime timeout."""
        if self.lifecycle_raises is not None:
            raise self.lifecycle_raises
        self.lifecycle_updates.append(timeout_seconds)
        idle = self.lifecycle_policy.idle_expiry_seconds if self.lifecycle_policy else None
        self.lifecycle_policy = _LifecyclePolicy(
            timeout_seconds, idle if idle_expiry_seconds is None else idle_expiry_seconds
        )

    def reset_idle_timer(self) -> None:
        """Record the idle-clock reset."""
        self.idle_resets += 1


@dataclass
class _PullCall:
    """One recorded ``images.pull`` invocation."""

    image: str
    name: str
    region: str | None
    timeout: float


@dataclass
class _CreateCall:
    """One recorded ``Daytona.create`` invocation: the image and its options."""

    image: str
    options: dict[str, object]


@dataclass
class _FakeDaytonaState:
    """
    Shared recorder the fake module writes into.

    :param create_calls: Every ``Daytona.create`` invocation.
    :param pull_calls: Every ``images.pull`` invocation.
    :param sandboxes: Live sandboxes by id (``get`` resolves here;
        absent ids raise the fake not-found error).
    :param deleted: Ids passed to ``Daytona.delete``.
    :param client_count: How many ``Daytona()`` clients were built —
        the launcher must build exactly one and reuse it.
    :param created_state: State a created sandbox reports when create returns.
    :param create_raises: Exception ``create`` raises instead of
        provisioning, or ``None`` for normal creation.
    :param get_raises: Exception ``get`` raises instead of resolving a
        sandbox, or ``None`` for normal lookup.
    :param delete_raises: Exceptions successive ``delete`` calls raise
        before succeeding (popped front-first).
    :param v2: The ``daytona.v2`` module the launcher sees, whose errors
        capacity tests raise.
    """

    create_calls: list[_CreateCall] = field(default_factory=list)
    pull_calls: list[_PullCall] = field(default_factory=list)
    sandboxes: dict[str, _FakeSandbox] = field(default_factory=dict)
    deleted: list[str] = field(default_factory=list)
    client_count: int = 0
    created_state: str = "started"
    create_raises: Exception | None = None
    get_raises: Exception | None = None
    delete_raises: list[Exception] = field(default_factory=list)
    v2: types.ModuleType = field(default_factory=lambda: types.ModuleType("daytona.v2"))


def _install_fake_daytona(
    monkeypatch: pytest.MonkeyPatch, sdk_v2: types.ModuleType | None = None
) -> _FakeDaytonaState:
    """
    Inject fake ``daytona`` and ``daytona.v2`` modules into ``sys.modules``
    and return their recorder state.

    :param monkeypatch: pytest monkeypatch (restores sys.modules after
        the test).
    :param sdk_v2: The installed SDK's ``daytona.v2``, to use its own types
        with the fake client, or ``None`` for the fake types.
    :returns: The state object the fake records into.
    """
    state = _FakeDaytonaState()

    class _Images:
        """Fake ``Daytona().v2.images`` service."""

        def pull(self, image: str, *, name: str, region: str | None, timeout: float) -> None:
            state.pull_calls.append(_PullCall(image, name, region, timeout))

    class _Client:
        """Fake ``Daytona().v2`` API client."""

        def __init__(self) -> None:
            state.client_count += 1
            self.images = _Images()

        def create(self, image: str, **options: object) -> _FakeSandbox:
            """Record creation and register the new sandbox."""
            if state.create_raises is not None:
                raise state.create_raises
            state.create_calls.append(_CreateCall(image, options))
            sandbox = _FakeSandbox(f"sbx-new-{len(state.create_calls)}", state.created_state)
            policy = options.get("lifecycle_policy")
            if isinstance(policy, dict):
                idle = policy.get("idle_expiry_seconds")
                sandbox.lifecycle_policy = _LifecyclePolicy(
                    policy["timeout_seconds"], idle if idle != _DISABLED else None
                )
            state.sandboxes[sandbox.id] = sandbox
            return sandbox

        def get(self, sandbox_id: str) -> _FakeSandbox:
            """Resolve a live sandbox or raise the not-found error."""
            if state.get_raises is not None:
                raise state.get_raises
            sandbox = state.sandboxes.get(sandbox_id)
            if sandbox is None:
                raise _FakeNotFoundError("not found")
            return sandbox

        def delete(self, sandbox_id: str, *, timeout: float) -> None:
            """Record the deletion and drop the sandbox."""
            del timeout
            if state.delete_raises:
                raise state.delete_raises.pop(0)
            if state.sandboxes.pop(sandbox_id, None) is None:
                raise _FakeNotFoundError("not found")
            state.deleted.append(sandbox_id)

    class _RootClient:
        """Fake SDK 2.x ``daytona.Daytona``, whose ``v2`` is the v2-platform client."""

        def __init__(self) -> None:
            self.v2 = _Client()

    fake_v2 = types.ModuleType("daytona.v2")
    fake_v2.DISABLED = _DISABLED  # type: ignore[attr-defined]
    fake_v2.OutboundProxyInput = dict  # type: ignore[attr-defined]
    fake_v2.Resources = _FakeResources  # type: ignore[attr-defined]
    fake_v2.DaytonaError = _FakeDaytonaError  # type: ignore[attr-defined]
    fake_v2.NotFoundError = _FakeNotFoundError  # type: ignore[attr-defined]
    fake_v2.ConflictError = _FakeConflictError  # type: ignore[attr-defined]
    fake_v2.RequestTimeoutError = _FakeRequestTimeoutError  # type: ignore[attr-defined]
    fake_v2.SandboxTerminalStateError = _FakeTerminalStateError  # type: ignore[attr-defined]
    fake_v2.QueueTimeoutError = _FakeQueueTimeoutError  # type: ignore[attr-defined]
    if sdk_v2 is not None:
        fake_v2 = sdk_v2
    fake = types.ModuleType("daytona")
    fake.Daytona = _RootClient  # type: ignore[attr-defined]
    fake.v2 = fake_v2  # type: ignore[attr-defined]
    monkeypatch.setitem(sys.modules, "daytona", fake)
    monkeypatch.setitem(sys.modules, "daytona.v2", fake_v2)
    state.v2 = fake_v2
    return state


# Runs a test with the fake's error types and, where the SDK is installed, its own.
_with_sdk_errors = pytest.mark.parametrize(
    "fake_daytona", ["fake-errors", "sdk-errors"], indirect=True
)


@pytest.fixture()
def fake_daytona(
    request: pytest.FixtureRequest, monkeypatch: pytest.MonkeyPatch
) -> _FakeDaytonaState:
    """
    Install the fake SDK with credentials present.

    :param request: ``"sdk-errors"`` as its parameter uses the installed SDK's types.
    :param monkeypatch: pytest monkeypatch fixture.
    :returns: The fake's recorder state.
    """
    use_sdk = getattr(request, "param", None) == "sdk-errors"
    sdk_v2 = pytest.importorskip("daytona.v2") if use_sdk else None
    monkeypatch.setenv("DAYTONA_API_KEY", "dtn_test_key")
    # A developer's ambient config must not leak into tests that assert
    # the defaults.
    for name in (
        SANDBOX_ENV_PASSTHROUGH_ENV_VAR,
        HOST_IMAGE_ENV_VAR,
        OUTBOUND_PROXY_URL_ENV_VAR,
        OUTBOUND_PROXY_CREDENTIALS_SECRET_ENV_VAR,
        "DAYTONA_TARGET",
        "DAYTONA_API_URL",
        "DAYTONA_SERVER_URL",
        "OMNIGENT_MANAGED_KEEPALIVE_INTERVAL_S",
    ):
        monkeypatch.delenv(name, raising=False)
    return _install_fake_daytona(monkeypatch, sdk_v2)


# ── prepare ─────────────────────────────────────────────────


def test_prepare_requires_api_key(
    fake_daytona: _FakeDaytonaState, monkeypatch: pytest.MonkeyPatch
) -> None:
    """
    Preflight fails loud without ``DAYTONA_API_KEY`` — otherwise the
    failure surfaces later as an opaque SDK auth error mid-provision.
    """
    monkeypatch.delenv("DAYTONA_API_KEY")
    with pytest.raises(click.ClickException, match="DAYTONA_API_KEY"):
        DaytonaSandboxLauncher().prepare()


def test_prepare_passes_with_api_key(fake_daytona: _FakeDaytonaState) -> None:
    """SDK importable + key set → preflight succeeds."""
    DaytonaSandboxLauncher().prepare()


def test_prepare_refuses_proxy_url_with_credentials(
    fake_daytona: _FakeDaytonaState, monkeypatch: pytest.MonkeyPatch
) -> None:
    """The CLI flow learns about a v0-style proxy URL before building wheels."""
    monkeypatch.setenv(OUTBOUND_PROXY_URL_ENV_VAR, "https://user:pass@proxy.example.com:3128")

    with pytest.raises(click.ClickException, match=OUTBOUND_PROXY_CREDENTIALS_SECRET_ENV_VAR):
        DaytonaSandboxLauncher().prepare()


# ── provision ───────────────────────────────────────────────


def test_provision_registers_official_image_and_creates_persistent_sandbox(
    fake_daytona: _FakeDaytonaState,
) -> None:
    """
    A bare provision registers the official host image, then creates a
    persistent sandbox from it that stops after 24 hours without a
    keepalive, never deletes itself, injects no env and is sized like the
    Modal launcher's.
    """
    sandbox_id = DaytonaSandboxLauncher().provision("managed-abc")

    assert sandbox_id == "sbx-new-1"
    [pull] = fake_daytona.pull_calls
    assert pull.image == DEFAULT_HOST_IMAGE
    assert pull.name == registered_image_name(DEFAULT_HOST_IMAGE, None)
    assert pull.region is None
    # The first import of the host image takes about a minute; the SDK's
    # request timeout would cut it off.
    assert pull.timeout > 60
    [create] = fake_daytona.create_calls
    assert create.image == pull.name
    wait_seconds = create.options.pop("wait_seconds")
    assert isinstance(wait_seconds, int) and wait_seconds > 60
    assert create.options.pop("create_timeout_seconds") == wait_seconds
    assert create.options == {
        "env": None,
        "labels": {"omnigent-name": "managed-abc"},
        "resources": _FakeResources(cpu=2, memory_mib=4096, disk_mib=None),
        "secrets": None,
        # Stop/start keeps the workspace only on persistent sandboxes.
        "persistent": True,
        # The lifetime timer cannot be disabled, and DISABLED opts out of
        # an idle action inherited from the project defaults.
        "lifecycle_policy": {
            "timeout_seconds": 86400,
            "on_timeout": "stop",
            "idle_expiry_seconds": _DISABLED,
        },
        "region": None,
    }


def test_provision_applies_configured_sizing(fake_daytona: _FakeDaytonaState) -> None:
    """Configured GiB sizes reach ``Resources`` in MiB; unset ones keep the defaults."""
    DaytonaSandboxLauncher(cpu=4, memory=8, disk=20).provision("managed-big")
    DaytonaSandboxLauncher(memory=16).provision("managed-ram")

    big, ram = fake_daytona.create_calls
    assert big.options["resources"] == _FakeResources(cpu=4, memory_mib=8192, disk_mib=20480)
    assert ram.options["resources"] == _FakeResources(cpu=2, memory_mib=16384, disk_mib=None)


@pytest.mark.parametrize(
    ("auto_stop_minutes", "auto_delete_interval", "expected"),
    [
        (60, None, {"timeout_seconds": 3600, "idle_expiry_seconds": _DISABLED}),
        (0, None, {"timeout_seconds": 86400, "idle_expiry_seconds": _DISABLED}),
        (
            60,
            30,
            {"timeout_seconds": 3600, "idle_expiry_seconds": 5400, "on_idle_timeout": "delete"},
        ),
        (
            60,
            0,
            {"timeout_seconds": 3600, "idle_expiry_seconds": 3600, "on_idle_timeout": "delete"},
        ),
        (
            None,
            60,
            {"timeout_seconds": 86400, "idle_expiry_seconds": 90000, "on_idle_timeout": "delete"},
        ),
    ],
    ids=["auto-stop", "auto-stop-off", "auto-delete", "delete-on-stop", "delete-after-lifetime"],
)
def test_provision_maps_auto_stop_and_auto_delete_to_lifecycle_policy(
    fake_daytona: _FakeDaytonaState,
    auto_stop_minutes: int | None,
    auto_delete_interval: int | None,
    expected: dict[str, object],
) -> None:
    """
    The stop timer is ``auto_stop_minutes`` (24 hours when unset). The
    activity clock freezes while a sandbox is stopped, so an idle delete
    ``auto_delete_interval`` minutes past the stop deadline reaps a sandbox
    that stayed stopped that long.
    """
    DaytonaSandboxLauncher(
        auto_stop_minutes=auto_stop_minutes, auto_delete_interval=auto_delete_interval
    ).provision("managed")

    [create] = fake_daytona.create_calls
    assert create.options["lifecycle_policy"] == {"on_timeout": "stop", **expected}


def test_provision_image_resolution_order(
    fake_daytona: _FakeDaytonaState, monkeypatch: pytest.MonkeyPatch
) -> None:
    """
    Explicit constructor image wins over the env override, which wins
    over the official default — the same precedence the server's
    ``sandbox.daytona.image`` config relies on.
    """
    monkeypatch.setenv(HOST_IMAGE_ENV_VAR, "docker.io/env/override:1")

    DaytonaSandboxLauncher(image="docker.io/explicit/img:2").provision("a")
    DaytonaSandboxLauncher().provision("b")

    first, second = fake_daytona.pull_calls
    assert first.image == "docker.io/explicit/img:2"
    assert second.image == "docker.io/env/override:1"
    assert [create.image for create in fake_daytona.create_calls] == [first.name, second.name]


def test_provision_uses_daytona_target_as_region(
    fake_daytona: _FakeDaytonaState, monkeypatch: pytest.MonkeyPatch
) -> None:
    """The image is registered in the region the sandbox is created in."""
    monkeypatch.setenv("DAYTONA_TARGET", "eu")

    DaytonaSandboxLauncher().provision("a")

    [pull] = fake_daytona.pull_calls
    [create] = fake_daytona.create_calls
    assert pull.region == "eu"
    assert pull.name == registered_image_name(DEFAULT_HOST_IMAGE, "eu")
    assert create.options["region"] == "eu"


def test_registered_image_name_is_a_stable_valid_daytona_name() -> None:
    """
    Names are deterministic, so an identical import returns the existing
    image, and stay within Daytona's name rules for any reference.
    """
    reference = "ghcr.io/omnigent-ai/omnigent-host:v0.27.0"
    name = registered_image_name(reference, None)
    long_name = registered_image_name(
        "registry.example.com/" + "a" * 200 + "@sha256:" + "f" * 64, None
    )

    assert name == registered_image_name(reference, None)
    assert name.startswith("omnigent-ghcr.io-omnigent-ai-omnigent-host-v0.27.0-")
    assert name != registered_image_name(reference, "eu")
    assert name != registered_image_name("ghcr.io/omnigent-ai/omnigent-host/v0.27.0", None)
    for candidate in (name, long_name):
        assert re.fullmatch(r"[A-Za-z0-9._-]{1,128}", candidate)


def test_provision_from_managed_snapshot(
    fake_daytona: _FakeDaytonaState, monkeypatch: pytest.MonkeyPatch
) -> None:
    """
    A snapshot names an already registered image: nothing is imported, and
    the launch keeps an image launch's sizing, env, proxy, secrets and
    lifecycle settings.
    """
    from omnigent.server.managed_hosts import parse_sandbox_config

    monkeypatch.setenv(HOST_IMAGE_ENV_VAR, "example.com/host:other")
    monkeypatch.setenv("HOST_SETTING", "test-value")
    monkeypatch.setenv(OUTBOUND_PROXY_URL_ENV_VAR, "https://proxy.example.com")
    config = parse_sandbox_config(
        {
            "provider": "daytona",
            "server_url": "https://server.example.com",
            "daytona": {
                "snapshot": " omnigent-host ",
                "env": ["HOST_SETTING"],
                "cpu": 4,
                "memory": 8,
                "auto_stop_minutes": 60,
                "auto_delete_interval": 0,
                "secrets": {"MY_API_KEY": "MY_API_KEY"},
            },
        }
    )
    assert config is not None
    assert config.default.launcher_factory().provision("managed") == "sbx-new-1"

    assert fake_daytona.pull_calls == []
    [create] = fake_daytona.create_calls
    assert create.image == "omnigent-host"
    assert create.options["env"] == {
        "HOST_SETTING": "test-value",
        "OMNIGENT_RUNNER_ENV_PASSTHROUGH": _PROXY_PASSTHROUGH,
    }
    assert create.options["resources"] == _FakeResources(cpu=4, memory_mib=8192)
    assert create.options["network_policy"] == {
        "outbound_proxy": {"url": "https://proxy.example.com"}
    }
    assert create.options["secrets"] == [{"name": "MY_API_KEY"}]
    assert create.options["lifecycle_policy"] == {
        "timeout_seconds": 3600,
        "on_timeout": "stop",
        "idle_expiry_seconds": 3600,
        "on_idle_timeout": "delete",
    }


@pytest.mark.parametrize(
    ("credentials_secret", "expected_proxy"),
    [
        ("", {"url": "https://proxy.example.com:3128"}),
        (
            "PROXY_CREDENTIALS",
            {"url": "https://proxy.example.com:3128", "credentials_secret": "PROXY_CREDENTIALS"},
        ),
    ],
    ids=["without-credentials", "credentials-secret"],
)
def test_provision_outbound_proxy_from_server_env(
    fake_daytona: _FakeDaytonaState,
    monkeypatch: pytest.MonkeyPatch,
    credentials_secret: str,
    expected_proxy: dict[str, str],
) -> None:
    """
    The proxy becomes the sandbox's network policy, its credentials named
    by a project secret. Runners inherit the explicit proxy endpoint Daytona
    sets in the sandbox, never the upstream proxy.
    """
    monkeypatch.setenv(OUTBOUND_PROXY_URL_ENV_VAR, "https://proxy.example.com:3128")
    monkeypatch.setenv(OUTBOUND_PROXY_CREDENTIALS_SECRET_ENV_VAR, credentials_secret)

    DaytonaSandboxLauncher().provision("a")

    [create] = fake_daytona.create_calls
    assert create.options["network_policy"] == {"outbound_proxy": expected_proxy}
    egress_url = "http://169.254.255.1:15081"
    daytona_proxy_env = {
        "HTTP_PROXY": egress_url,
        "HTTPS_PROXY": egress_url,
        "NO_PROXY": "localhost,127.0.0.1,::1",
    }
    env = create.options["env"]
    assert isinstance(env, dict)
    runner_env = _build_runner_env(
        {**env, **daytona_proxy_env},
        server_url="https://omnigent.example.com",
        runner_id="runner_abc",
        binding_token="tok",
        workspace="/root/workspace",
        parent_pid=42,
    )
    assert {name: runner_env.get(name) for name in daytona_proxy_env} == daytona_proxy_env


@pytest.mark.parametrize(
    ("proxy_url", "credentials_secret", "message"),
    [
        (
            "https://user:pass@proxy.example.com:3128",
            "",
            "embeds credentials, which Daytona v2 refuses",
        ),
        ("", "PROXY_CREDENTIALS", f"{OUTBOUND_PROXY_URL_ENV_VAR} is not"),
    ],
    ids=["credentials-in-url", "secret-without-url"],
)
def test_provision_refuses_invalid_proxy_settings_before_creating(
    fake_daytona: _FakeDaytonaState,
    monkeypatch: pytest.MonkeyPatch,
    proxy_url: str,
    credentials_secret: str,
    message: str,
) -> None:
    """A v0-style proxy URL fails with the v2 setup steps instead of a create error."""
    monkeypatch.setenv(OUTBOUND_PROXY_URL_ENV_VAR, proxy_url)
    monkeypatch.setenv(OUTBOUND_PROXY_CREDENTIALS_SECRET_ENV_VAR, credentials_secret)

    with pytest.raises(click.ClickException, match=message):
        DaytonaSandboxLauncher().provision("a")
    assert fake_daytona.pull_calls == []
    assert fake_daytona.create_calls == []


def test_provision_outbound_proxy_url_empty_string_treated_as_unset(
    fake_daytona: _FakeDaytonaState, monkeypatch: pytest.MonkeyPatch
) -> None:
    """An empty server env proxy URL is treated as unset."""
    monkeypatch.setenv(OUTBOUND_PROXY_URL_ENV_VAR, "")

    DaytonaSandboxLauncher().provision("a")

    [create] = fake_daytona.create_calls
    assert "network_policy" not in create.options
    assert create.options["env"] is None


def test_provision_secrets_forwarded_to_create(
    fake_daytona: _FakeDaytonaState, monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    """
    Secrets attach under their env var names, with an ``env`` only when the
    names differ, and the placeholder and CA settings survive the host and
    OpenCode filters.
    """
    DaytonaSandboxLauncher(
        secrets={"OPENAI_API_KEY": "OPENAI_API_KEY", "GH_TOKEN": "GITHUB_TOKEN"}
    ).provision("a")

    [create] = fake_daytona.create_calls
    assert create.options["secrets"] == [
        {"name": "OPENAI_API_KEY"},
        {"name": "GITHUB_TOKEN", "env": "GH_TOKEN"},
    ]
    env = create.options["env"]
    assert isinstance(env, dict)
    secret_env = {
        "OPENAI_API_KEY": "dtn_secret_example",
        "NODE_EXTRA_CA_CERTS": "/etc/rlp/ca.pem",
        "SSL_CERT_FILE": "/etc/rlp/ca-bundle.pem",
    }
    runner_env = _build_runner_env(
        env | secret_env | {"UNRELATED_VALUE": "host-only"},
        server_url="https://server.example",
        runner_id="runner",
        binding_token="token",
        workspace=str(tmp_path),
        parent_pid=1,
    )
    assert "UNRELATED_VALUE" not in runner_env
    monkeypatch.setattr(os, "environ", runner_env)
    opencode_env = filtered_server_env(bridge_dir=tmp_path, auth_secret="test")
    assert {name: opencode_env.get(name) for name in secret_env} == secret_env


@pytest.mark.parametrize(
    ("outbound_proxy_url", "secrets"),
    [
        ("", {"MY_API_KEY": "MY_API_KEY"}),
        ("https://proxy.example", None),
        ("https://proxy.example", {"MY_API_KEY": "MY_API_KEY"}),
    ],
    ids=["secrets", "outbound-proxy", "both"],
)
def test_provision_keeps_configured_runner_passthrough(
    fake_daytona: _FakeDaytonaState,
    monkeypatch: pytest.MonkeyPatch,
    outbound_proxy_url: str,
    secrets: dict[str, str] | None,
) -> None:
    """Passthrough names injected through ``env`` stay first and are not repeated."""
    monkeypatch.setenv(OUTBOUND_PROXY_URL_ENV_VAR, outbound_proxy_url)
    monkeypatch.setenv("OMNIGENT_RUNNER_ENV_PASSTHROUGH", "MY_API_KEY, HTTP_PROXY")

    DaytonaSandboxLauncher(env=["OMNIGENT_RUNNER_ENV_PASSTHROUGH"], secrets=secrets).provision("a")

    [create] = fake_daytona.create_calls
    assert create.options["env"] == {
        "OMNIGENT_RUNNER_ENV_PASSTHROUGH": f"MY_API_KEY,{_PROXY_PASSTHROUGH}"
    }


def test_provision_env_passthrough_resolves_from_server_env(
    fake_daytona: _FakeDaytonaState, monkeypatch: pytest.MonkeyPatch
) -> None:
    """
    Constructor env NAMES resolve to values from the server process
    environment at provision time — the config carries names only, so
    secret values never live in the config file.
    """
    monkeypatch.setenv("OPENAI_API_KEY", "sk-test-123")
    monkeypatch.setenv("GIT_TOKEN", "ghp-test-456")

    DaytonaSandboxLauncher(env=["OPENAI_API_KEY", "GIT_TOKEN"]).provision("a")

    [create] = fake_daytona.create_calls
    assert create.options["env"] == {
        "OPENAI_API_KEY": "sk-test-123",
        "GIT_TOKEN": "ghp-test-456",
    }


def test_provision_env_passthrough_env_var_fallback(
    fake_daytona: _FakeDaytonaState, monkeypatch: pytest.MonkeyPatch
) -> None:
    """
    Without constructor names, the comma-separated
    ``OMNIGENT_DAYTONA_SANDBOX_ENV`` names apply (whitespace around
    commas tolerated).
    """
    monkeypatch.setenv(SANDBOX_ENV_PASSTHROUGH_ENV_VAR, "OPENAI_API_KEY , GIT_TOKEN")
    monkeypatch.setenv("OPENAI_API_KEY", "sk-test-123")
    monkeypatch.setenv("GIT_TOKEN", "ghp-test-456")

    DaytonaSandboxLauncher().provision("a")

    [create] = fake_daytona.create_calls
    assert create.options["env"] == {
        "OPENAI_API_KEY": "sk-test-123",
        "GIT_TOKEN": "ghp-test-456",
    }


def test_provision_env_passthrough_missing_var_fails_loud(
    fake_daytona: _FakeDaytonaState, monkeypatch: pytest.MonkeyPatch
) -> None:
    """
    A configured name unset in the server environment is an operator
    error — launching without it would surface much later as an opaque
    harness auth failure inside the sandbox.
    """
    monkeypatch.delenv("OPENAI_API_KEY", raising=False)

    with pytest.raises(click.ClickException, match="OPENAI_API_KEY"):
        DaytonaSandboxLauncher(env=["OPENAI_API_KEY"]).provision("a")
    # Failing the env resolution must not have created a sandbox.
    assert fake_daytona.create_calls == []


def test_provision_wraps_sdk_errors_with_provider_reason(
    fake_daytona: _FakeDaytonaState,
) -> None:
    """
    SDK failures surface as launcher-contract ClickExceptions carrying
    the provider's reason. Raw SDK exceptions would fall through the
    managed launch's generic except and report an opaque "internal
    error".
    """
    fake_daytona.create_raises = _FakeDaytonaError("project is over its monthly budget")

    with pytest.raises(click.ClickException, match="over its monthly budget"):
        DaytonaSandboxLauncher().provision("a")


@pytest.mark.parametrize("state", ["queued", "creating"])
def test_provision_deletes_a_sandbox_that_does_not_start(
    fake_daytona: _FakeDaytonaState, state: str
) -> None:
    """
    Create returns however its wait ends. A sandbox still waiting then fails the
    launch and is deleted: the caller never learns its id, so it would otherwise
    start later unused, next to the one a retry creates.
    """
    fake_daytona.created_state = state

    with pytest.raises(click.ClickException, match=rf"sbx-new-1.*state: {state}"):
        DaytonaSandboxLauncher().provision("a")
    assert fake_daytona.deleted == ["sbx-new-1"]


@_with_sdk_errors
def test_provision_reports_missing_capacity_and_deletes_the_failed_sandbox(
    fake_daytona: _FakeDaytonaState,
) -> None:
    """Daytona keeps a create that ran out of queue time as a failed sandbox for a day."""
    fake_daytona.sandboxes["sbx-1"] = _FakeSandbox("sbx-1", "error")
    fake_daytona.create_raises = fake_daytona.v2.QueueTimeoutError(
        "sbx-1", "error", reason="queue_timed_out", operation="create"
    )

    with pytest.raises(click.ClickException, match="no free capacity for a new sandbox"):
        DaytonaSandboxLauncher().provision("a")
    assert fake_daytona.deleted == ["sbx-1"]


def test_provision_names_an_unstarted_sandbox_it_cannot_delete(
    fake_daytona: _FakeDaytonaState, capsys: pytest.CaptureFixture[str]
) -> None:
    """A failed cleanup leaves the launch error in place and says what to delete by hand."""
    fake_daytona.created_state = "queued"
    fake_daytona.delete_raises = [_FakeDaytonaError("forbidden")]

    with pytest.raises(click.ClickException, match="did not start"):
        DaytonaSandboxLauncher().provision("a")
    warning = " ".join(capsys.readouterr().out.split())
    assert "could not delete sandbox 'sbx-new-1'" in warning


def test_launcher_reuses_one_client(fake_daytona: _FakeDaytonaState) -> None:
    """
    One API client per launcher: provision twice, still one client —
    per-call clients would re-handshake auth on every primitive.
    """
    launcher = DaytonaSandboxLauncher()
    launcher.provision("a")
    launcher.provision("b")
    assert fake_daytona.client_count == 1


@pytest.mark.parametrize(
    ("api_url", "legacy_url", "refused"),
    [
        ("https://daytona.example.com/api", "https://app.daytona.io/api", True),
        ("https://app.daytona.io/api/", "https://daytona.example.com/api", False),
        (None, "https://daytona.example.com/api", True),
        ("", "https://daytona.example.com/api", True),
        (None, "https://app.daytona.io/api/", False),
        (None, None, False),
    ],
    ids=[
        "primary-self-hosted",
        "primary-cloud",
        "legacy-self-hosted",
        "empty-primary",
        "legacy-cloud",
        "unset",
    ],
)
def test_self_hosted_api_url_is_refused(
    fake_daytona: _FakeDaytonaState,
    monkeypatch: pytest.MonkeyPatch,
    api_url: str | None,
    legacy_url: str | None,
    refused: bool,
) -> None:
    """SDK 2.x would send the API key to Daytona Cloud, so a self-hosted URL stops the launch."""
    for name, value in (("DAYTONA_API_URL", api_url), ("DAYTONA_SERVER_URL", legacy_url)):
        if value is not None:
            monkeypatch.setenv(name, value)
    launcher = DaytonaSandboxLauncher()

    if refused:
        with pytest.raises(click.ClickException, match=r"Omnigent 0\.25"):
            launcher.provision("a")
        assert fake_daytona.client_count == 0
    else:
        assert launcher.provision("a") == "sbx-new-1"


@pytest.mark.parametrize("v2_installed", [False, True], ids=["sdk-0.x", "sdk-before-2.20"])
def test_missing_or_old_sdk_gives_install_hint(
    fake_daytona: _FakeDaytonaState, monkeypatch: pytest.MonkeyPatch, v2_installed: bool
) -> None:
    """SDK 0.x has no ``daytona.v2``; SDK 2.x before 2.20 cannot limit a queued start."""
    if v2_installed:
        monkeypatch.delattr(fake_daytona.v2, "QueueTimeoutError")
    else:
        monkeypatch.setitem(sys.modules, "daytona.v2", None)

    with pytest.raises(click.ClickException, match=r"SDK 2\.20 or later.*omnigent\[daytona\]"):
        DaytonaSandboxLauncher().provision("a")
    assert fake_daytona.create_calls == []


# ── run ─────────────────────────────────────────────────────


def test_run_returns_separate_output_streams(fake_daytona: _FakeDaytonaState) -> None:
    """v2 reports stdout and stderr separately, so callers parse stdout alone."""
    launcher = DaytonaSandboxLauncher()
    sandbox_id = launcher.provision("a")
    fake_daytona.sandboxes[sandbox_id].process.run_queue.append(
        _ProcessResult(
            exit_code=0, stdout="/root\n", stderr="warning\n", output="/root\nwarning\n"
        )
    )

    result = launcher.run(sandbox_id, 'printf %s "$HOME"')

    assert (result.returncode, result.stdout, result.stderr) == (0, "/root\n", "warning\n")
    assert fake_daytona.sandboxes[sandbox_id].process.run_calls == ['printf %s "$HOME"']


def test_run_check_raises_on_nonzero_exit(fake_daytona: _FakeDaytonaState) -> None:
    """
    ``check=True`` (the managed flow's default) raises with the
    command named; ``check=False`` returns the failure for the caller
    to inspect.
    """
    launcher = DaytonaSandboxLauncher()
    sandbox_id = launcher.provision("a")
    process = fake_daytona.sandboxes[sandbox_id].process
    process.run_queue += [_ProcessResult(exit_code=1, stdout="boom")] * 2

    with pytest.raises(click.ClickException, match="exit 1"):
        launcher.run(sandbox_id, "false")
    result = launcher.run(sandbox_id, "false", check=False)
    assert (result.returncode, result.stdout) == (1, "boom")


def test_run_reports_a_process_without_exit_code(fake_daytona: _FakeDaytonaState) -> None:
    """A signaled or lost process fails with its reason instead of passing as exit 0."""
    launcher = DaytonaSandboxLauncher()
    sandbox_id = launcher.provision("a")
    process = fake_daytona.sandboxes[sandbox_id].process
    process.run_queue += [_ProcessResult(exit_code=None, reason="signaled")] * 2

    with pytest.raises(click.ClickException, match=r"\(signaled\)"):
        launcher.run(sandbox_id, "sleep 100")
    assert launcher.run(sandbox_id, "sleep 100", check=False).returncode == -1


def test_run_wraps_sdk_errors_with_provider_reason(
    fake_daytona: _FakeDaytonaState,
) -> None:
    """
    ``run`` wraps SDK failures as launcher-contract ClickExceptions
    carrying the provider's reason, e.g. when the sandbox stopped.
    """
    launcher = DaytonaSandboxLauncher()
    sandbox_id = launcher.provision("a")
    fake_daytona.sandboxes[sandbox_id].process.run_raises = _FakeDaytonaError(
        "SANDBOX_NOT_RUNNING"
    )

    with pytest.raises(click.ClickException, match="SANDBOX_NOT_RUNNING"):
        launcher.run(sandbox_id, "true")


def test_run_unknown_sandbox_fails_with_hint(fake_daytona: _FakeDaytonaState) -> None:
    """
    A vanished sandbox surfaces as a clear error naming the id — the
    shape the managed-relaunch machinery logs when generation N died.
    """
    with pytest.raises(click.ClickException, match="sbx-gone"):
        DaytonaSandboxLauncher().run("sbx-gone", "true")


# ── terminate ───────────────────────────────────────────────


def test_terminate_deletes_and_is_idempotent(fake_daytona: _FakeDaytonaState) -> None:
    """
    Terminate deletes the sandbox; terminating an unknown id is a
    no-op success (cleanup paths race the provider's own deletion).
    """
    launcher = DaytonaSandboxLauncher()
    sandbox_id = launcher.provision("a")

    launcher.terminate(sandbox_id)
    launcher.terminate(sandbox_id)

    assert fake_daytona.deleted == [sandbox_id]


def test_terminate_retries_state_change_conflicts(
    fake_daytona: _FakeDaytonaState, monkeypatch: pytest.MonkeyPatch
) -> None:
    """
    A delete racing another state change retries until it lands: two
    cleanup paths can overlap (launch-failure cleanup vs session delete).
    """
    monkeypatch.setattr("omnigent.onboarding.sandboxes.daytona._TERMINATE_CONFLICT_BACKOFF_S", 0.0)
    launcher = DaytonaSandboxLauncher()
    sandbox_id = launcher.provision("a")
    fake_daytona.delete_raises = [_FakeConflictError("in progress"), _FakeConflictError("x")]

    launcher.terminate(sandbox_id)

    assert fake_daytona.deleted == [sandbox_id]


def test_terminate_conflict_exhaustion_raises(
    fake_daytona: _FakeDaytonaState, monkeypatch: pytest.MonkeyPatch
) -> None:
    """
    A conflict that outlives the retry budget surfaces — the managed
    teardown callers are best-effort and log it; swallowing forever
    could hide a wedged sandbox that never gets reaped.
    """
    monkeypatch.setattr("omnigent.onboarding.sandboxes.daytona._TERMINATE_CONFLICT_BACKOFF_S", 0.0)
    launcher = DaytonaSandboxLauncher()
    sandbox_id = launcher.provision("a")
    fake_daytona.delete_raises = [_FakeConflictError("stuck")] * 3

    with pytest.raises(_FakeConflictError):
        launcher.terminate(sandbox_id)
    assert fake_daytona.deleted == []


# ── attach / resume / stop ──────────────────────────────────


def test_attach_starts_stopped_sandbox(fake_daytona: _FakeDaytonaState) -> None:
    """
    Attaching to a stopped sandbox starts it — e.g. a CLI sandbox whose
    lifetime timer fired — instead of rejecting it.
    """
    launcher = DaytonaSandboxLauncher()
    sandbox_id = launcher.provision("a")
    sandbox = fake_daytona.sandboxes[sandbox_id]
    sandbox.state = "stopped"

    launcher.attach(sandbox_id)

    assert sandbox.start_calls == [_START]
    assert sandbox.state == "started"


def test_attach_running_sandbox_skips_start(fake_daytona: _FakeDaytonaState) -> None:
    """A started sandbox attaches without a start the provider would refuse as a conflict."""
    launcher = DaytonaSandboxLauncher()
    sandbox_id = launcher.provision("a")

    launcher.attach(sandbox_id)

    assert fake_daytona.sandboxes[sandbox_id].start_calls == []


def test_attach_unknown_sandbox_fails_with_hint(fake_daytona: _FakeDaytonaState) -> None:
    """A vanished sandbox surfaces as a clear error naming the id."""
    with pytest.raises(click.ClickException, match="sbx-gone"):
        DaytonaSandboxLauncher().attach("sbx-gone")


def test_capabilities_advertise_resumable_sandboxes(fake_daytona: _FakeDaytonaState) -> None:
    """Managed wake calls the provider resume path instead of replacing the sandbox."""
    assert DaytonaSandboxLauncher().capabilities.resume_stopped


@pytest.mark.parametrize(
    ("state", "waits"),
    [
        ("started", []),
        ("stopped", []),
        # A paused sandbox's saved processes would include a stale host.
        ("paused", []),
        ("stopping", [_WaitCall(("stopped", "paused"), 900.0)]),
        ("pausing", [_WaitCall(("stopped", "paused"), 900.0)]),
        ("starting", [_WaitCall("started", 900.0)]),
        ("queued", [_WaitCall("started", 900.0)]),
    ],
)
def test_resume_settles_each_state_before_starting(
    fake_daytona: _FakeDaytonaState, state: str, waits: list[_WaitCall]
) -> None:
    """
    A wake waits out an in-flight transition, then cold-starts a parked
    sandbox and restarts its idle-delete clock, which froze while stopped.
    """
    launcher = DaytonaSandboxLauncher()
    sandbox_id = launcher.provision("a")
    sandbox = fake_daytona.sandboxes[sandbox_id]
    sandbox.state = state

    launcher.resume(sandbox_id)

    starts = 0 if state in {"started", "starting", "queued"} else 1
    assert sandbox.waits == waits
    assert sandbox.start_calls == [_START] * starts
    assert sandbox.idle_resets == starts
    assert sandbox.state == "started"


def _sandbox_with_pending_start(
    fake_daytona: _FakeDaytonaState, state: str, reads: Sequence[str] = ()
) -> _FakeSandbox:
    """
    Register a sandbox whose start, sent by another request, has not run it yet.

    :param fake_daytona: The fake's recorder state.
    :param state: The state it reads as meanwhile.
    :param reads: What successive reads show; see ``_FakeSandbox.pending_reads``.
    """
    sandbox = _FakeSandbox("sbx-1", state)
    sandbox.start_pending = True
    sandbox.pending_reads = list(reads)
    sandbox.wait_timeout_error = fake_daytona.v2.RequestTimeoutError
    sandbox.read_error = fake_daytona.v2.DaytonaError
    fake_daytona.sandboxes[sandbox.id] = sandbox
    return sandbox


@_with_sdk_errors
@pytest.mark.parametrize("state", ["stopped", "stopping", "creating", "starting"])
def test_resume_follows_a_start_that_is_already_pending(
    fake_daytona: _FakeDaytonaState, state: str
) -> None:
    """
    Daytona refuses a second start, and a sandbox whose start waits for capacity
    reads as stopped, or still as stopping when the read lags.
    """
    sandbox = _sandbox_with_pending_start(fake_daytona, state, ["pending", "pending"])

    DaytonaSandboxLauncher().resume(sandbox.id)

    assert sandbox.state == "started"
    assert sandbox.start_calls == []
    # The request that sent the start may be gone, so nothing else would do this.
    assert sandbox.idle_resets == 1


@_with_sdk_errors
def test_resume_reports_a_pending_start_that_finds_no_capacity(
    fake_daytona: _FakeDaytonaState,
) -> None:
    """The queue timeout of a followed start is reported, not started over."""
    sandbox = _sandbox_with_pending_start(fake_daytona, "stopped", ["pending", "QUEUE_TIMEOUT"])

    with pytest.raises(click.ClickException, match="no free capacity") as exc:
        DaytonaSandboxLauncher().resume(sandbox.id)

    assert not isinstance(exc.value, SandboxGoneError)
    assert sandbox.start_calls == []


@_with_sdk_errors
def test_resume_starts_a_sandbox_whose_pending_start_was_cancelled(
    fake_daytona: _FakeDaytonaState,
) -> None:
    """A stop that cancelled the followed start must not leave this wake without one."""
    sandbox = _sandbox_with_pending_start(fake_daytona, "stopped", ["cancelled"])

    DaytonaSandboxLauncher().resume(sandbox.id)

    assert sandbox.start_calls == [_START]
    assert sandbox.state == "started"


@_with_sdk_errors
def test_resume_gives_up_on_a_start_that_stays_pending(
    fake_daytona: _FakeDaytonaState, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A start sent from the Daytona dashboard may wait for a day; the wake must not."""
    monkeypatch.setattr("omnigent.onboarding.sandboxes.daytona._RESUME_TIMEOUT_S", 0.0)
    sandbox = _sandbox_with_pending_start(fake_daytona, "stopped", ["pending"])

    with pytest.raises(click.ClickException, match="may still be starting; try again later"):
        DaytonaSandboxLauncher().resume(sandbox.id)
    assert sandbox.start_calls == []


@_with_sdk_errors
@pytest.mark.parametrize(
    ("reads", "error"),
    [
        # A failed read must not end the wake with its start still queued.
        (["502", "pending"], None),
        (["pending", "QUEUE_TIMEOUT"], "no free capacity to start sandbox"),
        (["pending", "cancelled"], "start did not complete: sandbox sbx-1 is stopped"),
    ],
    ids=["runs", "no-capacity", "stopped-elsewhere"],
)
def test_resume_that_times_out_first_follows_its_own_start(
    fake_daytona: _FakeDaytonaState, reads: list[str], error: str | None
) -> None:
    """
    Refused attempts shorten the wake's wait but not the queue, so the start can
    outlive it. Left alone, it could run the sandbox later with no host; a stop
    could hit one that is already booting. The wake sees its start to the end.
    """
    sandbox = _sandbox_with_pending_start(fake_daytona, "stopped", reads)
    sandbox.start_pending = False
    sandbox.start_raises = fake_daytona.v2.RequestTimeoutError("still waiting to start")

    if error is None:
        DaytonaSandboxLauncher().resume(sandbox.id)
        assert (sandbox.state, sandbox.idle_resets) == ("started", 1)
    else:
        with pytest.raises(click.ClickException, match=error) as exc:
            DaytonaSandboxLauncher().resume(sandbox.id)
        assert not isinstance(exc.value, SandboxGoneError)
    assert sandbox.start_calls == [_START]
    assert sandbox.stop_calls == []


@_with_sdk_errors
@pytest.mark.parametrize("method", ["resume", "attach", "prepare_connect"])
def test_start_without_capacity_keeps_the_sandbox_for_a_retry(
    fake_daytona: _FakeDaytonaState, method: str
) -> None:
    """
    A start that finds no capacity in time says so and leaves the sandbox stopped.
    It must not read as gone, which would launch a second sandbox and lose the
    workspace; the next attempt starts the same one.
    """
    sandbox = _FakeSandbox("sbx-1", "stopped")
    sandbox.start_raises = fake_daytona.v2.QueueTimeoutError("sbx-1", "stopped", operation="start")
    fake_daytona.sandboxes[sandbox.id] = sandbox
    launcher = DaytonaSandboxLauncher()

    with pytest.raises(
        click.ClickException, match=r"^Daytona had no free capacity to start sandbox 'sbx-1'"
    ) as exc:
        getattr(launcher, method)(sandbox.id)

    assert not isinstance(exc.value, SandboxGoneError)
    assert sandbox.start_calls == [_START]
    assert (fake_daytona.create_calls, fake_daytona.deleted) == ([], [])

    sandbox.start_raises = None
    getattr(launcher, method)(sandbox.id)
    assert sandbox.state == "started"


@_with_sdk_errors
@pytest.mark.parametrize("other_start_pending", [True, False])
def test_resume_follows_a_start_accepted_just_before_its_own(
    fake_daytona: _FakeDaytonaState, other_start_pending: bool
) -> None:
    """
    Two wakes can both read ``stopped`` before either start is accepted. The one
    refused follows the other; a conflict with no start behind it still surfaces.
    """
    sandbox = _sandbox_with_pending_start(
        fake_daytona, "stopped", ["pending"] if other_start_pending else ["cancelled"]
    )
    sandbox.start_pending = False
    sandbox.start_raises = fake_daytona.v2.ConflictError("sandbox start already in progress")

    if other_start_pending:
        DaytonaSandboxLauncher().resume(sandbox.id)
        assert sandbox.state == "started"
    else:
        with pytest.raises(click.ClickException, match="already in progress"):
            DaytonaSandboxLauncher().resume(sandbox.id)
    assert sandbox.start_calls == [_START]


def test_fake_sandbox_matches_the_installed_sdk() -> None:
    """The fakes take no option that the SDK they stand in for lacks."""
    v2 = pytest.importorskip("daytona.v2")

    for name in ("start", "stop", "wait", "refresh_data", "reset_idle_timer"):
        fake_options = inspect.signature(getattr(_FakeSandbox, name)).parameters
        sdk_options = inspect.signature(getattr(v2.Sandbox, name)).parameters
        assert fake_options.keys() <= sdk_options.keys()
    assert {"start_pending", "last_error", "state"} <= set(dir(v2.Sandbox))
    sdk_sizes = {size.name for size in dataclasses.fields(v2.Resources)}
    assert {size.name for size in dataclasses.fields(_FakeResources)} <= sdk_sizes
    # The launcher catches these in order, narrowest first.
    assert issubclass(v2.QueueTimeoutError, v2.SandboxTerminalStateError)
    assert issubclass(v2.SandboxTerminalStateError, v2.ConflictError)
    assert not issubclass(v2.QueueTimeoutError, v2.RequestTimeoutError)


def test_resume_deleted_sandbox_requests_recreation(fake_daytona: _FakeDaytonaState) -> None:
    """
    Definitive absence enters the shared fresh-generation fallback — also
    how a session recorded on Daytona v0 gets a v2 sandbox after an upgrade.
    """
    with pytest.raises(SandboxGoneError, match="5c3a1e2b-1111-4222-8333-944455556666"):
        DaytonaSandboxLauncher().resume("5c3a1e2b-1111-4222-8333-944455556666")


def test_resume_provider_failure_does_not_request_replacement(
    fake_daytona: _FakeDaytonaState,
) -> None:
    """A provider outage preserves a workspace that may still exist."""
    fake_daytona.get_raises = _FakeDaytonaError("provider unavailable")

    with pytest.raises(click.ClickException, match="provider unavailable") as exc:
        DaytonaSandboxLauncher().resume("sbx-unknown")

    assert not isinstance(exc.value, SandboxGoneError)


def test_stop_parks_sandbox_for_in_place_resume(fake_daytona: _FakeDaytonaState) -> None:
    """Parking stops compute without deleting, so a later resume reuses the workspace."""
    launcher = DaytonaSandboxLauncher()
    sandbox_id = launcher.provision("a")
    sandbox = fake_daytona.sandboxes[sandbox_id]

    launcher.stop(sandbox_id)

    assert sandbox.stop_calls == [900.0]
    assert sandbox.state == "stopped"
    assert fake_daytona.deleted == []

    launcher.resume(sandbox_id)

    assert sandbox.start_calls == [_START]


@pytest.mark.parametrize(
    ("state", "waits", "stop_calls"),
    [
        ("started", [], [900.0]),
        ("stopped", [], []),
        ("paused", [], []),
        ("stopping", [_WaitCall(("stopped", "paused"), 900.0)], []),
        ("pausing", [_WaitCall(("stopped", "paused"), 900.0)], []),
        ("starting", [_WaitCall("started", 900.0)], [900.0]),
        ("creating", [_WaitCall("started", 900.0)], [900.0]),
    ],
)
def test_stop_settles_each_state_without_conflicting_transitions(
    fake_daytona: _FakeDaytonaState,
    state: str,
    waits: list[_WaitCall],
    stop_calls: list[float],
) -> None:
    """Parked sandboxes are left alone, and an in-flight start finishes before the stop."""
    launcher = DaytonaSandboxLauncher()
    sandbox_id = launcher.provision("a")
    sandbox = fake_daytona.sandboxes[sandbox_id]
    sandbox.state = state

    launcher.stop(sandbox_id)

    assert sandbox.waits == waits
    assert sandbox.stop_calls == stop_calls
    assert sandbox.start_calls == []
    assert fake_daytona.deleted == []


@pytest.mark.parametrize("state", ["stopped", "creating"])
def test_stop_cancels_a_pending_start(fake_daytona: _FakeDaytonaState, state: str) -> None:
    """A sandbox waiting for capacity reads as stopped, but would run once there is some."""
    sandbox = _sandbox_with_pending_start(fake_daytona, state)

    DaytonaSandboxLauncher().stop(sandbox.id)

    assert sandbox.stop_calls == [900.0]
    assert sandbox.waits == []
    assert (sandbox.state, sandbox.start_pending) == ("stopped", False)


@pytest.mark.parametrize(
    ("state", "settled", "message", "gone"),
    [
        ("started", "destroyed", "no longer exists", True),
        ("started", "error", "Could not stop .*terminal state error", False),
        ("stopping", "destroyed", "no longer exists", True),
        ("starting", "error", "Could not stop .*terminal state error", False),
    ],
)
def test_stop_reports_a_transition_that_settles_unusable(
    fake_daytona: _FakeDaytonaState, state: str, settled: str, message: str, gone: bool
) -> None:
    """A stop or wait ending in failure or deletion raises instead of reporting it parked."""
    launcher = DaytonaSandboxLauncher()
    sandbox_id = launcher.provision("a")
    sandbox = fake_daytona.sandboxes[sandbox_id]
    sandbox.state = state
    sandbox.settle_states = [settled]

    with pytest.raises(click.ClickException, match=message) as exc:
        launcher.stop(sandbox_id)

    assert isinstance(exc.value, SandboxGoneError) is gone
    assert fake_daytona.deleted == []


@pytest.mark.parametrize("transition", ["resume", "stop"])
@pytest.mark.parametrize(
    ("state", "message", "gone"),
    [
        ("error", "in state 'error': disk quota exceeded", False),
        ("unknown", "in state 'unknown'", False),
        ("destroying", "being deleted; retry later", False),
        ("destroyed", "no longer exists", True),
    ],
)
def test_unusable_states_block_start_and_stop(
    fake_daytona: _FakeDaytonaState, transition: str, state: str, message: str, gone: bool
) -> None:
    """Failed or deleting sandboxes get a diagnosis, and only definitive deletion is gone."""
    launcher = DaytonaSandboxLauncher()
    sandbox_id = launcher.provision("a")
    sandbox = fake_daytona.sandboxes[sandbox_id]
    sandbox.state = state
    if state == "error":
        sandbox.error = "disk quota exceeded"

    with pytest.raises(click.ClickException, match=message) as exc:
        getattr(launcher, transition)(sandbox_id)

    assert isinstance(exc.value, SandboxGoneError) is gone
    assert sandbox.start_calls == []
    assert sandbox.stop_calls == []


def test_stop_distinguishes_deleted_sandbox_from_provider_failure(
    fake_daytona: _FakeDaytonaState,
) -> None:
    """A missing sandbox is gone; a provider outage keeps the binding for a retry."""
    with pytest.raises(SandboxGoneError, match="sbx-gone"):
        DaytonaSandboxLauncher().stop("sbx-gone")

    fake_daytona.get_raises = _FakeDaytonaError("provider unavailable")
    with pytest.raises(
        click.ClickException,
        match="Could not stop Daytona sandbox 'sbx-unknown': provider unavailable",
    ) as exc:
        DaytonaSandboxLauncher().stop("sbx-unknown")

    assert not isinstance(exc.value, SandboxGoneError)


# ── keep_alive ──────────────────────────────────────────────


@pytest.mark.parametrize(
    ("auto_stop_minutes", "timeout_seconds"), [(None, 86400), (60, 3600)], ids=["default", "set"]
)
def test_keep_alive_re_anchors_the_stop_timer(
    fake_daytona: _FakeDaytonaState, auto_stop_minutes: int | None, timeout_seconds: int
) -> None:
    """
    The lifetime timer cannot be disabled, so each keepalive pushes the stop
    deadline back and restarts the idle-delete clock.
    """
    launcher = DaytonaSandboxLauncher(auto_stop_minutes=auto_stop_minutes)
    sandbox_id = launcher.provision("a")

    assert launcher.keep_alive(sandbox_id) is None

    sandbox = fake_daytona.sandboxes[sandbox_id]
    assert sandbox.lifecycle_updates == [timeout_seconds]
    assert sandbox.idle_resets == 1


@pytest.mark.parametrize(
    ("created", "keepalive_interval_s", "expected"),
    [
        # auto_stop_minutes later raised to 60: the sandbox keeps its 20 minutes,
        # or its 30-minute idle delete would come due before a 60-minute stop.
        ((20, 10), None, _LifecyclePolicy(1200, 1800)),
        # A 30-minute keepalive raises the 20-minute stop to 60 minutes, and the
        # delete moves with it.
        ((20, 10), "1800", _LifecyclePolicy(3600, 4200)),
        ((20, None), "1800", _LifecyclePolicy(3600, None)),
        # Already at least twice the interval: never shortened.
        ((75, 10), "1800", _LifecyclePolicy(4500, 5100)),
    ],
    ids=["config-change", "slower-keepalive", "slower-keepalive-no-delete", "already-safe"],
)
def test_keep_alive_keeps_existing_sandbox_timers_consistent(
    fake_daytona: _FakeDaytonaState,
    monkeypatch: pytest.MonkeyPatch,
    created: tuple[int, int | None],
    keepalive_interval_s: str | None,
    expected: _LifecyclePolicy,
) -> None:
    """
    Keepalive restarts an existing sandbox's timers with the lengths it was
    created with, whatever the server's ``auto_stop_minutes`` is now, except
    that a stop timer the keepalive would outrun is raised to twice the
    interval, with the delete moved by the same amount. Daytona deletes idle
    sandboxes even while they run, so the delete must never come first.
    """
    auto_stop_minutes, auto_delete_interval = created
    sandbox_id = DaytonaSandboxLauncher(
        auto_stop_minutes=auto_stop_minutes, auto_delete_interval=auto_delete_interval
    ).provision("a")
    if keepalive_interval_s is not None:
        monkeypatch.setenv("OMNIGENT_MANAGED_KEEPALIVE_INTERVAL_S", keepalive_interval_s)

    reconfigured = DaytonaSandboxLauncher(auto_stop_minutes=60, auto_delete_interval=10)
    assert reconfigured.keep_alive(sandbox_id) is None

    sandbox = fake_daytona.sandboxes[sandbox_id]
    assert sandbox.lifecycle_policy == expected
    assert sandbox.idle_resets == 1


def test_keep_alive_uses_the_configured_timer_when_the_sandbox_reports_none(
    fake_daytona: _FakeDaytonaState,
) -> None:
    """Without a reported stop timer, keepalive falls back to ``auto_stop_minutes``."""
    launcher = DaytonaSandboxLauncher(auto_stop_minutes=60)
    sandbox_id = launcher.provision("a")
    fake_daytona.sandboxes[sandbox_id].lifecycle_policy = None

    assert launcher.keep_alive(sandbox_id) is None

    assert fake_daytona.sandboxes[sandbox_id].lifecycle_updates == [3600]


def test_keep_alive_soft_fails_on_provider_rejection(
    fake_daytona: _FakeDaytonaState, capsys: pytest.CaptureFixture[str]
) -> None:
    """
    A rejected extension warns instead of aborting — the base contract
    says keep_alive is soft-fail — and reports ``False`` to the managed
    keepalive loop.
    """
    launcher = DaytonaSandboxLauncher()
    sandbox_id = launcher.provision("a")
    fake_daytona.sandboxes[sandbox_id].lifecycle_raises = _FakeDaytonaError("nope")

    assert launcher.keep_alive(sandbox_id) is False
    assert "could not keep sandbox" in capsys.readouterr().out


# ── put / wheel_install_command ─────────────────────────────


def test_put_ships_file_via_filesystem_api(fake_daytona: _FakeDaytonaState) -> None:
    """
    ``put`` rides the SDK's filesystem upload with the exact local
    source and remote destination the bootstrap passed.
    """
    launcher = DaytonaSandboxLauncher()
    sandbox_id = launcher.provision("a")

    launcher.put(sandbox_id, Path("/tmp/oa-wheels.tgz"), "/tmp/oa-wheels.tgz")

    assert fake_daytona.sandboxes[sandbox_id].fs.uploads == [
        _UploadCall(src="/tmp/oa-wheels.tgz", dst="/tmp/oa-wheels.tgz")
    ]


def test_put_wraps_sdk_errors_with_provider_reason(fake_daytona: _FakeDaytonaState) -> None:
    """
    Upload failures surface as launcher-contract ClickExceptions
    carrying the provider's reason — same posture as run/provision.
    """
    launcher = DaytonaSandboxLauncher()
    sandbox_id = launcher.provision("a")
    fake_daytona.sandboxes[sandbox_id].fs.upload_raises = _FakeDaytonaError("toolbox down")

    with pytest.raises(click.ClickException, match="toolbox down"):
        launcher.put(sandbox_id, Path("/tmp/x"), "/tmp/x")


def test_wheel_install_command_overlays_baked_install(fake_daytona: _FakeDaytonaState) -> None:
    """
    The install command must force-reinstall without deps: the host
    image bakes omnigent at the same version, so plain pip would
    silently skip the freshly-shipped wheels.
    """
    command = DaytonaSandboxLauncher().wheel_install_command("/tmp/oa-wheels.tgz")

    assert "tar xzf /tmp/oa-wheels.tgz" in command
    assert "--force-reinstall" in command
    assert "--no-deps" in command


# ── exec_foreground ─────────────────────────────────────────


def test_exec_foreground_runs_command_over_pty(
    fake_daytona: _FakeDaytonaState, capsys: pytest.CaptureFixture[str]
) -> None:
    """
    The foreground attach starts the command in a fresh PTY, echoes its
    output locally (a multi-byte character split across chunks included),
    and returns the command's exit code.
    """
    launcher = DaytonaSandboxLauncher()
    sandbox_id = launcher.provision("a")
    pty = fake_daytona.sandboxes[sandbox_id].pty
    pty.connection = _FakePtyConnection(
        [b"host registered \xe2", b"\x9c\x93\r\n"], _FakeProcessHandle(_WaitResult(exit_code=7))
    )

    returncode = launcher.exec_foreground(sandbox_id, "omnigent host --server u")
    launcher.exec_foreground(sandbox_id, "omnigent host --server u")

    assert returncode == 7
    first, second = pty.attach_calls
    assert first.command == "omnigent host --server u"
    assert first.keep_logs == "on_exit_ttl"
    # A fixed name would collide when connect is re-run after a detach.
    assert first.name != second.name
    assert "host registered ✓" in capsys.readouterr().out
    # The websocket is released even on the happy path.
    assert pty.connection.close_calls == 2


def test_named_reconnect_starts_a_stopped_cli_sandbox_before_editing_it(
    fake_daytona: _FakeDaytonaState,
) -> None:
    """
    A CLI sandbox stops when its 24-hour lifetime runs out, and Daytona
    refuses commands while it is stopped. ``connect --host-name`` starts it
    before the host-name edit, gives it another full lifetime, and
    registers the same sandbox under the requested name.
    """
    from omnigent.onboarding.sandboxes.bootstrap import connect_sandbox_host

    launcher = DaytonaSandboxLauncher()
    sandbox_id = launcher.provision("a")
    sandbox = fake_daytona.sandboxes[sandbox_id]
    sandbox.state = "stopped"

    connect_sandbox_host(
        DaytonaSandboxLauncher(),
        sandbox_id,
        server_url="https://server.example.com",
        host_name="dev-box",
    )

    assert sandbox.start_calls == [_START]
    assert sandbox.lifecycle_policy == _LifecyclePolicy(86400)
    [name_edit] = sandbox.process.run_calls
    assert "dev-box" in name_edit
    [attach] = sandbox.pty.attach_calls
    assert attach.command == "omnigent host --server https://server.example.com"
    assert list(fake_daytona.sandboxes) == [sandbox_id]
    assert fake_daytona.create_calls[1:] == []


def test_exec_foreground_stops_remote_on_interrupt(fake_daytona: _FakeDaytonaState) -> None:
    """
    Ctrl-C during the blocking PTY read stops the remote process and
    re-raises — otherwise a detached `omnigent host` would keep the
    sandbox registered with a dead terminal.
    """
    launcher = DaytonaSandboxLauncher()
    sandbox_id = launcher.provision("a")
    pty = fake_daytona.sandboxes[sandbox_id].pty
    handle = _FakeProcessHandle(_WaitResult(exit_code=None))
    pty.connection = _FakePtyConnection([], handle, read_raises=KeyboardInterrupt())

    with pytest.raises(KeyboardInterrupt):
        launcher.exec_foreground(sandbox_id, "omnigent host --server u")

    assert handle.kills == [_KillCall("TERM", 5)]
    assert pty.connection.close_calls == 1


@pytest.mark.parametrize(
    ("read_raises", "result", "message"),
    [
        (None, _WaitResult(exit_code=None, reason="lost"), r"without an exit code \(lost\)"),
        (_FakeDaytonaError("connection reset"), _WaitResult(exit_code=0), "connection reset"),
    ],
    ids=["no-exit-code", "connection-dropped"],
)
def test_exec_foreground_fails_loud_without_an_exit_code(
    fake_daytona: _FakeDaytonaState,
    read_raises: Exception | None,
    result: _WaitResult,
    message: str,
) -> None:
    """
    A PTY that ends without an exit code raises instead of inventing a
    status — connect treats the return value as the remote command's outcome.
    """
    launcher = DaytonaSandboxLauncher()
    sandbox_id = launcher.provision("a")
    fake_daytona.sandboxes[sandbox_id].pty.connection = _FakePtyConnection(
        [], _FakeProcessHandle(result), read_raises=read_raises
    )

    with pytest.raises(click.ClickException, match=message):
        launcher.exec_foreground(sandbox_id, "omnigent host --server u")


def test_exec_foreground_wraps_pty_attach_errors(fake_daytona: _FakeDaytonaState) -> None:
    """A PTY that can't be opened surfaces the provider's reason through the launcher contract."""
    launcher = DaytonaSandboxLauncher()
    sandbox_id = launcher.provision("a")
    fake_daytona.sandboxes[sandbox_id].pty.attach_raises = _FakeDaytonaError("toolbox down")

    with pytest.raises(click.ClickException, match="toolbox down"):
        launcher.exec_foreground(sandbox_id, "true")


# ── capability surface ──────────────────────────────────────


def test_only_login_primitives_are_capability_gated(
    fake_daytona: _FakeDaytonaState,
) -> None:
    """
    Daytona supports the CLI bootstrap, so only the in-sandbox OAuth
    login's primitives stay gated: there is no local→sandbox port
    forwarding path, and ``stream_exec``'s sole consumer (that login)
    fails fast on the port-forward flag before ever reaching it.
    """
    launcher = DaytonaSandboxLauncher()
    assert launcher.supports_cli_bootstrap is True
    assert launcher.supports_local_port_forward is False
    with pytest.raises(SandboxCapabilityError):
        launcher.stream_exec("sbx-1", "echo hi")
    with pytest.raises(SandboxCapabilityError):
        launcher.forward_local_port("sbx-1", 8022)
