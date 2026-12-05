"""
Daytona sandbox launcher.

Implements the managed-launch subset of
:class:`~omnigent.onboarding.sandboxes.base.SandboxLauncher` for
`Daytona <https://www.daytona.io>`_ sandboxes. This module ships in the
OSS build; the Daytona SDK itself is an optional dependency
(``pip install 'omnigent[daytona]'``) imported lazily, so the provider
can be listed and the module probed without it.

Supports both server-managed hosts (``host_type="managed"`` sessions —
``prepare`` / ``provision`` / ``run`` / ``terminate``) and the CLI
bootstrap flow (``omnigent sandbox create`` / ``connect`` — file
shipping via the SDK's filesystem API, foreground attach via a PTY
session). The one unimplemented primitive is ``stream_exec``: its only
consumer is the in-sandbox App OAuth login, which requires
local-to-sandbox port forwarding that Daytona doesn't have — the flow
fails fast on :attr:`SandboxLauncher.supports_local_port_forward`
before ``stream_exec`` would ever run.

Platform notes that shape this launcher:

- **No hard lifetime cap, but idle auto-stop.** Daytona stops sandboxes
  after 15 idle minutes BY DEFAULT — fatal for a session host that may
  sit between turns — so :meth:`DaytonaSandboxLauncher.provision`
  disables auto-stop unless ``sandbox.daytona.auto_stop_minutes`` opts in
  to a longer idle stop, which :meth:`DaytonaSandboxLauncher.keep_alive`
  pushes back while the runner works. Sandboxes then live until the
  session is deleted or they are stopped, by that idle stop, out-of-band
  or through :meth:`DaytonaSandboxLauncher.stop`. Stopped and archived
  sandboxes wake in place; the dead-sandbox relaunch path replaces one
  that was deleted.
- **Workload env rides sandbox creation.** Plaintext values are injected
  as literal ``env_vars``, resolved BY NAME from the server process
  environment (``sandbox.daytona.env`` config /
  :data:`SANDBOX_ENV_PASSTHROUGH_ENV_VAR`) so values never live in the
  server config file. ``sandbox.daytona.secrets`` is the alternative for
  credentials that must not be readable as plaintext in the sandbox:
  Daytona injects placeholders, and its egress proxy substitutes the values
  in HTTPS request headers to allowed hosts. Only requests sent through
  that proxy are substituted, so runners also receive its proxy and CA settings.
- **No inbound port forwarding.** Daytona preview links expose sandbox
  ports publicly but provide no local→sandbox path, so
  ``supports_local_port_forward`` stays ``False``.
"""

from __future__ import annotations

import json
import math
import os
import time
import uuid
from collections.abc import Callable, Sequence
from typing import TYPE_CHECKING, ClassVar, TypedDict

import click

from omnigent.inner import ui
from omnigent.onboarding.sandboxes.base import (
    DEFAULT_HOST_IMAGE,
    RemoteCommandResult,
    SandboxGoneError,
    SandboxLauncher,
    host_image_wheel_install_command,
    resolve_managed_keepalive_interval_s,
)
from omnigent.onboarding.sandboxes.types import SandboxCapabilities
from omnigent.server.feature_flags import Feature, deployment_gate_enabled

if TYPE_CHECKING:
    from pathlib import Path

    from daytona.v0 import Sandbox as DaytonaSandbox
    from daytona.v0._sync.daytona import Daytona as DaytonaClient
    from daytona.v0.handle.pty_handle import PtyHandle


# ── Constants ──────────────────────────────────────────

HOST_IMAGE_ENV_VAR: str = "OMNIGENT_DAYTONA_HOST_IMAGE"
"""Environment variable overriding
:data:`~omnigent.onboarding.sandboxes.base.DEFAULT_HOST_IMAGE` for
Daytona sandboxes, e.g. an org-internal copy of the host image
(``ghcr.io/<your-org>/omnigent-host:latest``)."""

SANDBOX_ENV_PASSTHROUGH_ENV_VAR: str = "OMNIGENT_DAYTONA_SANDBOX_ENV"
"""Environment variable naming (comma-separated) the SERVER-process
environment variables whose values are injected into every sandbox this
launcher creates — typically the harness LLM credentials
(``ANTHROPIC_API_KEY``, ``OPENAI_API_KEY``, gateway base URLs, …) and
``GIT_TOKEN`` that the in-sandbox host forwards to runners. Names, not
values: the values are read from the server's own environment at
provision time, so secrets never live in config files. The server's
managed-host config (``sandbox.daytona.env``) takes precedence when
set."""

OUTBOUND_PROXY_URL_ENV_VAR: str = "DAYTONA_OUTBOUND_PROXY_URL"
"""Server-process environment variable holding the proxy URL that created
sandboxes route their HTTP(S) traffic through, e.g.
``https://user:pass@proxy.example.com:28431``. An env var, not config, because
the URL can embed credentials. Daytona sets ``HTTP_PROXY`` and ``HTTPS_PROXY``
to its gateway inside the sandbox. The gateway connects to the configured
upstream proxy and holds its credentials. The proxy can only be set at
sandbox creation; a resumed sandbox keeps the proxy it was created with, so
changing it requires a replacement sandbox."""

# SDK 2.x ignores this variable and always connects to Daytona Cloud.
_API_URL_ENV_VAR: str = "DAYTONA_API_URL"
_LEGACY_API_URL_ENV_VAR: str = "DAYTONA_SERVER_URL"
_CLOUD_API_URL: str = "https://app.daytona.io/api"

