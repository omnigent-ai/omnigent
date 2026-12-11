"""Tests for :mod:`omnigent.onboarding.sandboxes.daytona`."""

from __future__ import annotations

import os
import sys
from dataclasses import dataclass, field, replace
from enum import Enum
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
    OUTBOUND_PROXY_URL_ENV_VAR,
    SANDBOX_ENV_PASSTHROUGH_ENV_VAR,
    DaytonaSandboxLauncher,
)

# ── Fake Daytona SDK ────────────────────────────────────────
#
# The Daytona SDK is an optional dependency the test environment may
# not install, and real Sandbox objects only exist server-side anyway —
# so these are hand-rolled stub classes (never MagicMock: the
# launcher's attribute access must hit explicitly defined recorders,
# not silently succeed). The fake module is injected via sys.modules so
# the launcher's function-local `import daytona` resolves to it.


class _FakeDaytonaError(Exception):
    """Stands in for ``daytona.DaytonaError`` (the SDK error base)."""


class _FakeNotFoundError(_FakeDaytonaError):
    """Stands in for ``daytona.DaytonaNotFoundError``."""


class _FakeConflictError(_FakeDaytonaError):
    """Stands in for ``daytona.DaytonaConflictError``."""


class _FakeSandboxState(Enum):
    """Stands in for the Daytona states used by lifecycle decisions."""

    STARTED = "started"
    STOPPED = "stopped"
    ARCHIVED = "archived"
    STARTING = "starting"
    RESTORING = "restoring"
    STOPPING = "stopping"
    ARCHIVING = "archiving"
    DESTROYING = "destroying"
    DESTROYED = "destroyed"
    ERROR = "error"
    BUILD_FAILED = "build_failed"


@dataclass
class _ExecCall:
    """
    One recorded ``process.exec`` invocation.

    :param command: The shell command passed.
    """

    command: str


@dataclass
class _ExecResponse:
    """
    Canned stand-in for ``daytona.ExecuteResponse``.

    :param exit_code: Exit status the toolbox reports.
    :param result: Combined stdout+stderr output.
    """

    exit_code: int
    result: str


@dataclass
class _FakePtyResult:
    """
    Canned stand-in for ``daytona.common.pty.PtyResult``.

    :param exit_code: Exit code the PTY close frame carried, or
        ``None`` when the session ended without one.
    :param error: Error message from the PTY daemon, or ``None``.
    """

    exit_code: int | None
    error: str | None = None


class _FakePtyHandle:
    """
    Recording stand-in for the SDK's ``PtyHandle``.

    :param result: The canned result ``wait`` returns.
    :param output_chunks: Byte chunks ``wait`` feeds to its
        ``on_data`` callback before returning.
    :param wait_raises: Exception ``wait`` raises instead of
        returning (models Ctrl-C during the blocking websocket read),
        or ``None`` for normal completion.
    """

    def __init__(
        self,
        result: _FakePtyResult,
        output_chunks: list[bytes] | None = None,
        wait_raises: BaseException | None = None,
    ) -> None:
        self._result = result
        self._output_chunks = output_chunks or []
        self._wait_raises = wait_raises
        self.sent_inputs: list[str] = []
        self.kill_calls: int = 0
        self.disconnect_calls: int = 0

    def send_input(self, data: str) -> None:
        """Record the input line sent to the PTY."""
        self.sent_inputs.append(data)

    def wait(self, on_data: object = None) -> _FakePtyResult:
        """Feed canned output to *on_data*, then return/raise."""
        for chunk in self._output_chunks:
            if on_data is not None:
                on_data(chunk)
        if self._wait_raises is not None:
            raise self._wait_raises
        return self._result

    def kill(self) -> None:
        """Record the kill request."""
        self.kill_calls += 1

    def disconnect(self) -> None:
        """Record the websocket teardown."""
        self.disconnect_calls += 1


class _FakeProcess:
    """Recorder for the sandbox ``process`` namespace."""

    def __init__(self) -> None:
        self.exec_calls: list[_ExecCall] = []
        # Responses handed back by successive exec() calls, in order;
        # an empty queue yields a default success response.
        self.exec_queue: list[_ExecResponse] = []
        # Exception ``exec`` raises instead of responding (models a
        # toolbox outage / stopped sandbox), or ``None`` for normal
        # execution.
        self.exec_raises: Exception | None = None
        # PTY session ids created, and the handle handed back (tests
        # configure ``pty_handle`` before calling exec_foreground).
        self.pty_session_ids: list[str] = []
        self.pty_handle: _FakePtyHandle | None = None
        # Exception ``create_pty_session`` raises (models a stopped
        # sandbox), or ``None`` for normal creation.
        self.create_pty_raises: Exception | None = None

    def exec(self, command: str) -> _ExecResponse:
        """Record the call and pop the next canned response."""
        self.exec_calls.append(_ExecCall(command=command))
        if self.exec_raises is not None:
            raise self.exec_raises
        return self.exec_queue.pop(0) if self.exec_queue else _ExecResponse(0, "")

    def create_pty_session(self, id: str) -> _FakePtyHandle:
        """Record the session id and hand back the configured handle."""
        if self.create_pty_raises is not None:
            raise self.create_pty_raises
        self.pty_session_ids.append(id)
        if self.pty_handle is None:
            self.pty_handle = _FakePtyHandle(_FakePtyResult(exit_code=0), [])
        return self.pty_handle


class _FakeFileSystem:
    """Recorder for the sandbox ``fs`` namespace."""

    def __init__(self) -> None:
        self.uploads: list[_UploadCall] = []
        # Exception ``upload_file`` raises (models a stopped sandbox /
        # toolbox outage), or ``None`` for normal upload.
        self.upload_raises: Exception | None = None

    def upload_file(self, src: str, dst: str) -> None:
        """Record the transfer."""
        if self.upload_raises is not None:
            raise self.upload_raises
        self.uploads.append(_UploadCall(src=src, dst=dst))


@dataclass
class _UploadCall:
    """
    One recorded ``fs.upload_file`` invocation.

    :param src: Local source path passed.
    :param dst: Remote destination path passed.
    """

    src: str
    dst: str


