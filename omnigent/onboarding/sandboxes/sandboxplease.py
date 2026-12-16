"""
SandboxPlease sandbox launcher.

Implements :class:`~omnigent.onboarding.sandboxes.base.SandboxLauncher`
for `SandboxPlease <https://sandboxplease.com>`_ on top of the
``sandboxplease`` Python SDK. SandboxPlease creates the sandbox on one of
several providers (E2B, Blaxel, Northflank, Tensorlake, …) behind one API
key, so a single launcher reaches all of them. Same posture as the E2B and
CoreWeave launchers: the SDK is an optional dependency
(``pip install 'omnigent[sandboxplease]'``) imported lazily.

Supports both server-managed hosts and the CLI bootstrap flow. Unsupported
primitives:

- ``forward_local_port``: sandbox ports are reachable only outward, so
  managed hosts authenticate with a server-minted launch token.
- ``stop`` / ``resume``: pausing depends on the provider SandboxPlease
  picks, so a stopped host is relaunched instead.

Notes that shape this launcher:

- **Template or image.** ``template`` is a SandboxPlease template name
  (``sandboxplease/base``, a provider template) or a public container image.
  It defaults to the Omnigent host image, which SandboxPlease routes only to
  providers that boot arbitrary images.
- **Routing.** ``sandbox`` is ``auto``, a provider (``e2b``) or a provider
  and size (``e2b/large``); the server config can also pass the SDK's
  ``provider`` preferences (``only``, ``order``, ``allow_fallbacks``, …).
- **Fixed lifetime.** The lifetime is set at creation (24 h at most) and the
  SDK cannot extend it, so a host outliving it relies on the dead-sandbox
  relaunch path.
- **No exec kill handle.** A streamed command cannot be killed through the
  SDK; the foreground attach records its pid and signals it on detach, like
  the Modal launcher.
"""

from __future__ import annotations

import contextlib
import os
import queue
import shlex
import threading
from collections.abc import Mapping, Sequence
from typing import TYPE_CHECKING, Any, ClassVar, cast

import click

from omnigent.cli_invocation import cli_invocation
from omnigent.onboarding.sandboxes.base import (
    DEFAULT_HOST_IMAGE,
    RemoteCommandResult,
    RemoteProcess,
    SandboxLauncher,
    foreground_kill_command,
    foreground_pidfile,
    foreground_record_prefix,
    host_image_wheel_install_command,
)

if TYPE_CHECKING:
    from collections.abc import Iterator
    from pathlib import Path

    from sandboxplease import ProviderPreferences, Sandbox, SandboxPlease


# ── Constants ──────────────────────────────────────────

API_KEY_ENV_VAR: str = "SANDBOXPLEASE_API_KEY"
"""SandboxPlease API key, read from the CLI/server process environment by
the SDK. Create one at https://sandboxplease.com/settings/keys."""

TEMPLATE_ENV_VAR: str = "OMNIGENT_SANDBOXPLEASE_TEMPLATE"
"""Environment variable overriding :data:`DEFAULT_HOST_IMAGE` — a
SandboxPlease template name or a public container image with omnigent
pre-installed."""

SANDBOX_ENV_VAR: str = "OMNIGENT_SANDBOXPLEASE_SANDBOX"
"""Environment variable selecting where the sandbox runs: ``auto``
(default), a provider such as ``e2b``, or a provider and size such as
``e2b/large``."""

SANDBOX_ENV_PASSTHROUGH_ENV_VAR: str = "OMNIGENT_SANDBOXPLEASE_SANDBOX_ENV"
"""Comma-separated server-process environment variable NAMES whose values
are injected into every sandbox this launcher creates. The server's
managed-host config (``sandbox.sandboxplease.env``) takes precedence when
set."""

MAX_LIFETIME_ENV_VAR: str = "OMNIGENT_SANDBOXPLEASE_MAX_LIFETIME_S"
"""Environment variable overriding the requested sandbox lifetime in
seconds (default :data:`_DEFAULT_MAX_LIFETIME_S`, the API's 24 h
maximum)."""

DEFAULT_SANDBOX: str = "auto"

REQUEST_TIMEOUT_S: float = 600.0
"""Per-request SDK timeout. A create waits for the sandbox to boot, and a cold
pull of the host image takes about a minute, past the SDK's 60 s default."""