# Clients need both the proxy address and its CA to use mounted secrets over HTTPS.
_SANDBOX_PROXY_ENV_VARS: tuple[str, ...] = (
    "HTTP_PROXY",
    "HTTPS_PROXY",
    "NO_PROXY",
    "http_proxy",
    "https_proxy",
    "no_proxy",
    "SSL_CERT_FILE",
    "NODE_EXTRA_CA_CERTS",
    "REQUESTS_CA_BUNDLE",
    "CURL_CA_BUNDLE",
    "GIT_SSL_CAINFO",
)

# Default sandbox size when `sandbox.daytona.cpu` / `.memory` are unset.
# Matches the Modal launcher: enough for one interactive session, but a
# workload that builds or tests in-sandbox needs more (units: vCPU, GiB).
_SANDBOX_CPU: int = 2
_SANDBOX_MEMORY_GIB: int = 4

# Sandbox-creation timeout. The first create from a given image makes
# Daytona pull the image and build an internal snapshot, which for the
# ~1.4 GiB host image takes minutes; later creates reuse the snapshot
# and take seconds. The SDK default (60 s) only covers the warm path.
_CREATE_TIMEOUT_S: float = 900.0

# An archived sandbox may need a restore before it starts, so use the same
# timeout as a cold create instead of Daytona's 60-second SDK default.
_RESUME_TIMEOUT_S: float = 900.0

# Snapshot states that never turn active without operator action.
_SNAPSHOT_FAILED_STATES: frozenset[str] = frozenset({"error", "build_failed", "removing"})

# Daytona's idle auto-stop default is 15 minutes; 0 disables it. An
# Omnigent host must survive idle gaps between turns, so auto-stop is
# disabled unless ``sandbox.daytona.auto_stop_minutes`` configures a longer
# idle stop (a stopped sandbox resumes in place on the next message).
_AUTO_STOP_DISABLED: int = 0

# Terminate retries when Daytona reports a state-change conflict (e.g.
# a deletion another cleanup path already started). 3 attempts × 2 s
# covers the observed settle time without stalling best-effort
# teardown callers.
_TERMINATE_CONFLICT_RETRIES: int = 3
_TERMINATE_CONFLICT_BACKOFF_S: float = 2.0


def minimum_auto_stop_minutes() -> int:
    """Return twice the managed keepalive interval, rounded up to whole minutes."""
    return math.ceil(2 * resolve_managed_keepalive_interval_s("daytona") / 60)


class _CreateOptions(TypedDict):
    """Daytona options shared by image and snapshot launches."""

    env_vars: dict[str, str] | None
    labels: dict[str, str]
    auto_stop_interval: int
    outbound_proxy_url: str | None
    secrets: dict[str, str] | None
    auto_delete_interval: int | None


def _ensure_sdk() -> None:
    """
    Verify the Daytona SDK's v0 namespace is importable, with an install hint when not.

    Called at the top of every launcher entry point because the SDK is
    an optional dependency — the base ``omnigent`` install does not
    pull it in. Importing a name covers an SDK 0.x install, which has no
    ``daytona.v0``, and an SDK 2.x install without the ``v0-sdk`` extra,
    whose ``daytona.v0`` raises on first use.

    :raises click.ClickException: When SDK 2.x with the ``v0-sdk`` extra
        is not installed.
    """
    try:
        from daytona.v0 import Sandbox  # noqa: F401  # presence probe only
    except ImportError as exc:
        raise click.ClickException(
            "The Daytona SDK 2.x with its v0 namespace is required for the "
            "'daytona' sandbox provider. Install it with "
            "`pip install 'omnigent[daytona]'`, then set DAYTONA_API_KEY "
            "(create a key at https://app.daytona.io)."
        ) from exc


def _with_runner_proxy_passthrough(env_vars: dict[str, str]) -> dict[str, str]:
    """
    Return *env_vars* with the sandbox proxy and CA variables added to the runner
    env passthrough.

    The in-sandbox host drops ``HTTP(S)_PROXY`` from runner environments
    unless ``OMNIGENT_RUNNER_ENV_PASSTHROUGH`` names them, and without them
    a runner's requests bypass Daytona's egress gateway.
    Harnesses that filter their own environment also need the Daytona proxy's CA.
    Names already configured there keep their order.

    :param env_vars: Resolved sandbox env, e.g.
        ``{"OMNIGENT_RUNNER_ENV_PASSTHROUGH": "MY_API_KEY"}``.
    :returns: A copy whose passthrough also names the proxy variables.
    """
    # Imported here: the host module is heavy and only needed for proxy passthrough.
    from omnigent.host.connect import RUNNER_ENV_PASSTHROUGH_ENV_VAR

    names = [
        name.strip()
        for name in env_vars.get(RUNNER_ENV_PASSTHROUGH_ENV_VAR, "").split(",")
        if name.strip()
    ]
    names += [name for name in _SANDBOX_PROXY_ENV_VARS if name not in names]
    return {**env_vars, RUNNER_ENV_PASSTHROUGH_ENV_VAR: ",".join(names)}


def _snapshot_state(info: object) -> str:
    """Return a Daytona snapshot's state as its lowercase value, e.g. ``"active"``."""
    state = getattr(info, "state", None)
    return str(getattr(state, "value", state))