class _FakeSandbox:
    """
    Recording stand-in for a Daytona ``Sandbox`` handle.

    :param sandbox_id: The sandbox id, e.g. ``"dt-1"``.
    """

    def __init__(self, sandbox_id: str) -> None:
        self.id = sandbox_id
        self.process = _FakeProcess()
        self.fs = _FakeFileSystem()
        self.state = _FakeSandboxState.STARTED
        self.error_reason: str | None = None
        self.refresh_states: list[_FakeSandboxState] = []
        self.refresh_data_calls: int = 0
        self.start_calls: list[float | None] = []
        self.stop_calls: list[float | None] = []
        self.start_waits: list[float | None] = []
        self.stop_waits: list[float | None] = []
        self.auto_stop_interval: int = 0
        self.autostop_intervals: list[int] = []
        # Exception ``set_autostop_interval`` raises (models a
        # provider rejection), or ``None`` for normal configuration.
        self.autostop_raises: Exception | None = None
        self.activity_refreshes: int = 0
        # Exception ``refresh_activity`` raises, or ``None`` for a normal refresh.
        self.refresh_activity_raises: Exception | None = None

    def refresh_data(self) -> None:
        """Record the state refresh."""
        self.refresh_data_calls += 1
        if self.refresh_states:
            self.state = self.refresh_states.pop(0)

    def start(self, timeout: float | None = None) -> None:
        """Record the start and transition to STARTED."""
        self.start_calls.append(timeout)
        self.state = _FakeSandboxState.STARTED

    def stop(self, timeout: float | None = 60, force: bool = False) -> None:
        """Record the stop and settle it, as STOPPED by default."""
        del force
        self.stop_calls.append(timeout)
        self._settle(_FakeSandboxState.STOPPED)

    def wait_for_sandbox_start(self, timeout: float | None = 60) -> None:
        """Record the wait and settle an in-flight start, as STARTED by default."""
        self.start_waits.append(timeout)
        self._settle(_FakeSandboxState.STARTED)

    def wait_for_sandbox_stop(self, timeout: float | None = 60) -> None:
        """Record the wait and settle an in-flight stop, as STOPPED by default."""
        self.stop_waits.append(timeout)
        self._settle(_FakeSandboxState.STOPPED)

    def _settle(self, target: _FakeSandboxState) -> None:
        """Take the next scripted state, raising on failure states."""
        self.state = self.refresh_states.pop(0) if self.refresh_states else target
        if self.state in {_FakeSandboxState.ERROR, _FakeSandboxState.BUILD_FAILED}:
            raise _FakeDaytonaError(f"Sandbox {self.id} failed with state: {self.state.value}")

    def set_autostop_interval(self, interval: int) -> None:
        """Record the configured idle auto-stop interval."""
        if self.autostop_raises is not None:
            raise self.autostop_raises
        self.auto_stop_interval = interval
        self.autostop_intervals.append(interval)

    def refresh_activity(self) -> None:
        """Record a reset of the idle auto-stop timer."""
        if self.refresh_activity_raises is not None:
            raise self.refresh_activity_raises
        self.activity_refreshes += 1


@dataclass
class _CreateParams:
    """
    Options shared by image and snapshot creation.

    Field-for-field mirror of the kwargs the launcher passes — the
    real class is a Pydantic model, but the launcher only constructs
    and forwards it, so a recording dataclass keeps every value
    observable.

    :param env_vars: Injected workload env, or ``None``.
    :param labels: Sandbox labels.
    :param auto_stop_interval: Idle auto-stop minutes (0 = disabled).
    :param auto_delete_interval: Minutes a stopped sandbox lingers
        before Daytona deletes it (``None`` = provider default: never).
    :param outbound_proxy_url: Sandbox HTTP(S) proxy URL, or ``None``.
    :param secrets: Sandbox environment variable names mapped to Daytona secret names, or ``None``.
    """

    env_vars: dict[str, str] | None
    labels: dict[str, str]
    auto_stop_interval: int
    auto_delete_interval: int | None
    outbound_proxy_url: str | None
    secrets: dict[str, str] | None


@dataclass
class _ImageParams(_CreateParams):
    image: str
    resources: _FakeResources


@dataclass
class _SnapshotParams(_CreateParams):
    snapshot: str


@dataclass
class _FakeResources:
    """
    Stands in for ``daytona.Resources``.

    :param cpu: vCPU count.
    :param memory: Memory in GiB.
    :param disk: Disk in GiB, or ``None`` for Daytona's default.
    """

    cpu: int
    memory: int
    disk: int | None = None


@dataclass
class _CreateCall:
    """
    One recorded ``Daytona.create`` invocation.

    :param params: The construction params passed.
    :param timeout: Creation timeout in seconds.
    :param has_log_callback: Whether snapshot-create log streaming was
        requested.
    """

    params: _CreateParams
    timeout: float
    has_log_callback: bool


class _FakeSnapshotState(Enum):
    """Stands in for the Daytona snapshot states the launcher reads."""

    PENDING = "pending"
    ACTIVE = "active"
    INACTIVE = "inactive"
    ERROR = "error"
    BUILD_FAILED = "build_failed"
    REMOVING = "removing"


@dataclass
class _FakeSnapshot:
    """
    Stands in for a Daytona ``Snapshot``.

    :param state: The snapshot's state.
    :param error_reason: Daytona's failure reason, or ``None``.
    """

    state: _FakeSnapshotState
    error_reason: str | None = None
    name: str = "host-release"


@dataclass
class _FakeSnapshots:
    """
    Fake ``Daytona.snapshot`` service.

    :param states: States successive ``get`` calls return, front-first;
        the last one repeats.
    :param error_reason: Failure reason every returned snapshot carries.
    :param activate_calls: Snapshot names passed to ``activate``.
    :param activate_raises: Exception ``activate`` raises (models a
        refused activation), or ``None`` to start activating.
    """

    states: list[_FakeSnapshotState] = field(default_factory=lambda: [_FakeSnapshotState.ACTIVE])
    error_reason: str | None = None
    activate_calls: list[str] = field(default_factory=list)
    activate_raises: Exception | None = None
    get_count: int = 0

    def get(self, name: str) -> _FakeSnapshot:
        """Return the next recorded state for the snapshot."""
        self.get_count += 1
        state = self.states.pop(0) if len(self.states) > 1 else self.states[0]
        return _FakeSnapshot(state, self.error_reason, name)

    def activate(self, snapshot: _FakeSnapshot) -> _FakeSnapshot:
        """Record the activation request, or raise the canned refusal."""
        self.activate_calls.append(snapshot.name)
        if self.activate_raises is not None:
            raise self.activate_raises
        return _FakeSnapshot(_FakeSnapshotState.PENDING)


@dataclass
class _FakeDaytonaState:
    """
    Shared recorder the fake module writes into.

    :param create_calls: Every ``Daytona.create`` invocation.
    :param sandboxes: Live sandboxes by id (``get`` resolves here;
        absent ids raise the fake not-found error).
    :param deleted: Ids passed to ``Daytona.delete``.
    :param client_count: How many ``Daytona()`` clients were built —
        the launcher must build exactly one and reuse it.
    :param create_raises: Exception ``create`` raises instead of
        provisioning (e.g. a canned SDK authorization error), or
        ``None`` for normal creation.
    :param get_raises: Exception ``get`` raises instead of resolving a
        sandbox, or ``None`` for normal lookup.
    :param delete_raises: Exceptions successive ``delete`` calls raise
        before succeeding (popped front-first) — models the live
        "Sandbox state change in progress" conflict window.
    :param snapshots: The client's ``snapshot`` service.
    """

    create_calls: list[_CreateCall] = field(default_factory=list)
    sandboxes: dict[str, _FakeSandbox] = field(default_factory=dict)
    deleted: list[str] = field(default_factory=list)
    client_count: int = 0
    create_raises: Exception | None = None
    get_raises: Exception | None = None
    delete_raises: list[Exception] = field(default_factory=list)
    snapshots: _FakeSnapshots = field(default_factory=_FakeSnapshots)