_DEFAULT_MAX_LIFETIME_S: int = 24 * 60 * 60
_TOKEN_TTL_SLACK_S: int = 3600


def resolve_max_lifetime_s() -> int:
    """
    Resolve the requested sandbox lifetime in seconds.

    :returns: :data:`MAX_LIFETIME_ENV_VAR` when set, else 24 h.
    :raises click.ClickException: When the env override is not a number.
    """
    raw = os.environ.get(MAX_LIFETIME_ENV_VAR)
    if raw is None:
        return _DEFAULT_MAX_LIFETIME_S
    try:
        return int(float(raw))
    except ValueError as exc:
        raise click.ClickException(f"{MAX_LIFETIME_ENV_VAR} must be a number of seconds") from exc


def managed_token_ttl_s() -> int:
    """
    Launch-token TTL for the managed path, always above the sandbox
    lifetime so the token outlives the sandbox across tunnel reconnects.

    :returns: The token lifetime in seconds.
    """
    return resolve_max_lifetime_s() + _TOKEN_TTL_SLACK_S


def _ensure_sdk() -> None:
    """
    Verify the SandboxPlease SDK is importable, with an install hint when not.

    :raises click.ClickException: When the ``sandboxplease`` package is not
        installed.
    """
    try:
        import sandboxplease  # noqa: F401  # presence probe only
    except ImportError as exc:
        raise click.ClickException(
            "The SandboxPlease SDK is required for the 'sandboxplease' sandbox "
            "provider. Install it with `pip install 'omnigent[sandboxplease]'`, then "
            f"set {API_KEY_ENV_VAR}."
        ) from exc


def _echo_lines(stream: str, *, err: bool = False) -> None:
    """
    Echo a captured remote output stream line by line, dropping
    pure-whitespace lines.

    :param stream: Captured stdout or stderr from a remote command.
    :param err: When ``True``, write to stderr.
    """
    for line in stream.splitlines():
        if line.strip():
            click.echo(line, err=err)


class _SandboxPleaseRemoteProcess(RemoteProcess):
    """
    Thread-backed :class:`RemoteProcess` over a streamed SandboxPlease exec.

    ``Sandbox.exec`` blocks until the command exits and delivers output
    through ``on_stdout`` / ``on_stderr`` callbacks, so a worker thread runs
    it with both callbacks feeding one queue.
    """

    def __init__(self, handle: Sandbox, command: str) -> None:
        """
        Start *command* on a worker thread.

        :param handle: The sandbox to run in.
        :param command: Shell command passed to ``Sandbox.exec``.
        """
        self._handle = handle
        self._command = command
        self._lines: queue.Queue[str | None] = queue.Queue()
        self._returncode: int | None = None
        self._error: BaseException | None = None
        self._line_iter: Iterator[str] = self._iter_lines()
        self._thread = threading.Thread(
            target=self._run, name="sandboxplease-remote-process", daemon=True
        )
        self._thread.start()

    @property
    def lines(self) -> Iterator[str]:
        """
        Iterator over the command's combined stdout/stderr lines (same
        object on every access).

        :returns: Line iterator draining the shared output queue.
        """
        return self._line_iter

    def wait(self) -> int:
        """
        Block until the command finishes and return its exit code.

        :returns: The command's exit code.
        :raises click.ClickException: When the command failed at the
            transport level.
        """
        self._thread.join()
        if self._error is not None:
            raise click.ClickException(str(self._error)) from self._error
        return self._returncode if self._returncode is not None else 1

    def close(self) -> None:
        """
        Stop reading the stream. The SDK has no kill for a running exec, so
        the remote process keeps running; :meth:`SandboxPleaseSandboxLauncher.exec_foreground`
        signals it by pid instead.
        """

    def _run(self) -> None:
        """Drive the exec to completion, feeding output into the queue."""
        try:
            result = self._handle.exec(
                self._command, on_stdout=self._enqueue, on_stderr=self._enqueue
            )
            self._returncode = result.exit_code
        except Exception as exc:
            self._error = exc
        finally:
            self._lines.put(None)

    def _iter_lines(self) -> Iterator[str]:
        """Yield queued output lines until the terminating sentinel."""
        while True:
            item = self._lines.get()
            if item is None:
                return
            yield item

    def _enqueue(self, text: str) -> None:
        """Split a callback chunk into newline-terminated lines and queue them."""
        for line in text.splitlines(keepends=True):
            self._lines.put(line)
        if text and not text.endswith(("\n", "\r")):
            self._lines.put("\n")