def _api_error_reason(exc: Exception) -> str:
    """Return the ``message`` of a raw Daytona API error's JSON body, else the error text."""
    body = getattr(exc, "body", None)
    if not isinstance(body, str) or not body:
        return str(exc)
    try:
        return str(json.loads(body)["message"])
    except (TypeError, ValueError, KeyError):
        return body


def _unusable_state_error(
    handle: DaytonaSandbox, sandbox_id: str, transition: str
) -> click.ClickException:
    """Explain why a sandbox's state blocks it from being ``transition`` (e.g. ``"stopped"``)."""
    import daytona.v0 as daytona_v0

    if handle.state == daytona_v0.SandboxState.DESTROYING:
        return click.ClickException(
            f"Daytona sandbox '{sandbox_id}' is being deleted; retry later."
        )
    if handle.state == daytona_v0.SandboxState.DESTROYED:
        return SandboxGoneError(f"Daytona sandbox '{sandbox_id}' no longer exists")
    state = getattr(handle.state, "value", handle.state)
    reason = getattr(handle, "error_reason", None)
    reason_suffix = f": {reason}" if reason else ""
    return click.ClickException(
        f"Daytona sandbox '{sandbox_id}' is in state {state!r}{reason_suffix}; "
        f"it cannot be safely {transition}."
    )


def _drive_foreground_pty(pty: PtyHandle, sandbox_id: str, command: str) -> int:
    """
    Drive a freshly-created PTY session through one foreground command.

    Sends the command (``TERM`` forced for tmux-spawning harnesses,
    ``exec`` so the PTY's close frame carries the command's own exit
    code), echoes output to the local terminal until exit, and tears
    the websocket down.

    :param pty: Handle for a just-created PTY session (already
        connected; the SDK waits for the connection during creation).
    :param sandbox_id: Sandbox the session runs in, for error messages.
    :param command: Shell command to execute remotely, e.g.
        ``"omnigent host --server https://…"``.
    :returns: The remote command's exit code.
    :raises click.ClickException: When the session ends without
        reporting an exit code (e.g. a dropped websocket).
    :raises KeyboardInterrupt: Re-raised after killing the remote
        process when the user detaches with Ctrl-C.
    """
    try:
        pty.send_input(f"TERM=xterm-256color exec {command}\n")
        result = pty.wait(
            on_data=lambda data: click.echo(data.decode("utf-8", errors="replace"), nl=False)
        )
    except KeyboardInterrupt:
        click.echo("\n  → detaching; stopping the remote process")
        pty.kill()
        raise
    finally:
        pty.disconnect()
    if result.exit_code is None:
        # The websocket dropped (or the daemon reported an error)
        # before the close frame carried an exit code — fail loud
        # rather than inventing a status.
        raise click.ClickException(
            f"The PTY session on sandbox '{sandbox_id}' ended without "
            f"an exit code{f': {result.error}' if result.error else ''}."
        )
    return int(result.exit_code)