def _install_fake_daytona(monkeypatch: pytest.MonkeyPatch) -> _FakeDaytonaState:
    """
    Inject fake ``daytona`` and ``daytona.v0`` modules into ``sys.modules``
    and return their recorder state.

    :param monkeypatch: pytest monkeypatch (restores sys.modules after
        the test).
    :returns: The state object the fake records into.
    """
    import types

    state = _FakeDaytonaState()

    class _Client:
        """Fake ``Daytona().v0`` API client."""

        def __init__(self) -> None:
            state.client_count += 1
            self.snapshot = state.snapshots

        def create(
            self,
            params: _CreateParams,
            *,
            timeout: float,
            on_snapshot_create_logs: object = None,
        ) -> _FakeSandbox:
            """Record creation and register the new sandbox."""
            if state.create_raises is not None:
                raise state.create_raises
            state.create_calls.append(
                _CreateCall(
                    params=params,
                    timeout=timeout,
                    has_log_callback=on_snapshot_create_logs is not None,
                )
            )
            sandbox = _FakeSandbox(f"dt-new-{len(state.create_calls)}")
            sandbox.auto_stop_interval = params.auto_stop_interval
            state.sandboxes[sandbox.id] = sandbox
            return sandbox

        def get(self, sandbox_id: str) -> _FakeSandbox:
            """Resolve a live sandbox or raise the not-found error."""
            if state.get_raises is not None:
                raise state.get_raises
            sandbox = state.sandboxes.get(sandbox_id)
            if sandbox is None:
                raise _FakeNotFoundError(sandbox_id)
            return sandbox

        def delete(self, sandbox: _FakeSandbox) -> None:
            """Record the deletion and drop the sandbox."""
            if state.delete_raises:
                raise state.delete_raises.pop(0)
            state.deleted.append(sandbox.id)
            state.sandboxes.pop(sandbox.id, None)

    class _RootClient:
        """Fake SDK 2.x ``daytona.Daytona``, whose ``v0`` is the v0-platform client."""

        def __init__(self) -> None:
            self.v0 = _Client()

    fake_v0 = types.ModuleType("daytona.v0")
    fake_v0.Sandbox = _FakeSandbox  # type: ignore[attr-defined]
    fake_v0.CreateSandboxFromImageParams = _ImageParams  # type: ignore[attr-defined]
    fake_v0.CreateSandboxFromSnapshotParams = _SnapshotParams  # type: ignore[attr-defined]
    fake_v0.Resources = _FakeResources  # type: ignore[attr-defined]
    fake_v0.DaytonaError = _FakeDaytonaError  # type: ignore[attr-defined]
    fake_v0.DaytonaNotFoundError = _FakeNotFoundError  # type: ignore[attr-defined]
    fake_v0.DaytonaConflictError = _FakeConflictError  # type: ignore[attr-defined]
    fake_v0.SandboxState = _FakeSandboxState  # type: ignore[attr-defined]
    fake = types.ModuleType("daytona")
    fake.Daytona = _RootClient  # type: ignore[attr-defined]
    fake.v0 = fake_v0  # type: ignore[attr-defined]
    monkeypatch.setitem(sys.modules, "daytona", fake)
    monkeypatch.setitem(sys.modules, "daytona.v0", fake_v0)
    return state


@pytest.fixture()
def fake_daytona(monkeypatch: pytest.MonkeyPatch) -> _FakeDaytonaState:
    """
    Install the fake SDK with credentials present.

    :param monkeypatch: pytest monkeypatch fixture.
    :returns: The fake's recorder state.
    """
    monkeypatch.setenv("DAYTONA_API_KEY", "dtn_test_key")
    # A developer's ambient passthrough config must not leak into tests
    # that assert the no-injection default.
    monkeypatch.delenv(SANDBOX_ENV_PASSTHROUGH_ENV_VAR, raising=False)
    monkeypatch.delenv(HOST_IMAGE_ENV_VAR, raising=False)
    monkeypatch.delenv(OUTBOUND_PROXY_URL_ENV_VAR, raising=False)
    return _install_fake_daytona(monkeypatch)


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


# ── provision ───────────────────────────────────────────────


def test_provision_defaults_official_image_and_disables_autostop(
    fake_daytona: _FakeDaytonaState,
) -> None:
    """
    A bare provision uses the official host image, DISABLES idle
    auto-stop (Daytona's 15-minute default would kill a host sitting
    between turns), injects no env, and sizes the sandbox like the
    Modal launcher.
    """
    sandbox_id = DaytonaSandboxLauncher().provision("managed-abc")

    assert sandbox_id == "dt-new-1"
    [create] = fake_daytona.create_calls
    assert isinstance(create.params, _ImageParams)
    assert create.params.image == DEFAULT_HOST_IMAGE
    # 0 = disabled; any other value re-enables the idle reaper that
    # would stop the session host mid-conversation.
    assert create.params.auto_stop_interval == 0
    assert create.params.env_vars is None
    assert create.params.outbound_proxy_url is None
    assert create.params.secrets is None
    assert create.params.labels == {"omnigent-name": "managed-abc"}
    assert create.params.resources == _FakeResources(cpu=2, memory=4, disk=None)
    # None = Daytona's default (auto-delete disabled), i.e. unchanged
    # behaviour for a deployment that configures no sizing block.
    assert create.params.auto_delete_interval is None
    # Cold creates pull + snapshot the image (minutes); the SDK's 60s
    # default only covers the warm path.
    assert create.timeout > 60
    assert create.has_log_callback is True


def test_provision_applies_configured_sizing_and_auto_delete(
    fake_daytona: _FakeDaytonaState,
) -> None:
    """
    Configured ``cpu`` / ``memory`` / ``disk`` reach ``Resources`` and
    ``auto_delete_interval`` reaches the create params for stopped-sandbox
    cleanup.
    """
    DaytonaSandboxLauncher(cpu=4, memory=8, disk=20, auto_delete_interval=60).provision(
        "managed-big"
    )

    [create] = fake_daytona.create_calls
    assert isinstance(create.params, _ImageParams)
    assert create.params.resources == _FakeResources(cpu=4, memory=8, disk=20)
    assert create.params.auto_delete_interval == 60