class SandboxPleaseSandboxLauncher(SandboxLauncher):
    """
    :class:`SandboxLauncher` for SandboxPlease sandboxes, over the
    ``sandboxplease`` SDK.

    ``sandboxes.create`` / ``get`` / ``kill`` drive the lifecycle,
    ``Sandbox.exec`` runs commands (wrapped in ``bash -lc`` for the login
    PATH) and ``files.write`` ships files. Handles are cached per sandbox id.
    """

    provider: ClassVar[str] = "sandboxplease"
    supports_local_port_forward: ClassVar[bool] = False

    def __init__(
        self,
        *,
        template: str | None = None,
        env: Sequence[str] | None = None,
        sandbox: str | None = None,
        provider: Mapping[str, Any] | None = None,
    ) -> None:
        """
        Initialize the launcher.

        :param template: Template name or public container image, e.g.
            ``"ghcr.io/me/omnigent-host:latest"``. ``None`` resolves
            :data:`TEMPLATE_ENV_VAR`, then :data:`DEFAULT_HOST_IMAGE`.
        :param env: Names of server-process environment variables to inject
            into every sandbox, e.g. ``["OPENAI_API_KEY"]``. ``None``
            resolves :data:`SANDBOX_ENV_PASSTHROUGH_ENV_VAR`.
        :param sandbox: ``"auto"``, a provider (``"e2b"``) or a provider and
            size (``"e2b/large"``). ``None`` resolves :data:`SANDBOX_ENV_VAR`,
            then ``"auto"``.
        :param provider: SDK ``provider`` routing preferences, e.g.
            ``{"only": ["e2b"], "allow_fallbacks": False}``, or ``None``.
        """
        self._template_ref = template
        self._env_names = tuple(env) if env is not None else None
        self._sandbox_ref = sandbox
        self._provider_preferences = dict(provider) if provider is not None else None
        self._client_handle: SandboxPlease | None = None
        self._sandboxes: dict[str, Sandbox] = {}

    def _resolved_template(self) -> str:
        """
        :returns: The constructor template, else :data:`TEMPLATE_ENV_VAR`,
            else :data:`DEFAULT_HOST_IMAGE`.
        """
        return self._template_ref or os.environ.get(TEMPLATE_ENV_VAR) or DEFAULT_HOST_IMAGE

    def _resolved_sandbox(self) -> str:
        """
        :returns: The constructor sandbox, else :data:`SANDBOX_ENV_VAR`,
            else :data:`DEFAULT_SANDBOX`.
        """
        return self._sandbox_ref or os.environ.get(SANDBOX_ENV_VAR) or DEFAULT_SANDBOX

    def _client(self) -> SandboxPlease:
        """
        Return the SDK client, creating it on first use.

        :returns: The shared client.
        :raises click.ClickException: When the SDK is missing or no API key
            is set.
        """
        _ensure_sdk()
        from sandboxplease import SandboxPlease, SandboxPleaseError

        if self._client_handle is None:
            try:
                self._client_handle = SandboxPlease(timeout=REQUEST_TIMEOUT_S)
            except SandboxPleaseError as exc:
                raise click.ClickException(f"SandboxPlease client setup failed: {exc}") from exc
        return self._client_handle

    def _resolve(self, sandbox_id: str) -> Sandbox:
        """
        Return the cached handle for *sandbox_id*, fetching it on first use.

        :param sandbox_id: SandboxPlease sandbox id, e.g. ``"sbx_abc123"``.
        :returns: The sandbox handle.
        :raises click.ClickException: When the sandbox does not exist or
            has ended.
        """
        handle = self._sandboxes.get(sandbox_id)
        if handle is not None:
            return handle
        client = self._client()
        from sandboxplease import SandboxPleaseError

        try:
            handle = client.sandboxes.get(sandbox_id)
        except SandboxPleaseError as exc:
            raise click.ClickException(
                f"SandboxPlease sandbox '{sandbox_id}' is unavailable ({exc}). "
                "Managed sessions provision a replacement on the next message; for a "
                f"CLI host create a fresh one with `{cli_invocation()} sandbox create "
                "--provider sandboxplease`."
            ) from exc
        self._sandboxes[sandbox_id] = handle
        return handle

    def _resolve_sandbox_env(self) -> dict[str, str]:
        """
        Resolve the env vars to inject into created sandboxes.

        :returns: Name → value mapping read from the server environment.
        :raises click.ClickException: When a configured name is not set in
            the server process environment.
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
                    f"sandbox env passthrough names '{name}' but it is not set in the "
                    "server's environment — set it (or remove it from "
                    f"sandbox.sandboxplease.env / {SANDBOX_ENV_PASSTHROUGH_ENV_VAR})."
                )
            resolved[name] = value
        return resolved

    def prepare(self) -> None:
        """
        Local preflight: the SDK must be installed and an API key set.

        :raises click.ClickException: When the SDK or the key is missing.
        """
        _ensure_sdk()
        if not os.environ.get(API_KEY_ENV_VAR):
            raise click.ClickException(
                "No SandboxPlease credentials found. Create an API key at "
                f"https://sandboxplease.com/settings/keys and set {API_KEY_ENV_VAR}."
            )

    def provision(self, name: str) -> str:
        """
        Create a sandbox with the configured routing, template and lifetime.

        :param name: Human-readable label, e.g. ``"managed-a1b2c3d4"``. Only
            echoed: the returned id is the canonical reference.
        :returns: The SandboxPlease sandbox id.
        :raises click.ClickException: If creation fails (bad key, no
            credits, no provider able to serve the request, …).
        """
        client = self._client()
        from sandboxplease import SandboxPleaseError

        template = self._resolved_template()
        sandbox_ref = self._resolved_sandbox()
        env_vars = self._resolve_sandbox_env()
        click.echo(f"▸ Creating SandboxPlease sandbox '{name}' ({sandbox_ref}) from '{template}'")
        try:
            sandbox = client.sandboxes.create(
                sandbox_ref,
                template=template,
                timeout=resolve_max_lifetime_s(),
                env=env_vars or None,
                provider=cast("ProviderPreferences | None", self._provider_preferences),
            )
        except SandboxPleaseError as exc:
            raise click.ClickException(f"SandboxPlease sandbox creation failed: {exc}") from exc
        self._sandboxes[sandbox.id] = sandbox
        click.echo(f"  → created {sandbox.id} on {sandbox.provider}")
        return sandbox.id

    def attach(self, sandbox_id: str) -> None:
        """
        Validate that an existing sandbox is still running.

        :param sandbox_id: The sandbox to attach to.
        :raises click.ClickException: When the sandbox is missing or not
            running.
        """
        click.echo(f"▸ Reusing existing SandboxPlease sandbox '{sandbox_id}'")
        handle = self._resolve(sandbox_id)
        if handle.status != "running":
            raise click.ClickException(
                f"SandboxPlease sandbox '{sandbox_id}' is {handle.status}. Create a fresh "
                f"one with `{cli_invocation()} sandbox create --provider sandboxplease`."
            )

    def keep_alive(self, sandbox_id: str) -> None:
        """Nothing to configure: the lifetime is fixed at provision."""
        click.echo(
            f"  → SandboxPlease sandbox lifetime is fixed at creation; '{sandbox_id}' "
            f"ends at its timeout (override {MAX_LIFETIME_ENV_VAR})."
        )

    def is_running(self, sandbox_id: str) -> bool | None:
        """
        :param sandbox_id: The sandbox to inspect.
        :returns: Whether SandboxPlease reports the sandbox as running, or
            ``None`` when the status cannot be read.
        """
        from sandboxplease import NotFoundError, SandboxPleaseError

        client = self._client()
        try:
            return client.sandboxes.get(sandbox_id).status == "running"
        except NotFoundError:
            return False
        except SandboxPleaseError:
            return None

    def run(self, sandbox_id: str, command: str, *, check: bool = True) -> RemoteCommandResult:
        """
        Run a shell command in the sandbox and capture its output.

        :param sandbox_id: Target sandbox.
        :param command: Shell command to execute remotely.
        :param check: When ``True``, raise on non-zero exit.
        :returns: Exit code plus captured stdout/stderr.
        :raises click.ClickException: If the command could not be executed,
            or *check* is ``True`` and it exited non-zero.
        """
        from sandboxplease import SandboxPleaseError

        handle = self._resolve(sandbox_id)
        try:
            result = handle.exec(f"bash -lc {shlex.quote(command)}")
        except SandboxPleaseError as exc:
            raise click.ClickException(
                f"Remote command failed to execute on sandbox '{sandbox_id}': {exc}"
            ) from exc
        _echo_lines(result.stdout)
        _echo_lines(result.stderr, err=True)
        if check and result.exit_code != 0:
            raise click.ClickException(
                f"Remote command failed on sandbox '{sandbox_id}' "
                f"(exit {result.exit_code}): {command}"
            )
        return RemoteCommandResult(
            returncode=result.exit_code, stdout=result.stdout, stderr=result.stderr
        )

    def put(self, sandbox_id: str, local_path: Path, remote_path: str) -> None:
        """
        Copy a local file into the sandbox.

        :param sandbox_id: Target sandbox.
        :param local_path: Local file to read.
        :param remote_path: Absolute destination path, e.g.
            ``"/tmp/oa-wheels.tgz"``.
        :raises click.ClickException: If the transfer fails.
        """
        from sandboxplease import SandboxPleaseError

        handle = self._resolve(sandbox_id)
        try:
            handle.files.write(remote_path, local_path.read_bytes())
        except SandboxPleaseError as exc:
            raise click.ClickException(
                f"File upload to sandbox '{sandbox_id}' failed: {exc}"
            ) from exc

    def stream_exec(self, sandbox_id: str, command: str, *, pty: bool = False) -> RemoteProcess:
        """
        Spawn a command and stream its combined output line by line.

        :param sandbox_id: Target sandbox.
        :param command: Shell command to execute remotely.
        :param pty: Accepted for the contract; the SDK has no PTY exec.
        :returns: Handle over the streaming process.
        """
        del pty
        handle = self._resolve(sandbox_id)
        return _SandboxPleaseRemoteProcess(handle, f"bash -lc {shlex.quote(command)}")

    def exec_foreground(self, sandbox_id: str, command: str) -> int:
        """
        Run *command* in the sandbox, echoing its output until it exits;
        Ctrl-C signals the recorded remote pid and re-raises.

        :param sandbox_id: Target sandbox.
        :param command: Shell command to execute remotely, e.g.
            ``"omnigent host --server https://…"``.
        :returns: The remote command's exit code.
        :raises KeyboardInterrupt: Re-raised after stopping the remote
            process when the user detaches with Ctrl-C.
        """
        _run_dir, pidfile = foreground_pidfile()
        process = self.stream_exec(
            sandbox_id,
            f"{foreground_record_prefix(pidfile)}TERM=xterm-256color exec {command}",
        )
        try:
            for line in process.lines:
                click.echo(line, nl=False)
            return process.wait()
        except KeyboardInterrupt:
            click.echo("\n  → detaching; stopping the remote process")
            with contextlib.suppress(click.ClickException):
                self.run(sandbox_id, foreground_kill_command(pidfile), check=False)
            raise

    def wheel_install_command(self, remote_tgz_path: str) -> str:
        """
        Overlay the shipped wheels onto the host image (see
        :func:`~omnigent.onboarding.sandboxes.base.host_image_wheel_install_command`).

        :param remote_tgz_path: Sandbox path of the shipped tarball.
        :returns: Shell command string for :meth:`run`.
        """
        return host_image_wheel_install_command(remote_tgz_path)

    def terminate(self, sandbox_id: str) -> None:
        """
        Kill a sandbox. A sandbox that no longer exists counts as success.

        :param sandbox_id: The sandbox to kill.
        """
        from sandboxplease import NotFoundError, SandboxEndedError

        client = self._client()
        try:
            handle = self._sandboxes.get(sandbox_id) or client.sandboxes.get(sandbox_id)
            handle.kill()
        except (NotFoundError, SandboxEndedError):
            pass
        finally:
            self._sandboxes.pop(sandbox_id, None)