class DaytonaSandboxLauncher(SandboxLauncher):
    """
    :class:`SandboxLauncher` for Daytona sandboxes.

    All transport rides the Daytona SDK: ``sandbox.process.exec`` for
    commands (the Daytona toolbox runs them through a shell, with the
    two output streams merged into one result), ``sandbox.fs`` for
    file shipping, PTY sessions for the foreground attach, and
    ``Daytona.create`` / ``delete`` plus ``Sandbox.start`` / ``stop`` for
    lifecycle. Handles are cached per sandbox id to avoid a server
    round-trip on every primitive.
    """

    provider: ClassVar[str] = "daytona"
    # Daytona preview links are sandbox→public only; there is no
    # local→sandbox path for the App OAuth callback port.
    supports_local_port_forward: ClassVar[bool] = False

    @property
    def capabilities(self) -> SandboxCapabilities:
        return SandboxCapabilities(
            cli_bootstrap=True,
            managed_launch=True,
            local_port_forward=False,
            resume_stopped=True,
            programmatic_terminate=True,
            file_copy=True,
            streaming_exec=False,
            foreground_exec=True,
            git_clone_options=super().capabilities.git_clone_options,
        )

    def __init__(
        self,
        *,
        image: str | None = None,
        snapshot: str | None = None,
        env: Sequence[str] | None = None,
        cpu: int | None = None,
        memory: int | None = None,
        disk: int | None = None,
        auto_stop_minutes: int | None = None,
        auto_delete_interval: int | None = None,
        secrets: dict[str, str] | None = None,
    ) -> None:
        """
        Initialize the launcher.

        :param image: Optional registry image reference to provision
            sandboxes from, e.g. ``"docker.io/me/omnigent-host:latest"``
            — the server's managed-host ``sandbox.daytona.image``
            config. ``None`` resolves :data:`HOST_IMAGE_ENV_VAR` and
            falls back to the official
            :data:`~omnigent.onboarding.sandboxes.base.DEFAULT_HOST_IMAGE`.
        :param snapshot: Registered snapshot name. The snapshot supplies the
            host image and sandbox resources.
        :param env: Optional names of server-process environment
            variables to inject into every sandbox, e.g.
            ``["OPENAI_API_KEY", "GIT_TOKEN"]`` — the server's
            managed-host ``sandbox.daytona.env`` config. ``None``
            resolves :data:`SANDBOX_ENV_PASSTHROUGH_ENV_VAR`
            (comma-separated) and falls back to no injected env.
        :param cpu: Optional vCPU count — the server's
            ``sandbox.daytona.cpu`` config. ``None`` uses
            :data:`_SANDBOX_CPU`.
        :param memory: Optional memory in GiB —
            ``sandbox.daytona.memory``. ``None`` uses
            :data:`_SANDBOX_MEMORY_GIB`.
        :param disk: Optional disk in GiB — ``sandbox.daytona.disk``.
            ``None`` leaves Daytona's default (the account's per-sandbox
            cap applies either way).
        :param auto_stop_minutes: Optional idle minutes before Daytona
            stops a sandbox — ``sandbox.daytona.auto_stop_minutes``.
            ``None`` or ``0`` disables Daytona's idle auto-stop; a positive
            value lets an idle sandbox stop, and :meth:`keep_alive` then
            refreshes its activity instead while the runner works.
        :param auto_delete_interval: Optional minutes a STOPPED sandbox
            lingers before Daytona deletes it server-side —
            ``sandbox.daytona.auto_delete_interval``. ``None`` leaves
            Daytona's default (auto-delete disabled); ``0`` deletes on
            stop. The interval starts only once the sandbox is stopped;
            a failed delete request does not stop a running sandbox.
        :param secrets: Optional mapping from sandbox environment variable
            names to existing secrets created in the Daytona organization
            outside Omnigent. The sandbox receives only placeholders;
            Daytona's egress proxy substitutes the real values in HTTPS
            request headers to allowed hosts, and :meth:`provision` has the
            host forward the proxy variables to runners.
        """
        self._image_ref = image
        self._snapshot = snapshot
        self._snapshot_reactivation_enabled: Callable[[], bool] | None = None
        self._env_names = tuple(env) if env is not None else None
        self._cpu = cpu if cpu is not None else _SANDBOX_CPU
        self._memory = memory if memory is not None else _SANDBOX_MEMORY_GIB
        self._disk = disk
        self._auto_stop_minutes = auto_stop_minutes or _AUTO_STOP_DISABLED
        self._auto_delete_interval = auto_delete_interval
        self._secrets = dict(secrets) if secrets is not None else None
        self._client: DaytonaClient | None = None
        self._sandboxes: dict[str, DaytonaSandbox] = {}

    def bind_snapshot_reactivation(self, enabled: Callable[[], bool] | None) -> None:
        """Read the deployment's live gate before issuing snapshot requests."""
        self._snapshot_reactivation_enabled = enabled

    def _daytona(self) -> DaytonaClient:
        """
        Return the (lazily created) Daytona API client.

        The client reads ``DAYTONA_API_KEY`` / ``DAYTONA_TARGET`` from the
        process environment — the same 12-factor posture as the Modal
        launcher's credentials.

        :returns: The shared client instance.
        :raises click.ClickException: When the configured endpoint is not Daytona Cloud.
        """
        if self._client is None:
            import daytona

            url_var = (
                _API_URL_ENV_VAR if os.environ.get(_API_URL_ENV_VAR) else _LEGACY_API_URL_ENV_VAR
            )
            api_url = os.environ.get(url_var, "")
            if api_url and api_url.strip().rstrip("/") != _CLOUD_API_URL:
                # SDK 2.x ignores the URL and would send this API key to Daytona Cloud.
                raise click.ClickException(
                    f"{url_var} points at a Daytona other than Daytona Cloud, "
                    "but Daytona SDK 2.x connects only to Daytona Cloud. For a "
                    "self-hosted Daytona, use Omnigent 0.25, the last release on "
                    "Daytona SDK 0.x."
                )
            self._client = daytona.Daytona().v0
        return self._client

    def _resolve(self, sandbox_id: str, *, refresh: bool = False) -> DaytonaSandbox:
        """
        Return the cached handle for *sandbox_id*, looking it up on
        first use.

        :param sandbox_id: Daytona sandbox id (a UUID string).
        :param refresh: Fetch the current provider settings even for a cached handle.
        :returns: The sandbox handle.
        :raises click.ClickException: When the SDK is not installed or
            the sandbox does not exist.
        """
        # The CLI connect flow reaches primitives without a prepare()
        # preflight — ensure the missing-SDK error stays the friendly
        # install hint rather than a raw ImportError.
        _ensure_sdk()
        handle = self._sandboxes.get(sandbox_id)
        if handle is None or refresh:
            import daytona.v0 as daytona_v0

            try:
                handle = self._daytona().get(sandbox_id)
            except daytona_v0.DaytonaNotFoundError as exc:
                raise click.ClickException(
                    f"Daytona sandbox '{sandbox_id}' not found — it may have "
                    "been deleted. Managed sessions provision a replacement "
                    "on the next message."
                ) from exc
            self._sandboxes[sandbox_id] = handle
        return handle

    def _resolve_sandbox_env(self) -> dict[str, str]:
        """
        Resolve the env vars to inject into created sandboxes.

        Explicit constructor names win; otherwise
        :data:`SANDBOX_ENV_PASSTHROUGH_ENV_VAR` (comma-separated)
        applies; an empty resolution injects nothing. Values come from
        the server's own environment — a configured name that is unset
        there fails loud (an operator listed a credential the
        deployment never provided; silently launching without it would
        surface much later as an opaque harness auth failure).

        :returns: Name → value mapping for ``env_vars`` at creation.
        :raises click.ClickException: When a configured name is not set
            in the server process environment.
        """
        if self._env_names is not None:
            names: Sequence[str] = self._env_names
        else:
            names = [
                name.strip()
                for name in os.environ.get(SANDBOX_ENV_PASSTHROUGH_ENV_VAR, "").split(",")
                if name.strip()
            ]
        resolved: dict[str, str] = {}
        for name in names:
            value = os.environ.get(name)
            if value is None:
                raise click.ClickException(
                    f"sandbox env passthrough names '{name}' but it is not set "
                    "in the server's environment — set it (or remove it from "
                    "sandbox.daytona.env / "
                    f"{SANDBOX_ENV_PASSTHROUGH_ENV_VAR})."
                )
            resolved[name] = value
        return resolved

    def prepare(self) -> None:
        """
        Local preflight: the Daytona SDK must be installed and an API
        key available.

        :raises click.ClickException: When the SDK is missing or
            ``DAYTONA_API_KEY`` is not set.
        """
        _ensure_sdk()
        if not os.environ.get("DAYTONA_API_KEY"):
            raise click.ClickException(
                "No Daytona credentials found. Create an API key at "
                "https://app.daytona.io and set DAYTONA_API_KEY."
            )

    def provision(self, name: str) -> str:
        """
        Create a new Daytona sandbox from a registered snapshot or host image.

        Idle auto-stop is disabled (Daytona's 15-minute default would
        kill a host sitting between turns) unless ``auto_stop_minutes``
        configures a longer idle stop; otherwise the sandbox lives until the
        managed-session machinery terminates it. The first creation
        from a given image is slow (Daytona pulls it and builds an
        internal snapshot); later creations reuse the snapshot. An
        inactive registered snapshot is activated first when reactivation is enabled. With
        secrets or an outbound proxy configured, runners inherit the sandbox's
        proxy and CA variables.

        :param name: Human-readable label, e.g. ``"managed-a1b2c3d4"``.
            Recorded as a label; the returned id is the canonical
            reference.
        :returns: The sandbox id (a UUID string).
        """
        _ensure_sdk()
        import daytona.v0 as daytona_v0

        source = (
            self._snapshot
            or self._image_ref
            or os.environ.get(HOST_IMAGE_ENV_VAR)
            or DEFAULT_HOST_IMAGE
        )
        env_vars = self._resolve_sandbox_env()
        outbound_proxy_url = os.environ.get(OUTBOUND_PROXY_URL_ENV_VAR) or None
        if self._secrets or outbound_proxy_url:
            env_vars = _with_runner_proxy_passthrough(env_vars)
        options: _CreateOptions = {
            "env_vars": env_vars or None,
            "labels": {"omnigent-name": name},
            # 0 disables idle auto-stop (Daytona's 15-minute default
            # would kill the host between turns); a configured
            # interval stops an idle sandbox until its next message.
            "auto_stop_interval": self._auto_stop_minutes,
            "outbound_proxy_url": outbound_proxy_url,
            "secrets": self._secrets or None,
            # None keeps Daytona's default (auto-delete disabled);
            # a configured value reaps stopped sandboxes server-side.
            "auto_delete_interval": self._auto_delete_interval,
        }
        click.echo(f"▸ Creating Daytona sandbox '{name}' from {source}")
        try:
            if self._snapshot is not None:
                remaining = self._ensure_snapshot_active(self._snapshot)
                handle = self._daytona().create(
                    daytona_v0.CreateSandboxFromSnapshotParams(snapshot=self._snapshot, **options),
                    timeout=remaining,
                )
            else:
                handle = self._daytona().create(
                    daytona_v0.CreateSandboxFromImageParams(
                        image=source,
                        resources=daytona_v0.Resources(
                            cpu=self._cpu, memory=self._memory, disk=self._disk
                        ),
                        **options,
                    ),
                    timeout=_CREATE_TIMEOUT_S,
                    # First-use image pulls stream build logs; echo them so a
                    # slow cold create is visibly progressing in the server log.
                    on_snapshot_create_logs=click.echo,
                )
        except daytona_v0.DaytonaError as exc:
            # SDK boundary: surface the provider's reason (quota, image
            # pull failure, "verify your email" account suspensions, …)
            # as the launcher-contract error type so the managed-launch
            # 502 — and a waiting message POST — carries it verbatim
            # instead of a generic "internal error".
            raise click.ClickException(f"Daytona sandbox creation failed: {exc}") from exc
        sandbox_id = str(handle.id)
        self._sandboxes[sandbox_id] = handle
        click.echo(f"  → created {sandbox_id}")
        return sandbox_id

    def _ensure_snapshot_active(self, snapshot: str) -> float:
        """
        Wait until *snapshot* is active, activating it first if inactive.

        Daytona deactivates a snapshot after two weeks without use, and a
        create from an inactive snapshot fails.

        :param snapshot: Name of the registered snapshot.
        :returns: Seconds remaining from the sandbox creation timeout.
        :raises click.ClickException: When activation is refused, the
            snapshot is in a failed state, or it is not active within the
            create timeout.
        """
        gate = self._snapshot_reactivation_enabled or False
        if not deployment_gate_enabled(gate, Feature.DAYTONA_SNAPSHOT_REACTIVATION):
            return _CREATE_TIMEOUT_S
        deadline = time.monotonic() + _CREATE_TIMEOUT_S

        def remaining_budget() -> float:
            remaining = deadline - time.monotonic()
            if remaining <= 0:
                raise click.ClickException(f"Timed out waiting for Daytona snapshot '{snapshot}'.")
            if not deployment_gate_enabled(gate, Feature.DAYTONA_SNAPSHOT_REACTIVATION):
                raise click.ClickException(
                    f"Reactivation disabled for Daytona snapshot '{snapshot}'."
                )
            return remaining

        client = self._daytona()
        remaining_budget()
        info = client.snapshot.get(snapshot)
        if _snapshot_state(info) == "inactive":
            click.echo(f"  → activating Daytona snapshot '{snapshot}'")
            remaining_budget()
            try:
                info = client.snapshot.activate(info)
            except Exception as exc:
                # The SDK leaves this call's API errors unwrapped. A concurrent
                # launch may have activated the snapshot already.
                remaining_budget()
                info = client.snapshot.get(snapshot)
                if _snapshot_state(info) == "inactive":
                    reason = _api_error_reason(exc)
                    raise click.ClickException(
                        f"Could not activate Daytona snapshot '{snapshot}': {reason}"
                    ) from exc
        while True:
            state = _snapshot_state(info)
            if state in _SNAPSHOT_FAILED_STATES:
                reason = getattr(info, "error_reason", None)
                raise click.ClickException(
                    f"Daytona snapshot '{snapshot}' is in state {state!r}"
                    f"{f': {reason}' if reason else ''}; it cannot create sandboxes."
                )
            remaining = remaining_budget()
            if state == "active":
                return remaining
            time.sleep(min(1.0, remaining))
            remaining_budget()
            info = client.snapshot.get(snapshot)

    def _wait_for_archive(self, handle: DaytonaSandbox, sandbox_id: str) -> None:
        """Wait for Daytona's archive transition, which has no SDK wait primitive."""
        import daytona.v0 as daytona_v0

        deadline = time.monotonic() + _RESUME_TIMEOUT_S
        while handle.state == daytona_v0.SandboxState.ARCHIVING:
            handle.refresh_data()
            if handle.state != daytona_v0.SandboxState.ARCHIVING:
                return
            remaining = deadline - time.monotonic()
            if remaining <= 0:
                raise click.ClickException(
                    f"Timed out waiting for Daytona sandbox '{sandbox_id}' to archive."
                )
            time.sleep(min(1.0, remaining))

    def _start_existing(self, handle: DaytonaSandbox, sandbox_id: str) -> None:
        """Bring a persisted sandbox to ``STARTED`` without conflicting transitions."""
        import daytona.v0 as daytona_v0

        if handle.state == daytona_v0.SandboxState.STARTED:
            return
        if handle.state in {
            daytona_v0.SandboxState.STARTING,
            daytona_v0.SandboxState.RESTORING,
        }:
            click.echo(f"  → waiting for sandbox (state: {handle.state.value})")
            handle.wait_for_sandbox_start(timeout=_RESUME_TIMEOUT_S)
            return
        if handle.state == daytona_v0.SandboxState.STOPPING:
            click.echo("  → waiting for sandbox to stop")
            handle.wait_for_sandbox_stop(timeout=_RESUME_TIMEOUT_S)
            self._start_existing(handle, sandbox_id)
            return
        if handle.state == daytona_v0.SandboxState.ARCHIVING:
            click.echo("  → waiting for sandbox to archive")
            self._wait_for_archive(handle, sandbox_id)
            self._start_existing(handle, sandbox_id)
            return
        if handle.state in {
            daytona_v0.SandboxState.STOPPED,
            daytona_v0.SandboxState.ARCHIVED,
        }:
            click.echo(f"  → starting sandbox (state: {handle.state.value})")
            handle.start(timeout=_RESUME_TIMEOUT_S)
            return
        raise _unusable_state_error(handle, sandbox_id, "resumed in place")

    def _stop_existing(self, handle: DaytonaSandbox, sandbox_id: str) -> None:
        """Bring a persisted sandbox to a stopped state without deleting it."""
        import daytona.v0 as daytona_v0

        if handle.state in {
            daytona_v0.SandboxState.STOPPED,
            daytona_v0.SandboxState.ARCHIVED,
        }:
            return
        if handle.state == daytona_v0.SandboxState.STOPPING:
            click.echo("  → waiting for sandbox to stop")
            # The SDK wait also returns once the sandbox is destroyed.
            handle.wait_for_sandbox_stop(timeout=_RESUME_TIMEOUT_S)
            self._stop_existing(handle, sandbox_id)
            return
        if handle.state == daytona_v0.SandboxState.ARCHIVING:
            click.echo("  → waiting for sandbox to archive")
            self._wait_for_archive(handle, sandbox_id)
            self._stop_existing(handle, sandbox_id)
            return
        if handle.state in {
            daytona_v0.SandboxState.STARTING,
            daytona_v0.SandboxState.RESTORING,
        }:
            # Daytona rejects a stop while a start is in flight.
            click.echo(f"  → waiting for sandbox (state: {handle.state.value})")
            handle.wait_for_sandbox_start(timeout=_RESUME_TIMEOUT_S)
            self._stop_existing(handle, sandbox_id)
            return
        if handle.state == daytona_v0.SandboxState.STARTED:
            handle.stop(timeout=_RESUME_TIMEOUT_S)
            self._stop_existing(handle, sandbox_id)
            return
        raise _unusable_state_error(handle, sandbox_id, "stopped")

    def attach(self, sandbox_id: str) -> None:
        """
        Validate access to an existing sandbox, starting it if stopped.

        Unlike Modal (whose terminated sandboxes are gone for good),
        a stopped Daytona sandbox can be restarted — e.g. one created
        outside this flow whose idle auto-stop kicked in — so attach
        starts it rather than rejecting it.

        :param sandbox_id: The sandbox to attach to (a UUID string).
        :raises click.ClickException: When the sandbox does not exist
            or cannot be started.
        """
        click.echo(f"▸ Reusing existing Daytona sandbox '{sandbox_id}'")
        # _resolve runs first and owns the missing-SDK preflight, so the
        # function-local import below can only succeed.
        handle = self._resolve(sandbox_id)
        import daytona.v0 as daytona_v0

        try:
            handle.refresh_data()
            self._start_existing(handle, sandbox_id)
        except daytona_v0.DaytonaError as exc:
            # SDK boundary: surface the provider's reason (e.g. a
            # sandbox stuck in ERROR state) through the launcher
            # contract instead of a raw SDK traceback.
            raise click.ClickException(
                f"Could not attach to Daytona sandbox '{sandbox_id}': {exc}"
            ) from exc

    def resume(self, sandbox_id: str) -> None:
        """Start a stopped or archived sandbox without replacing its filesystem."""
        _ensure_sdk()
        import daytona.v0 as daytona_v0

        try:
            # Always resolve from the provider: managed wake constructs a new
            # launcher, and a cached handle could predate a provider-side delete.
            handle = self._daytona().get(sandbox_id)
            self._sandboxes[sandbox_id] = handle
            click.echo(f"▸ Resuming Daytona sandbox '{sandbox_id}'")
            self._start_existing(handle, sandbox_id)
        except daytona_v0.DaytonaNotFoundError as exc:
            self._sandboxes.pop(sandbox_id, None)
            raise SandboxGoneError(f"Daytona sandbox '{sandbox_id}' no longer exists") from exc
        except daytona_v0.DaytonaError as exc:
            raise click.ClickException(
                f"Could not resume Daytona sandbox '{sandbox_id}': {exc}"
            ) from exc

    def stop(self, sandbox_id: str) -> None:
        """Stop a sandbox's compute and keep its filesystem for a later :meth:`resume`."""
        _ensure_sdk()
        import daytona.v0 as daytona_v0

        try:
            handle = self._daytona().get(sandbox_id)
            self._sandboxes[sandbox_id] = handle
            click.echo(f"▸ Stopping Daytona sandbox '{sandbox_id}'")
            self._stop_existing(handle, sandbox_id)
        except daytona_v0.DaytonaNotFoundError as exc:
            self._sandboxes.pop(sandbox_id, None)
            raise SandboxGoneError(f"Daytona sandbox '{sandbox_id}' no longer exists") from exc
        except daytona_v0.DaytonaError as exc:
            raise click.ClickException(
                f"Could not stop Daytona sandbox '{sandbox_id}': {exc}"
            ) from exc

    def keep_alive(self, sandbox_id: str) -> bool | None:
        """
        Keep the host alive across idle gaps between turns.

        With ``auto_stop_minutes`` configured, refresh the sandbox's
        activity so Daytona's idle timer restarts while the runner works.
        Otherwise disable Daytona's idle auto-stop: ``provision`` already
        creates sandboxes with it disabled, so this re-asserts it for
        attached sandboxes created outside this flow. Soft-fail per the
        launcher contract: a rejected call warns rather than aborting.

        :param sandbox_id: The sandbox to configure.
        :returns: ``False`` when the provider rejected the call, else ``None``.
        """
        # _resolve runs first and owns the missing-SDK preflight, so the
        # function-local import below can only succeed.
        handle = self._resolve(sandbox_id, refresh=bool(self._auto_stop_minutes))
        import daytona.v0 as daytona_v0

        if self._auto_stop_minutes:
            try:
                handle.refresh_activity()
                # A longer keepalive cadence can outgrow a previously safe timer.
                interval = handle.auto_stop_interval
                floor = min(self._auto_stop_minutes, minimum_auto_stop_minutes())
                if interval is not None and 0 < interval < floor:
                    handle.set_autostop_interval(floor)
            except daytona_v0.DaytonaError as exc:
                ui.console.print(
                    f"  → warning: could not keep sandbox '{sandbox_id}' alive ({exc}); "
                    "the sandbox may stop before the next keepalive.",
                    style="omni.warning",
                    markup=False,
                )
                return False
            return None
        try:
            handle.set_autostop_interval(_AUTO_STOP_DISABLED)
        except daytona_v0.DaytonaError as exc:
            ui.console.print(
                f"  → warning: could not disable idle auto-stop on "
                f"'{sandbox_id}' ({exc}); the sandbox may stop after "
                "Daytona's idle timeout.",
                style="omni.warning",
                markup=False,
            )
            return False
        click.echo("  → idle auto-stop disabled (sandbox lives until deleted)")
        return None

    def run(self, sandbox_id: str, command: str, *, check: bool = True) -> RemoteCommandResult:
        """
        Run a shell command in the sandbox and capture its output.

        Daytona's toolbox merges stdout and stderr into one stream, so
        the combined output lands in ``stdout`` and ``stderr`` is
        always empty (the documented
        :class:`~omnigent.onboarding.sandboxes.base.RemoteCommandResult`
        merged-streams convention).

        :param sandbox_id: Target sandbox.
        :param command: Shell command to execute remotely.
        :param check: When ``True``, raise on non-zero exit.
        :returns: Exit code plus captured combined output.
        :raises click.ClickException: If *check* is ``True`` and the
            command exits non-zero.
        """
        import daytona.v0 as daytona_v0

        handle = self._resolve(sandbox_id)
        try:
            response = handle.process.exec(command)
        except daytona_v0.DaytonaError as exc:
            # SDK boundary: a stopped/deleted sandbox or toolbox outage
            # must surface its provider reason through the launcher
            # contract, not as a raw SDK exception the managed flow
            # reports as "internal error".
            raise click.ClickException(
                f"Remote command failed to execute on sandbox '{sandbox_id}': {exc}"
            ) from exc
        output = response.result or ""
        for line in output.splitlines():
            if line.strip():
                click.echo(line)
        if check and response.exit_code != 0:
            raise click.ClickException(
                f"Remote command failed on sandbox '{sandbox_id}' "
                f"(exit {response.exit_code}): {command}"
            )
        return RemoteCommandResult(returncode=response.exit_code, stdout=output, stderr="")

    def put(self, sandbox_id: str, local_path: Path, remote_path: str) -> None:
        """
        Copy a local file into the sandbox via the SDK's filesystem
        API.

        :param sandbox_id: Target sandbox.
        :param local_path: Local file to read.
        :param remote_path: Absolute destination path on the sandbox,
            e.g. ``"/tmp/oa-wheels.tgz"``.
        :raises click.ClickException: If the transfer fails.
        """
        # _resolve runs first and owns the missing-SDK preflight, so the
        # function-local import below can only succeed.
        handle = self._resolve(sandbox_id)
        import daytona.v0 as daytona_v0

        try:
            handle.fs.upload_file(str(local_path), remote_path)
        except daytona_v0.DaytonaError as exc:
            # SDK boundary: a stopped sandbox or toolbox outage must
            # surface its provider reason through the launcher contract.
            raise click.ClickException(
                f"File upload to sandbox '{sandbox_id}' failed: {exc}"
            ) from exc

    def exec_foreground(self, sandbox_id: str, command: str) -> int:
        """
        Run *command* in the sandbox over a PTY session, echoing its
        output to the local terminal until it exits; Ctrl-C kills the
        remote process and re-raises.

        The PTY session spawns a shell; the command is sent as a
        single input line with ``exec`` so the shell is replaced and
        the PTY closes (carrying the command's exit code in its close
        frame) when the command exits. ``TERM`` is forced to
        ``xterm-256color`` for the same reason as the Modal launcher:
        native harnesses spawn tmux, which refuses to start under a
        dumb/unset TERM.

        :param sandbox_id: Target sandbox.
        :param command: Shell command to execute remotely, e.g.
            ``"omnigent host --server https://…"``.
        :returns: The remote command's exit code.
        :raises click.ClickException: When the PTY session cannot be
            created or ends without reporting an exit code.
        :raises KeyboardInterrupt: Re-raised after killing the remote
            process when the user detaches with Ctrl-C.
        """
        # _resolve runs first and owns the missing-SDK preflight, so the
        # function-local import below can only succeed.
        handle = self._resolve(sandbox_id)
        import daytona.v0 as daytona_v0

        # PTY session ids must be unique within the sandbox; a fresh
        # suffix per call lets connect be re-run after a detach.
        session_id = f"oa-foreground-{uuid.uuid4().hex[:8]}"
        try:
            pty = handle.process.create_pty_session(id=session_id)
        except daytona_v0.DaytonaError as exc:
            raise click.ClickException(
                f"Could not open a PTY session on sandbox '{sandbox_id}': {exc}"
            ) from exc
        return _drive_foreground_pty(pty, sandbox_id, command)

    def wheel_install_command(self, remote_tgz_path: str) -> str:
        """
        Remote command that overlays the shipped wheels onto the
        prebaked host image — see
        :func:`~omnigent.onboarding.sandboxes.base.host_image_wheel_install_command`
        for the flag rationale.

        :param remote_tgz_path: Sandbox path of the shipped tarball,
            e.g. ``"/tmp/oa-wheels.tgz"``.
        :returns: Shell command string for :meth:`run`.
        """
        return host_image_wheel_install_command(remote_tgz_path)

    def terminate(self, sandbox_id: str) -> None:
        """
        Delete a sandbox, releasing its compute.

        Idempotent from the caller's perspective: a sandbox that no
        longer exists is treated as success — the desired end state
        holds. A delete that races another state change (Daytona
        reports ``DaytonaConflictError: Sandbox state change in
        progress`` — observed live when two cleanup paths overlap) is
        retried briefly; a deletion already in flight resolves to
        not-found on a later attempt.

        :param sandbox_id: The sandbox to delete.
        :raises daytona.v0.DaytonaError: When the delete still conflicts
            after the retries (callers in the managed teardown path
            are best-effort and log it).
        """
        _ensure_sdk()
        import daytona.v0 as daytona_v0

        # Hand-rolled bounded retry on purpose: the retry condition is
        # one provider-specific exception in one place, and tenacity is
        # not an omnigent dependency — pulling it in for a 3-iteration
        # loop fails the cost/benefit test.
        for attempt in range(_TERMINATE_CONFLICT_RETRIES):
            try:
                handle = self._daytona().get(sandbox_id)
            except daytona_v0.DaytonaNotFoundError:
                break
            try:
                self._daytona().delete(handle)
                break
            except daytona_v0.DaytonaConflictError:
                if attempt == _TERMINATE_CONFLICT_RETRIES - 1:
                    raise
                time.sleep(_TERMINATE_CONFLICT_BACKOFF_S)
        self._sandboxes.pop(sandbox_id, None)