def test_provision_partial_sizing_keeps_defaults(fake_daytona: _FakeDaytonaState) -> None:
    """Unset sizing fields fall back to the launcher defaults."""
    DaytonaSandboxLauncher(memory=16).provision("managed-ram")

    [create] = fake_daytona.create_calls
    assert isinstance(create.params, _ImageParams)
    assert create.params.resources == _FakeResources(cpu=2, memory=16, disk=None)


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

    first, second = fake_daytona.create_calls
    assert isinstance(first.params, _ImageParams) and isinstance(second.params, _ImageParams)
    assert first.params.image == "docker.io/explicit/img:2"
    assert second.params.image == "docker.io/env/override:1"


def test_provision_from_managed_snapshot(
    fake_daytona: _FakeDaytonaState, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A snapshot launch keeps an image launch's env, proxy, secrets and lifecycle settings."""
    from omnigent.server.managed_hosts import parse_sandbox_config

    monkeypatch.setenv(HOST_IMAGE_ENV_VAR, "example.com/host:other")
    monkeypatch.setenv("HOST_SETTING", "test-value")
    monkeypatch.setenv(OUTBOUND_PROXY_URL_ENV_VAR, "https://proxy.example.com")
    config = parse_sandbox_config(
        {
            "provider": "daytona",
            "server_url": "https://server.example.com",
            "daytona": {
                "snapshot": " host-release ",
                "env": ["HOST_SETTING"],
                "auto_stop_minutes": 60,
                "auto_delete_interval": 0,
                "secrets": {"MY_API_KEY": "my-secret-name"},
            },
        }
    )
    assert config is not None
    assert config.default.launcher_factory().provision("managed") == "dt-new-1"
    [create] = fake_daytona.create_calls
    assert create.params == _SnapshotParams(
        snapshot="host-release",
        env_vars={
            "HOST_SETTING": "test-value",
            "OMNIGENT_RUNNER_ENV_PASSTHROUGH": (
                "HTTP_PROXY,HTTPS_PROXY,NO_PROXY,http_proxy,https_proxy,no_proxy,"
                "SSL_CERT_FILE,NODE_EXTRA_CA_CERTS,REQUESTS_CA_BUNDLE,CURL_CA_BUNDLE,GIT_SSL_CAINFO"
            ),
        },
        outbound_proxy_url="https://proxy.example.com",
        secrets={"MY_API_KEY": "my-secret-name"},
        labels={"omnigent-name": "managed"},
        auto_stop_interval=60,
        auto_delete_interval=0,
    )
    assert not create.has_log_callback
    assert fake_daytona.snapshots.activate_calls == []
    assert fake_daytona.snapshots.get_count == 0


@pytest.mark.parametrize(
    "activate_raises",
    [None, RuntimeError("already activating")],
    ids=["activated", "activated-concurrently"],
)
def test_provision_activates_an_inactive_snapshot_first(
    fake_daytona: _FakeDaytonaState,
    monkeypatch: pytest.MonkeyPatch,
    activate_raises: Exception | None,
) -> None:
    """
    Daytona deactivates a snapshot after two weeks unused and refuses to
    create from it; provision activates it (or finds that a concurrent
    launch did) and creates once it is active.
    """
    ticks = iter([0.0])
    monkeypatch.setattr(
        "omnigent.onboarding.sandboxes.daytona.time.monotonic", lambda: next(ticks, 840.0)
    )
    monkeypatch.setattr("omnigent.onboarding.sandboxes.daytona.time.sleep", lambda _s: None)
    fake_daytona.snapshots.states = [
        _FakeSnapshotState.INACTIVE,
        _FakeSnapshotState.PENDING,
        _FakeSnapshotState.ACTIVE,
    ]
    fake_daytona.snapshots.activate_raises = activate_raises

    launcher = DaytonaSandboxLauncher(snapshot="host-release")
    launcher.bind_snapshot_reactivation(lambda: True)
    launcher.provision("managed")

    assert fake_daytona.snapshots.activate_calls == ["host-release"]
    [create] = fake_daytona.create_calls
    assert isinstance(create.params, _SnapshotParams)
    assert create.params.snapshot == "host-release"
    assert create.timeout == 60.0


class _FakeApiError(Exception):
    """Stands in for the raw API error ``Snapshot.activate`` raises, JSON body included."""

    def __init__(self, body: str) -> None:
        super().__init__("(400) Bad Request")
        self.body = body


@pytest.mark.parametrize(
    ("states", "activate_raises", "expected"),
    [
        (
            [_FakeSnapshotState.INACTIVE],
            _FakeApiError('{"statusCode": 400, "message": "Deactivation is still in progress."}'),
            "Could not activate Daytona snapshot 'host-release': "
            "Deactivation is still in progress.$",
        ),
        (
            [_FakeSnapshotState.INACTIVE],
            RuntimeError("connection reset"),
            "Could not activate Daytona snapshot 'host-release': connection reset",
        ),
        ([_FakeSnapshotState.ERROR], None, "is in state 'error': image pull failed"),
        ([_FakeSnapshotState.BUILD_FAILED], None, "is in state 'build_failed': image pull failed"),
        ([_FakeSnapshotState.REMOVING], None, "is in state 'removing': image pull failed"),
        ([_FakeSnapshotState.PENDING], None, "Timed out waiting for Daytona snapshot"),
        ([_FakeSnapshotState.ACTIVE], None, "Timed out waiting for Daytona snapshot"),
    ],
    ids=[
        "activation-refused",
        "activation-failed",
        "failed-state",
        "build-failed",
        "removing",
        "never-active",
        "active-too-late",
    ],
)
def test_provision_fails_loud_on_an_unusable_snapshot(
    fake_daytona: _FakeDaytonaState,
    monkeypatch: pytest.MonkeyPatch,
    states: list[_FakeSnapshotState],
    activate_raises: Exception | None,
    expected: str,
) -> None:
    """A snapshot that cannot become active fails the launch with its reason, before any create."""
    now = 0.0

    def sleep(seconds: float) -> None:
        nonlocal now
        assert seconds == 0.5
        now += seconds

    ticks = iter([0.0, 0.0])
    if states == [_FakeSnapshotState.PENDING]:
        now = 899.5
    elif states == [_FakeSnapshotState.ACTIVE]:
        now = 900.0
    monkeypatch.setattr(
        "omnigent.onboarding.sandboxes.daytona.time.monotonic", lambda: next(ticks, now)
    )
    monkeypatch.setattr("omnigent.onboarding.sandboxes.daytona.time.sleep", sleep)
    fake_daytona.snapshots.states = states
    fake_daytona.snapshots.error_reason = "image pull failed"
    fake_daytona.snapshots.activate_raises = activate_raises

    launcher = DaytonaSandboxLauncher(snapshot="host-release")
    launcher.bind_snapshot_reactivation(lambda: True)
    with pytest.raises(click.ClickException, match=expected):
        launcher.provision("managed")
    assert fake_daytona.snapshots.get_count == (2 if activate_raises else 1)
    assert fake_daytona.create_calls == []


def test_live_disable_stops_snapshot_polling(
    fake_daytona: _FakeDaytonaState, monkeypatch: pytest.MonkeyPatch
) -> None:
    from omnigent.server.managed_hosts import build_owner_launcher, parse_sandbox_config

    config = parse_sandbox_config(
        {
            "provider": "daytona",
            "server_url": "https://example.com",
            "daytona": {"snapshot": "host-release"},
        }
    )
    assert config is not None
    enabled = True

    def disable(_seconds: float) -> None:
        nonlocal enabled
        enabled = False

    config = replace(config, daytona_snapshot_reactivation=lambda: enabled)
    launcher = build_owner_launcher(config.default, config, "owner")
    fake_daytona.snapshots.states = [_FakeSnapshotState.PENDING, _FakeSnapshotState.ACTIVE]
    monkeypatch.setattr("omnigent.onboarding.sandboxes.daytona.time.sleep", disable)
    with pytest.raises(click.ClickException, match="Reactivation disabled"):
        launcher.provision("managed")
    assert fake_daytona.snapshots.get_count == 1
    assert not fake_daytona.snapshots.activate_calls
    assert not fake_daytona.create_calls


def test_provision_outbound_proxy_url_from_server_env(
    fake_daytona: _FakeDaytonaState, monkeypatch: pytest.MonkeyPatch
) -> None:
    """
    Daytona receives the upstream URL. Runners inherit the sandbox gateway address.
    """
    proxy_url = "https://user:pass@proxy.example.com:28431"
    monkeypatch.setenv(OUTBOUND_PROXY_URL_ENV_VAR, proxy_url)

    DaytonaSandboxLauncher().provision("a")

    [create] = fake_daytona.create_calls
    assert create.params.outbound_proxy_url == proxy_url
    gateway_url = "http://gateway.example:18080"
    daytona_proxy_env = {
        "HTTP_PROXY": gateway_url,
        "HTTPS_PROXY": gateway_url,
        "NO_PROXY": "localhost,127.0.0.1,::1",
    }
    runner_env = _build_runner_env(
        {**(create.params.env_vars or {}), **daytona_proxy_env},
        server_url="https://omnigent.example.com",
        runner_id="runner_abc",
        binding_token="tok",
        workspace="/home/daytona/workspace",
        parent_pid=42,
    )
    assert {name: runner_env.get(name) for name in daytona_proxy_env} == daytona_proxy_env
    assert proxy_url not in runner_env.values()


def test_provision_outbound_proxy_url_empty_string_treated_as_unset(
    fake_daytona: _FakeDaytonaState, monkeypatch: pytest.MonkeyPatch
) -> None:
    """An empty server env proxy URL is treated as unset."""
    monkeypatch.setenv(OUTBOUND_PROXY_URL_ENV_VAR, "")

    DaytonaSandboxLauncher().provision("a")

    [create] = fake_daytona.create_calls
    assert create.params.outbound_proxy_url is None
    assert create.params.env_vars is None


def test_provision_secrets_forwarded_to_create(
    fake_daytona: _FakeDaytonaState, monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    """The mounted placeholder and proxy settings survive the host and OpenCode filters."""
    DaytonaSandboxLauncher(secrets={"OPENAI_API_KEY": "my-secret-name"}).provision("a")

    [create] = fake_daytona.create_calls
    assert create.params.secrets == {"OPENAI_API_KEY": "my-secret-name"}
    assert create.params.env_vars is not None
    secret_env = {
        "OPENAI_API_KEY": "dtn_secret_example",
        "HTTPS_PROXY": "http://proxy.example:8080",
        "NODE_EXTRA_CA_CERTS": "/etc/example/ca.pem",
        "SSL_CERT_FILE": "/etc/example/ca-bundle.pem",
    }
    runner_env = _build_runner_env(
        create.params.env_vars | secret_env | {"UNRELATED_VALUE": "host-only"},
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
        ("", {"MY_API_KEY": "my-secret-name"}),
        ("https://proxy.example", None),
        ("https://proxy.example", {"MY_API_KEY": "my-secret-name"}),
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
    assert create.params.env_vars == {
        "OMNIGENT_RUNNER_ENV_PASSTHROUGH": (
            "MY_API_KEY,HTTP_PROXY,HTTPS_PROXY,NO_PROXY,http_proxy,https_proxy,no_proxy,"
            "SSL_CERT_FILE,NODE_EXTRA_CA_CERTS,REQUESTS_CA_BUNDLE,CURL_CA_BUNDLE,GIT_SSL_CAINFO"
        )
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
    assert create.params.env_vars == {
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
    assert create.params.env_vars == {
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
    error" — this is exactly how a real "Organization is suspended:
    Please verify your email address" rejection reached a user as
    noise during live verification.
    """
    fake_daytona.create_raises = _FakeDaytonaError(
        "Failed to create sandbox: Organization is suspended"
    )

    with pytest.raises(click.ClickException, match="Organization is suspended"):
        DaytonaSandboxLauncher().provision("a")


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
        if value is None:
            monkeypatch.delenv(name, raising=False)
        else:
            monkeypatch.setenv(name, value)
    launcher = DaytonaSandboxLauncher()

    if refused:
        with pytest.raises(click.ClickException, match=r"Omnigent 0\.25"):
            launcher.provision("a")
        assert fake_daytona.client_count == 0
    else:
        assert launcher.provision("a") == "dt-new-1"


@pytest.mark.parametrize(
    "v0_installed", [False, True], ids=["sdk-0.x", "sdk-2.x-without-v0-extra"]
)
def test_missing_v0_namespace_gives_install_hint(
    fake_daytona: _FakeDaytonaState, monkeypatch: pytest.MonkeyPatch, v0_installed: bool
) -> None:
    """SDK 0.x has no ``daytona.v0``; SDK 2.x without the extra fails on first use."""
    import types

    if v0_installed:
        unusable = types.ModuleType("daytona.v0")

        def _missing_extra(name: str) -> object:
            raise ImportError(f'The v0 namespace needs the "v0-sdk" extra ({name})')

        unusable.__getattr__ = _missing_extra  # type: ignore[method-assign]
        monkeypatch.setitem(sys.modules, "daytona.v0", unusable)
    else:
        monkeypatch.setitem(sys.modules, "daytona.v0", None)

    with pytest.raises(click.ClickException, match=r"omnigent\[daytona\]"):
        DaytonaSandboxLauncher().provision("a")
    assert fake_daytona.create_calls == []


# ── run ─────────────────────────────────────────────────────


def test_run_returns_combined_output_as_stdout(fake_daytona: _FakeDaytonaState) -> None:
    """
    Daytona merges the output streams; the combined text lands in
    ``stdout`` with ``stderr`` empty (the documented merged-streams
    convention of ``RemoteCommandResult``).
    """
    launcher = DaytonaSandboxLauncher()
    sandbox_id = launcher.provision("a")
    fake_daytona.sandboxes[sandbox_id].process.exec_queue.append(_ExecResponse(0, "/root\n"))

    result = launcher.run(sandbox_id, 'printf %s "$HOME"')

    assert result.returncode == 0
    assert result.stdout == "/root\n"
    assert result.stderr == ""
    [call] = fake_daytona.sandboxes[sandbox_id].process.exec_calls
    assert call.command == 'printf %s "$HOME"'


def test_run_check_raises_on_nonzero_exit(fake_daytona: _FakeDaytonaState) -> None:
    """
    ``check=True`` (the managed flow's default) raises with the
    command named; ``check=False`` returns the failure for the caller
    to inspect.
    """
    launcher = DaytonaSandboxLauncher()
    sandbox_id = launcher.provision("a")
    sandbox = fake_daytona.sandboxes[sandbox_id]
    sandbox.process.exec_queue.append(_ExecResponse(1, "boom"))
    sandbox.process.exec_queue.append(_ExecResponse(1, "boom"))

    with pytest.raises(click.ClickException, match="exit 1"):
        launcher.run(sandbox_id, "false")
    result = launcher.run(sandbox_id, "false", check=False)
    assert result.returncode == 1
    assert result.stdout == "boom"


def test_run_wraps_sdk_errors_with_provider_reason(
    fake_daytona: _FakeDaytonaState,
) -> None:
    """
    ``run`` wraps SDK exec failures as launcher-contract
    ClickExceptions carrying the provider's reason — same posture as
    the (tested) provision wrap. A raw SDK exception here would fall
    through the managed flow's generic except as an opaque "internal
    error" when, e.g., the toolbox is down or the sandbox stopped
    mid-command.
    """
    launcher = DaytonaSandboxLauncher()
    sandbox_id = launcher.provision("a")
    fake_daytona.sandboxes[sandbox_id].process.exec_raises = _FakeDaytonaError(
        "toolbox unavailable"
    )

    with pytest.raises(click.ClickException, match="toolbox unavailable"):
        launcher.run(sandbox_id, "true")


def test_run_unknown_sandbox_fails_with_hint(fake_daytona: _FakeDaytonaState) -> None:
    """
    A vanished sandbox surfaces as a clear error naming the id — the
    shape the managed-relaunch machinery logs when generation N died.
    """
    with pytest.raises(click.ClickException, match="dt-gone"):
        DaytonaSandboxLauncher().run("dt-gone", "true")


# ── terminate ───────────────────────────────────────────────


def test_terminate_deletes_and_is_idempotent(fake_daytona: _FakeDaytonaState) -> None:
    """
    Terminate deletes the sandbox; terminating an unknown id is a
    no-op success (cleanup paths race the provider's own deletion).
    """
    launcher = DaytonaSandboxLauncher()
    sandbox_id = launcher.provision("a")

    launcher.terminate(sandbox_id)
    assert fake_daytona.deleted == [sandbox_id]

    # Second terminate: already gone → swallow, not raise.
    launcher.terminate(sandbox_id)
    assert fake_daytona.deleted == [sandbox_id]


def test_terminate_retries_state_change_conflicts(
    fake_daytona: _FakeDaytonaState, monkeypatch: pytest.MonkeyPatch
) -> None:
    """
    A delete racing another state change retries until it lands.

    Observed live: a second terminate while the first deletion was
    still settling raised ``DaytonaConflictError: Sandbox state change
    in progress``. Two cleanup paths can genuinely overlap
    (launch-failure cleanup vs session delete), so terminate must ride
    out the conflict window rather than surface it.
    """
    monkeypatch.setattr("omnigent.onboarding.sandboxes.daytona._TERMINATE_CONFLICT_BACKOFF_S", 0.0)
    launcher = DaytonaSandboxLauncher()
    sandbox_id = launcher.provision("a")
    # First two attempts conflict; the third (final allowed attempt)
    # succeeds — exercising the full retry budget.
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
    # Nothing recorded as deleted — every attempt conflicted.
    assert fake_daytona.deleted == []


# ── attach / keep_alive ─────────────────────────────────────


def test_attach_starts_stopped_sandbox(fake_daytona: _FakeDaytonaState) -> None:
    """
    Attaching to a stopped sandbox starts it — unlike Modal, a stopped
    Daytona sandbox is restartable, so attach must recover it instead
    of rejecting it.
    """
    launcher = DaytonaSandboxLauncher()
    sandbox_id = launcher.provision("a")
    sandbox = fake_daytona.sandboxes[sandbox_id]
    sandbox.state = _FakeSandboxState.STOPPED

    launcher.attach(sandbox_id)

    # State was refreshed before the decision (a cached handle's state
    # is stale) and exactly one start was issued.
    assert sandbox.refresh_data_calls == 1
    assert sandbox.start_calls == [900.0]


def test_attach_running_sandbox_skips_start(fake_daytona: _FakeDaytonaState) -> None:
    """
    A sandbox already STARTED attaches without a start call — issuing
    one anyway would be a pointless state-change request the provider
    may reject as a conflict.
    """
    launcher = DaytonaSandboxLauncher()
    sandbox_id = launcher.provision("a")

    launcher.attach(sandbox_id)

    assert fake_daytona.sandboxes[sandbox_id].start_calls == []


def test_attach_unknown_sandbox_fails_with_hint(fake_daytona: _FakeDaytonaState) -> None:
    """A vanished sandbox surfaces as a clear error naming the id."""
    with pytest.raises(click.ClickException, match="dt-gone"):
        DaytonaSandboxLauncher().attach("dt-gone")


def test_capabilities_advertise_resumable_sandboxes(fake_daytona: _FakeDaytonaState) -> None:
    """Managed wake calls the provider resume path instead of replacing the sandbox."""
    assert DaytonaSandboxLauncher().capabilities.resume_stopped


def test_resume_waits_for_archive_in_progress(fake_daytona: _FakeDaytonaState) -> None:
    """A wake racing an archive waits for persistence before restoring it."""
    launcher = DaytonaSandboxLauncher()
    sandbox_id = launcher.provision("a")
    sandbox = fake_daytona.sandboxes[sandbox_id]
    sandbox.state = _FakeSandboxState.ARCHIVING
    sandbox.refresh_states = [_FakeSandboxState.ARCHIVED]

    launcher.resume(sandbox_id)

    assert sandbox.start_calls == [900.0]


def test_resume_deleted_sandbox_requests_recreation(fake_daytona: _FakeDaytonaState) -> None:
    """Definitive absence enters the shared fresh-generation fallback."""
    with pytest.raises(SandboxGoneError, match="dt-gone"):
        DaytonaSandboxLauncher().resume("dt-gone")


def test_resume_provider_failure_does_not_request_replacement(
    fake_daytona: _FakeDaytonaState,
) -> None:
    """A provider outage preserves a workspace that may still exist."""
    fake_daytona.get_raises = _FakeDaytonaError("provider unavailable")

    with pytest.raises(click.ClickException, match="provider unavailable") as exc:
        DaytonaSandboxLauncher().resume("dt-unknown")

    assert not isinstance(exc.value, SandboxGoneError)


def test_stop_parks_sandbox_for_in_place_resume(fake_daytona: _FakeDaytonaState) -> None:
    """Parking stops compute without deleting, so a later resume reuses the workspace."""
    launcher = DaytonaSandboxLauncher()
    sandbox_id = launcher.provision("a")
    sandbox = fake_daytona.sandboxes[sandbox_id]

    launcher.stop(sandbox_id)

    assert len(sandbox.stop_calls) == 1
    assert sandbox.state is _FakeSandboxState.STOPPED
    assert fake_daytona.deleted == []

    launcher.resume(sandbox_id)

    assert sandbox.start_calls == [900.0]


@pytest.mark.parametrize(
    ("state", "refresh_states", "start_waits", "stop_waits", "stop_calls"),
    [
        (_FakeSandboxState.STARTED, [], [], [], [900.0]),
        (_FakeSandboxState.STOPPED, [], [], [], []),
        (_FakeSandboxState.ARCHIVED, [], [], [], []),
        (_FakeSandboxState.STOPPING, [], [], [900.0], []),
        (_FakeSandboxState.ARCHIVING, [_FakeSandboxState.ARCHIVED], [], [], []),
        (_FakeSandboxState.STARTING, [], [900.0], [], [900.0]),
        (_FakeSandboxState.RESTORING, [], [900.0], [], [900.0]),
    ],
)
def test_stop_settles_each_state_without_conflicting_transitions(
    fake_daytona: _FakeDaytonaState,
    state: _FakeSandboxState,
    refresh_states: list[_FakeSandboxState],
    start_waits: list[float],
    stop_waits: list[float],
    stop_calls: list[float],
) -> None:
    """Parked sandboxes are left alone, and an in-flight start finishes before the stop."""
    launcher = DaytonaSandboxLauncher()
    sandbox_id = launcher.provision("a")
    sandbox = fake_daytona.sandboxes[sandbox_id]
    sandbox.state = state
    sandbox.refresh_states = list(refresh_states)

    launcher.stop(sandbox_id)

    assert sandbox.start_waits == start_waits
    assert sandbox.stop_waits == stop_waits
    assert sandbox.stop_calls == stop_calls
    assert sandbox.state in {_FakeSandboxState.STOPPED, _FakeSandboxState.ARCHIVED}
    assert sandbox.start_calls == []
    assert fake_daytona.deleted == []


@pytest.mark.parametrize(
    ("state", "settled", "message", "gone", "stop_calls"),
    [
        (
            _FakeSandboxState.STARTED,
            _FakeSandboxState.DESTROYED,
            "no longer exists",
            True,
            [900.0],
        ),
        (
            _FakeSandboxState.STARTED,
            _FakeSandboxState.ERROR,
            "failed with state: error",
            False,
            [900.0],
        ),
        (_FakeSandboxState.STOPPING, _FakeSandboxState.DESTROYED, "no longer exists", True, []),
        (
            _FakeSandboxState.STOPPING,
            _FakeSandboxState.ERROR,
            "failed with state: error",
            False,
            [],
        ),
        (_FakeSandboxState.ARCHIVING, _FakeSandboxState.ERROR, "in state 'error'", False, []),
        (_FakeSandboxState.ARCHIVING, _FakeSandboxState.DESTROYED, "no longer exists", True, []),
        (
            _FakeSandboxState.STARTING,
            _FakeSandboxState.ERROR,
            "failed with state: error",
            False,
            [],
        ),
    ],
)
def test_stop_reports_a_transition_that_settles_unusable(
    fake_daytona: _FakeDaytonaState,
    state: _FakeSandboxState,
    settled: _FakeSandboxState,
    message: str,
    gone: bool,
    stop_calls: list[float],
) -> None:
    """A stop or wait ending in failure or deletion raises instead of reporting it parked."""
    launcher = DaytonaSandboxLauncher()
    sandbox_id = launcher.provision("a")
    sandbox = fake_daytona.sandboxes[sandbox_id]
    sandbox.state = state
    sandbox.refresh_states = [settled]

    with pytest.raises(click.ClickException, match=message) as exc:
        launcher.stop(sandbox_id)

    assert isinstance(exc.value, SandboxGoneError) is gone
    assert sandbox.stop_calls == stop_calls
    assert fake_daytona.deleted == []


@pytest.mark.parametrize("transition", ["resume", "stop"])
@pytest.mark.parametrize(
    ("state", "message", "gone"),
    [
        (_FakeSandboxState.ERROR, "in state 'error': disk quota exceeded", False),
        (_FakeSandboxState.BUILD_FAILED, "in state 'build_failed'", False),
        (_FakeSandboxState.DESTROYING, "being deleted; retry later", False),
        (_FakeSandboxState.DESTROYED, "no longer exists", True),
    ],
)
def test_unusable_states_block_start_and_stop(
    fake_daytona: _FakeDaytonaState,
    transition: str,
    state: _FakeSandboxState,
    message: str,
    gone: bool,
) -> None:
    """Failed or deleting sandboxes get a diagnosis, and only definitive deletion is gone."""
    launcher = DaytonaSandboxLauncher()
    sandbox_id = launcher.provision("a")
    sandbox = fake_daytona.sandboxes[sandbox_id]
    sandbox.state = state
    if state is _FakeSandboxState.ERROR:
        sandbox.error_reason = "disk quota exceeded"

    with pytest.raises(click.ClickException, match=message) as exc:
        getattr(launcher, transition)(sandbox_id)

    assert isinstance(exc.value, SandboxGoneError) is gone
    assert sandbox.start_calls == []
    assert sandbox.stop_calls == []
    assert fake_daytona.deleted == []


def test_stop_distinguishes_deleted_sandbox_from_provider_failure(
    fake_daytona: _FakeDaytonaState,
) -> None:
    """A missing sandbox is gone; a provider outage keeps the binding for a retry."""
    with pytest.raises(SandboxGoneError, match="dt-gone"):
        DaytonaSandboxLauncher().stop("dt-gone")

    fake_daytona.get_raises = _FakeDaytonaError("provider unavailable")
    with pytest.raises(
        click.ClickException,
        match="Could not stop Daytona sandbox 'dt-unknown': provider unavailable",
    ) as exc:
        DaytonaSandboxLauncher().stop("dt-unknown")

    assert not isinstance(exc.value, SandboxGoneError)


def test_keep_alive_disables_autostop(fake_daytona: _FakeDaytonaState) -> None:
    """
    keep_alive re-asserts the disabled idle auto-stop (interval 0) —
    it matters for attached sandboxes created outside this flow, whose
    15-minute default would kill a host sitting between turns.
    """
    launcher = DaytonaSandboxLauncher()
    sandbox_id = launcher.provision("a")

    assert launcher.keep_alive(sandbox_id) is None

    # 0 = disabled; any other value re-enables the idle reaper.
    assert fake_daytona.sandboxes[sandbox_id].autostop_intervals == [0]
    assert fake_daytona.sandboxes[sandbox_id].activity_refreshes == 0


def test_keep_alive_soft_fails_on_provider_rejection(
    fake_daytona: _FakeDaytonaState, capsys: pytest.CaptureFixture[str]
) -> None:
    """
    A rejected auto-stop setting warns instead of aborting — the base
    contract says keep_alive is soft-fail, since the bootstrap can
    proceed (the host just risks idle-stop later).
    """
    launcher = DaytonaSandboxLauncher()
    sandbox_id = launcher.provision("a")
    fake_daytona.sandboxes[sandbox_id].autostop_raises = _FakeDaytonaError("nope")

    # Must not raise; False tells the managed keepalive loop the call failed.
    assert launcher.keep_alive(sandbox_id) is False

    # The warning names the failure so the user knows the idle-stop
    # risk exists; silence would hide it until the host vanished.
    assert "could not disable idle auto-stop" in capsys.readouterr().out


def test_auto_stop_minutes_lets_idle_sandboxes_stop(fake_daytona: _FakeDaytonaState) -> None:
    """
    With ``auto_stop_minutes`` set, sandboxes are created with that idle
    auto-stop, and keep_alive resets the idle timer instead of disabling it.
    """
    launcher = DaytonaSandboxLauncher(auto_stop_minutes=60)
    sandbox_id = launcher.provision("a")

    assert launcher.keep_alive(sandbox_id) is None

    [create] = fake_daytona.create_calls
    assert create.params.auto_stop_interval == 60
    sandbox = fake_daytona.sandboxes[sandbox_id]
    assert sandbox.activity_refreshes == 1
    assert sandbox.autostop_intervals == []


@pytest.mark.parametrize(("existing", "expected"), [(20, 60), (75, 75), (0, 0)])
def test_keep_alive_protects_existing_auto_stop_after_cadence_change(
    fake_daytona: _FakeDaytonaState, monkeypatch: pytest.MonkeyPatch, existing: int, expected: int
) -> None:
    """A slower keepalive extends only positive timers below the new safety floor."""
    monkeypatch.setenv("OMNIGENT_MANAGED_KEEPALIVE_INTERVAL_S", "1800")
    launcher = DaytonaSandboxLauncher(auto_stop_minutes=90)
    sandbox_id = launcher.provision("a")
    # The provider's effective timer can differ from the launcher's cached handle.
    sandbox = _FakeSandbox(sandbox_id)
    sandbox.auto_stop_interval = existing
    fake_daytona.sandboxes[sandbox_id] = sandbox

    assert launcher.keep_alive(sandbox_id) is None
    assert sandbox.auto_stop_interval == expected
    assert sandbox.activity_refreshes == 1


def test_auto_stop_keep_alive_soft_fails_on_refresh_rejection(
    fake_daytona: _FakeDaytonaState, capsys: pytest.CaptureFixture[str]
) -> None:
    """A rejected activity refresh warns and reports ``False`` instead of raising."""
    launcher = DaytonaSandboxLauncher(auto_stop_minutes=60)
    sandbox_id = launcher.provision("a")
    fake_daytona.sandboxes[sandbox_id].refresh_activity_raises = _FakeDaytonaError("nope")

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
    The foreground attach sends the command into a fresh PTY session
    (TERM forced for tmux, ``exec`` so the PTY's exit code is the
    command's), echoes its output locally, and returns the exit code.
    """
    launcher = DaytonaSandboxLauncher()
    sandbox_id = launcher.provision("a")
    process = fake_daytona.sandboxes[sandbox_id].process
    process.pty_handle = _FakePtyHandle(
        _FakePtyResult(exit_code=7), output_chunks=[b"host registered\r\n"]
    )

    returncode = launcher.exec_foreground(sandbox_id, "omnigent host --server u")

    assert returncode == 7
    # One fresh session per call — a fixed id would collide with the
    # provider's "session id already in use" error on reconnect.
    assert len(process.pty_session_ids) == 1
    # exec replaces the PTY shell so the close frame carries the
    # command's own exit code; TERM is required for tmux-spawning
    # harnesses downstream.
    assert process.pty_handle.sent_inputs == [
        "TERM=xterm-256color exec omnigent host --server u\n"
    ]
    # Remote output reached the local terminal — a silent foreground
    # attach would hide the host's registration banner and errors.
    assert "host registered" in capsys.readouterr().out
    # The websocket is released even on the happy path.
    assert process.pty_handle.disconnect_calls == 1


def test_exec_foreground_kills_remote_on_interrupt(fake_daytona: _FakeDaytonaState) -> None:
    """
    Ctrl-C during the blocking PTY read kills the remote process and
    re-raises — otherwise a detached `omnigent host` would keep the
    sandbox registered with a dead terminal.
    """
    launcher = DaytonaSandboxLauncher()
    sandbox_id = launcher.provision("a")
    process = fake_daytona.sandboxes[sandbox_id].process
    process.pty_handle = _FakePtyHandle(
        _FakePtyResult(exit_code=None), output_chunks=[], wait_raises=KeyboardInterrupt()
    )

    with pytest.raises(KeyboardInterrupt):
        launcher.exec_foreground(sandbox_id, "omnigent host --server u")

    # The remote process was killed AND the websocket released — a
    # missing kill leaves the host running headless; a missing
    # disconnect leaks the pooled connection.
    assert process.pty_handle.kill_calls == 1
    assert process.pty_handle.disconnect_calls == 1


def test_exec_foreground_missing_exit_code_fails_loud(
    fake_daytona: _FakeDaytonaState,
) -> None:
    """
    A PTY that ends without an exit code (websocket drop) raises with
    the daemon's error instead of inventing a status — connect treats
    the return value as the remote command's outcome.
    """
    launcher = DaytonaSandboxLauncher()
    sandbox_id = launcher.provision("a")
    fake_daytona.sandboxes[sandbox_id].process.pty_handle = _FakePtyHandle(
        _FakePtyResult(exit_code=None, error="connection reset")
    )

    with pytest.raises(click.ClickException, match="connection reset"):
        launcher.exec_foreground(sandbox_id, "omnigent host --server u")


def test_exec_foreground_wraps_pty_create_errors(fake_daytona: _FakeDaytonaState) -> None:
    """
    A PTY session that can't be created (stopped sandbox) surfaces the
    provider's reason through the launcher contract.
    """
    launcher = DaytonaSandboxLauncher()
    sandbox_id = launcher.provision("a")
    fake_daytona.sandboxes[sandbox_id].process.create_pty_raises = _FakeDaytonaError(
        "sandbox stopped"
    )

    with pytest.raises(click.ClickException, match="sandbox stopped"):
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
        launcher.stream_exec("dt-1", "echo hi")
    with pytest.raises(SandboxCapabilityError):
        launcher.forward_local_port("dt-1", 8022)
