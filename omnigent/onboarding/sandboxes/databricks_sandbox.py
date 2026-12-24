"""
Databricks Sandbox launcher over the SDK's Sandbox service.

Drives `Databricks Sandbox <https://docs.databricks.com/aws/en/compute/serverless/sandbox>`_
through ``databricks-sdk``'s ``WorkspaceClient.sandbox`` (``>=0.159``) over
HTTPS only, so the server works anywhere it can reach the workspace API.

Every managed call acts as the host owner through their connected Databricks
account or a delegated Apps request (:meth:`~DatabricksSandboxLauncher.bind_owner_credential`).
Missing credentials cause :class:`OwnerCredentialMissingError`;
there is no shared server identity. See ``deploy/databricks/README.md``.
The separate CLI launcher uses the invoking machine's SDK credentials.
"""

from __future__ import annotations

import json
import logging
import os
import secrets
import shlex
import shutil
import tempfile
import threading
import time
from pathlib import Path
from typing import TYPE_CHECKING, Any, ClassVar

import click

from omnigent.host.identity import HOST_ID_ENV_VAR, HOST_NAME_ENV_VAR, HOST_TOKEN_ENV_VAR
from omnigent.onboarding.sandboxes.base import (
    OwnerCredentialMissingError,
    RemoteCommandResult,
    RemoteProcess,
    SandboxGoneError,
    SandboxLauncher,
    render_host_config_write_command,
    supervise_host_command,
)
from omnigent.onboarding.sandboxes.types import SandboxCapabilities
from omnigent.util.proxy_bearer import (
    PROXY_BEARER_FILE_ENV_VAR,
    PROXY_BEARER_SERVER_URL_ENV_VAR,
    SANDBOX_WORKSPACE_ENV_VAR,
)
from omnigent.version import VERSION as _OMNIGENT_VERSION

if TYPE_CHECKING:
    from collections.abc import Callable, Iterator, Mapping, Sequence

    from databricks.sdk.service.sandbox import SandboxState

    from omnigent.onboarding.sandboxes.types import RepoWorkspace

_logger = logging.getLogger(__name__)

# Longest single remote command (git clone of a large repo, a bootstrap
# install). The server clamps execution_timeout to its own ceiling.
_EXEC_TIMEOUT_S: int = 1800
# Client HTTP timeout for exec calls: above _EXEC_TIMEOUT_S so a still-running
# command is not cut off client-side (which the SDK would retry).
_EXEC_HTTP_TIMEOUT_S: int = _EXEC_TIMEOUT_S + 120
_STATE_TIMEOUT_S: float = 600.0
_STATE_POLL_S: float = 1.0

# Under $HOME, the only sandbox storage that survives a stop / resume cycle.
_HOST_LOG_DIR: str = "$HOME/.omnigent"
_HOST_LOG: str = f"{_HOST_LOG_DIR}/host.log"
# Held by the running host supervisor; a replayed launch fails to take it and exits.
_HOST_LOCK: str = f"{_HOST_LOG_DIR}/host.lock"

_SDK_TOO_OLD = (
    "the 'databricks' sandbox provider needs databricks-sdk[sandbox]>=0.159 "
    "(pip install -U 'omnigent[databricks]')"
)

#: Seconds the launcher reuses one resolved owner token before asking the
#: server again, to limit store reads while polling state.
_OWNER_TOKEN_CACHE_S: float = 60.0

# Run before every command: commands start outside $HOME, so begin there.
_HOME_PRELUDE: str = (
    'cd "$HOME" || exit 1; '
    # User-level tool installs (e.g. a bootstrap `uv tool install omnigent`)
    # must shadow the image's baked /usr/local/bin/omnigent.
    'export PATH="$HOME/.local/bin:$PATH"; '
)


def _sandbox_sdk() -> Any:
    """The SDK's ``databricks.sdk.service.sandbox`` module, or an upgrade error."""
    try:
        from databricks.sdk.mixins.sandbox import StreamMode  # noqa: F401 - streaming, 0.153+
        from databricks.sdk.service import sandbox

        if not hasattr(sandbox.SandboxAPI, "upload_file"):
            raise ImportError("Sandbox file uploads are unavailable")
    except ImportError as exc:
        raise click.ClickException(_SDK_TOO_OLD) from exc
    return sandbox


def _resource_name(sandbox_id: str) -> str:
    """The SDK resource name for *sandbox_id* (``sandboxes/<id>``)."""
    return f"sandboxes/{sandbox_id}"


def _duration(seconds: int) -> Any:
    """A protobuf ``Duration`` of *seconds*, as the Sandbox service expects."""
    from google.protobuf.duration_pb2 import Duration

    return Duration(seconds=seconds)


def _state_of(sandbox: Any) -> SandboxState | None:
    """Return a Sandbox's lifecycle state, or ``None`` when absent / unknown."""
    status = getattr(sandbox, "status", None)
    return getattr(status, "state", None)


def _is_not_found(exc: Exception) -> bool:
    """Whether an SDK error is a 404 / NOT_FOUND (REST or gRPC)."""
    from databricks.sdk.errors import NotFound

    if isinstance(exc, NotFound):
        return True
    code = getattr(exc, "code", None)  # grpc.RpcError from a streaming exec
    return callable(code) and getattr(code(), "name", "") == "NOT_FOUND"


def _reraise_owner_refusal(exc: Exception) -> None:
    """Re-raise an owner-credential refusal unwrapped, so its message reaches the user."""
    if isinstance(exc, OwnerCredentialMissingError):
        raise exc


def _normalize_host(host: str) -> str:
    """``https://host`` without a trailing slash, lower-cased, for comparisons."""
    value = host.strip().rstrip("/").lower()
    if value and "://" not in value:
        value = f"https://{value}"
    return value


_NOT_CONNECTED_MESSAGE = (
    "Connect Databricks first: this server runs Databricks Sandboxes as your own "
    "Databricks identity. Open Settings → Connections → Databricks, connect your "
    "workspace, then try again."
)


def _owner_token_strategy(token: Callable[[], str]) -> Any:
    """An SDK ``CredentialsStrategy`` that authenticates every request as the owner.

    *token* is called per request (it caches internally), so a long-lived
    client always sends the owner's current, server-refreshed token. Built
    here rather than at module scope so importing this module never needs
    ``databricks-sdk``.
    """
    from databricks.sdk.credentials_provider import CredentialsStrategy

    class _OwnerTokenStrategy(CredentialsStrategy):
        def auth_type(self) -> str:
            return "omnigent-owner-oauth"

        def __call__(self, cfg: Any) -> Callable[[], dict[str, str]]:
            del cfg
            return lambda: {"Authorization": f"Bearer {token()}"}

    return _OwnerTokenStrategy()


class _DatabricksRemoteProcess(RemoteProcess):
    """:class:`RemoteProcess` over an SDK ``CommandProcess`` (stderr merged into stdout)."""

    def __init__(self, process: Any, kill: Callable[[int], None]) -> None:
        self._process = process
        self._kill = kill
        self._lines: Iterator[str] = iter(process.stdout)
        self._closed = False

    @property
    def lines(self) -> Iterator[str]:
        return self._lines

    def wait(self) -> int:
        return int(self._process.wait())

    def close(self) -> None:
        if self._closed:
            return
        self._closed = True
        # The SDK's close() only drops the client stream; the command keeps
        # running, so stop it by the pid its start event reported.
        try:
            if self._process.exit_code is None and self._process.pid:
                self._kill(int(self._process.pid))
        except Exception as exc:
            # Logged, not raised: it would otherwise mask the caller's Ctrl-C.
            _logger.warning("Could not stop remote Databricks Sandbox command: %s", exc)
        finally:
            self._process.close()


class DatabricksSandboxLauncher(SandboxLauncher):
    """
    Managed-host launcher for Databricks Sandbox, acting as each host's owner.

    :param sandbox_id_prefix: Prefix for client-chosen sandbox ids, e.g.
        ``"omnigent"`` → ``omnigent-1a2b3c4d5e``.
    :param inactivity_timeout_s: Idle seconds before the platform stops the
        sandbox, or ``None`` for the workspace default. A stopped sandbox is
        resumed (and its host re-bootstrapped) on the session's next turn.
    :param bootstrap_command: Shell command run before every host start (first
        launch and every resume), e.g. a ``uv tool install`` that pins the
        in-sandbox omnigent to the server's version. ``None`` runs the
        image's baked ``omnigent``.
    :param proxy_bearer: Provision the launcher's own short-lived OAuth bearer
        into the sandbox (``~/.omnigent/proxy-bearer``, mode 600) and point the
        host at it (:data:`~omnigent.util.proxy_bearer.PROXY_BEARER_FILE_ENV_VAR`).
        For older images without a native OAuth bearer. Refreshed on every start, resume,
        and keepalive. The bearer is the owner's own token.
    :param workspace_host: The only workspace an owner's connection may
        target, e.g.
        ``"https://my-workspace.cloud.databricks.com"``. A connection to any
        other workspace is refused (its sandbox could not reach this server's
        front door). ``None`` accepts the connection's workspace as-is.
    :param image_uri: Unity Catalog container image URI, including its version.
        ``None`` uses the workspace's default sandbox image.
    :param api_scopes: Requested workspace scopes, empty for no credentials,
        or ``None`` for the workspace default.
    :param persistence_enabled: Request a persistent home for stop and resume.
    :param native_proxy_bearer: Use the sandbox's rotating token for Apps.
    :param apps_obo: Act on a verified Apps request instead of a stored connection.
    """

    provider: ClassVar[str] = "databricks"
    can_resume: ClassVar[bool] = True
    supports_cli_bootstrap: ClassVar[bool] = False

    def __init__(
        self,
        *,
        sandbox_id_prefix: str | None = None,
        inactivity_timeout_s: int | None = None,
        bootstrap_command: str | None = None,
        proxy_bearer: bool = False,
        workspace_host: str | None = None,
        image_uri: str | None = None,
        api_scopes: Sequence[str] | None = None,
        persistence_enabled: bool | None = None,
        native_proxy_bearer: bool = False,
        apps_obo: bool = False,
    ) -> None:
        if apps_obo and (api_scopes is None or not workspace_host):
            raise ValueError("apps_obo requires workspace_host and explicit api_scopes")
        self._apps_obo = apps_obo
        if proxy_bearer and api_scopes is not None:
            raise ValueError("proxy_bearer would bypass the sandbox's api_scopes")
        if native_proxy_bearer and (not api_scopes or not workspace_host):
            raise ValueError(
                "native_proxy_bearer requires workspace_host and non-empty api_scopes"
            )
        self._native_proxy_bearer = native_proxy_bearer
        self._proxy_bearer = proxy_bearer
        self._prefix = sandbox_id_prefix or "omnigent"
        self._inactivity_timeout_s = inactivity_timeout_s
        self._bootstrap_command = bootstrap_command
        self._workspace_host = _normalize_host(workspace_host) if workspace_host else None
        self._image_uri = image_uri
        self.api_scopes = api_scopes
        self.persistence_enabled = persistence_enabled
        self._owner_resolver: Callable[[], Mapping[str, object] | None] | None = None
        self._owner_token: tuple[str, float] | None = None
        self._owner_lock = threading.Lock()
        self._client: Any = None

    @property
    def capabilities(self) -> SandboxCapabilities:
        """Managed launch + resume + terminate + non-PTY streaming exec."""
        return SandboxCapabilities(
            cli_bootstrap=self.supports_cli_bootstrap,
            managed_launch=True,
            local_port_forward=False,
            resume_stopped=True,
            programmatic_terminate=True,
            file_copy=True,
            streaming_exec=True,
            foreground_exec=True,
            git_clone_options=True,
        )

    # ── Owner identity ──────────────────────────────────

    @property
    def owner_credential_provider(self) -> str | None:
        """Select exactly one source of owner credentials."""
        return "databricks_obo" if self._apps_obo else "databricks"

    def bind_owner_credential(self, resolve: Callable[[], Mapping[str, object] | None]) -> None:
        """Bind the resolver for the host owner's Databricks credential."""
        self._owner_resolver = resolve
        self._owner_token = None
        self._client = None

    def _resolve_owner(self) -> tuple[str, str]:
        """Return the owner's ``(access_token, workspace_host)`` or refuse.

        :raises OwnerCredentialMissingError: No resolver is bound (the server
            has no Databricks account connection configured), the owner has not connected, or their
            connection targets a workspace other than :attr:`_workspace_host`.
        """
        if not self._apps_obo and self._owner_resolver is None:
            raise OwnerCredentialMissingError(
                "Databricks Sandboxes run as each user's own Databricks identity, but "
                "this server has no Databricks account connection configured — set "
                "OMNIGENT_DATABRICKS_CLIENT_ID / _CLIENT_SECRET"
            )
        payload = self._owner_resolver() if self._owner_resolver else None
        token = payload.get("token") if payload else None
        host = payload.get("workspace_host") if payload else None
        if self._apps_obo and (
            host != self._workspace_host or not isinstance(token, str) or not token
        ):
            raise OwnerCredentialMissingError(
                "Databricks Apps user authorization for this sandbox owner and workspace "
                "is required. Retry from the app as the owner."
            )
        if not isinstance(token, str) or not token or not isinstance(host, str) or not host:
            raise OwnerCredentialMissingError(_NOT_CONNECTED_MESSAGE)
        host = _normalize_host(host)
        if self._workspace_host is not None and host != self._workspace_host:
            raise OwnerCredentialMissingError(
                f"your Databricks connection is for {host}, but this server's sandboxes "
                f"run in {self._workspace_host}. Reconnect Databricks to that workspace "
                "(Settings → Connections → Databricks), then try again."
            )
        return token, host

    def _owner_access_token(self) -> str:
        """The owner's current token, re-resolved at most every 60s (thread-safe)."""
        if self._apps_obo:
            return self._resolve_owner()[0]
        with self._owner_lock:
            cached = self._owner_token
            if cached is not None and time.monotonic() - cached[1] < _OWNER_TOKEN_CACHE_S:
                return cached[0]
            token, _host = self._resolve_owner()
            self._owner_token = (token, time.monotonic())
            return token

    # ── SDK plumbing ────────────────────────────────────

    def _workspace_config(self) -> Any:
        """Require owner credentials without falling back to SDK defaults."""
        from databricks.sdk.config import Config

        token, host = self._resolve_owner()
        if not self._apps_obo:
            with self._owner_lock:
                self._owner_token = (token, time.monotonic())
        return Config(
            host=host,
            credentials_strategy=_owner_token_strategy(self._owner_access_token),
            http_timeout_seconds=_EXEC_HTTP_TIMEOUT_S,
        )

    def _workspace_client(self) -> Any:
        """Return the SDK ``WorkspaceClient`` (built lazily, cached)."""
        if self._client is None:
            _sandbox_sdk()
            try:
                from databricks.sdk import WorkspaceClient
            except ImportError as exc:  # pragma: no cover - extra not installed
                raise click.ClickException(
                    "the 'databricks' sandbox provider needs databricks-sdk "
                    "(pip install 'omnigent[databricks]')"
                ) from exc
            # Attribute sandbox CRUD + exec traffic to the Omnigent Databricks
            # integration. This is deterministic, unlike the meta-harness/omnigent
            # User-Agent marker, which is set only inside the in-sandbox runner
            # (runner/_entry.py) and so is absent from these server-side calls.
            config = self._workspace_config()
            config.with_user_agent_extra("omnigent-oss", _OMNIGENT_VERSION)
            self._client = WorkspaceClient(config=config)
        return self._client

    def _sandboxes(self) -> Any:
        """The SDK's Sandbox service (``WorkspaceClient.sandbox``)."""
        return self._workspace_client().sandbox

    def _get(self, sandbox_id: str) -> Any:
        try:
            return self._sandboxes().get_sandbox(_resource_name(sandbox_id))
        except Exception as exc:
            _reraise_owner_refusal(exc)
            if _is_not_found(exc):
                raise SandboxGoneError(
                    f"Databricks Sandbox '{sandbox_id}' no longer exists"
                ) from exc
            raise click.ClickException(
                f"could not read Databricks Sandbox '{sandbox_id}': {exc}"
            ) from exc

    def _wait_for(self, sandbox_id: str, target: SandboxState) -> float:
        """Poll until the sandbox reaches *target*; return seconds waited."""
        start = time.monotonic()
        last: SandboxState | None = None
        while time.monotonic() - start < _STATE_TIMEOUT_S:
            sandbox = self._get(sandbox_id)
            last = _state_of(sandbox)
            if last == target:
                if target == _sandbox_sdk().SandboxState.SANDBOX_STATE_RUNNING:
                    self._check_spec(sandbox)
                return time.monotonic() - start
            time.sleep(_STATE_POLL_S)
        raise click.ClickException(
            f"Databricks Sandbox '{sandbox_id}' did not reach {target.value} within "
            f"{_STATE_TIMEOUT_S:.0f}s (last state {last.value if last else 'unknown'})"
        )

    # ── Lifecycle ───────────────────────────────────────

    def prepare(self) -> None:
        """Fail fast when credentials or the SDK's Sandbox API are missing."""
        try:
            # The listing is a lazy iterator; pulling one item forces the request.
            next(iter(self._sandboxes().list_sandboxes(page_size=1)), None)
        except click.ClickException:
            raise
        except Exception as exc:
            _reraise_owner_refusal(exc)
            raise click.ClickException(
                f"could not reach the Databricks Sandbox API: {exc}"
            ) from exc

    def _check_spec(self, sandbox: Any) -> None:
        if self.persistence_enabled is not None:
            storage = getattr(sandbox.spec, "storage", None)
            if not storage or storage.persistence_enabled != self.persistence_enabled:
                raise click.ClickException("Sandbox storage does not match persistence_enabled")
        if self.api_scopes is None:
            return
        identity = getattr(sandbox.spec, "identity", None)
        if identity is None or set(identity.api_scopes or ()) != set(self.api_scopes):
            raise click.ClickException(
                "Sandbox identity does not match api_scopes. "
                "Create a new sandbox with the requested scopes."
            )

    def provision(self, name: str) -> str:
        """Create a sandbox labelled *name* and wait for it to run."""
        sdk = _sandbox_sdk()
        sandbox_id = f"{self._prefix}-{secrets.token_hex(5)}"
        spec = None
        options: dict[str, Any] = {}
        if self.api_scopes is not None:
            if not hasattr(sdk, "IdentitySpec"):
                raise click.ClickException(
                    "Sandbox API scopes require databricks-sdk[sandbox]>=0.177"
                )
            options["identity"] = sdk.IdentitySpec(api_scopes=list(self.api_scopes))
        if self.persistence_enabled is not None:
            if not hasattr(sdk, "StorageSpec"):
                raise click.ClickException(
                    "Sandbox persistence requires databricks-sdk[sandbox]>=0.177"
                )
            options["storage"] = sdk.StorageSpec(persistence_enabled=self.persistence_enabled)
        if options or self._inactivity_timeout_s is not None or self._image_uri is not None:
            spec = sdk.SandboxSpec(
                **options,
                compute=(
                    sdk.ComputeSpec(inactivity_timeout=_duration(self._inactivity_timeout_s))
                    if self._inactivity_timeout_s is not None
                    else None
                ),
                environment=(
                    sdk.EnvironmentSpec(image_uri=self._image_uri)
                    if self._image_uri is not None
                    else None
                ),
            )
        click.echo(f"▸ Creating Databricks Sandbox '{sandbox_id}' ({name})")
        try:
            self._sandboxes().create_sandbox(
                sdk.Sandbox(display_name=name, spec=spec), sandbox_id=sandbox_id
            )
        except Exception as exc:
            _reraise_owner_refusal(exc)
            raise click.ClickException(f"could not create a Databricks Sandbox: {exc}") from exc
        try:
            waited = self._wait_for(sandbox_id, sdk.SandboxState.SANDBOX_STATE_RUNNING)
        except Exception:
            try:
                self.terminate(sandbox_id)
            except Exception as cleanup_exc:  # keep the original error
                click.echo(f"  → warning: could not delete Sandbox '{sandbox_id}': {cleanup_exc}")
            raise
        click.echo(f"  → {sandbox_id} running after {waited:.1f}s")
        return sandbox_id

    def resume(self, sandbox_id: str) -> None:
        """Start a stopped (or stopping) sandbox in place and wait for RUNNING."""
        states = _sandbox_sdk().SandboxState
        sandbox = self._get(sandbox_id)
        self._check_spec(sandbox)
        state = _state_of(sandbox)
        if state == states.SANDBOX_STATE_RUNNING:
            return
        if state == states.SANDBOX_STATE_STOPPING:
            self._wait_for(sandbox_id, states.SANDBOX_STATE_STOPPED)
            state = states.SANDBOX_STATE_STOPPED
        if state == states.SANDBOX_STATE_STOPPED:
            click.echo(f"▸ Starting Databricks Sandbox '{sandbox_id}'")
            try:
                self._sandboxes().start_sandbox(_resource_name(sandbox_id))
            except Exception as exc:
                _reraise_owner_refusal(exc)
                if _is_not_found(exc):
                    raise SandboxGoneError(
                        f"Databricks Sandbox '{sandbox_id}' no longer exists"
                    ) from exc
                # A concurrent start already won; fall through to the wait.
                if "already active" not in str(exc):
                    raise click.ClickException(
                        f"could not start Databricks Sandbox '{sandbox_id}': {exc}"
                    ) from exc
        self._wait_for(sandbox_id, states.SANDBOX_STATE_RUNNING)

    def is_running(self, sandbox_id: str) -> bool | None:
        """Map the control-plane state onto running / not running / unknown."""
        states = _sandbox_sdk().SandboxState
        try:
            state = _state_of(self._get(sandbox_id))
        except SandboxGoneError:
            return False
        except click.ClickException:
            return None
        # PENDING is still coming up, and commands wait for RUNNING.
        if state in (states.SANDBOX_STATE_RUNNING, states.SANDBOX_STATE_PENDING):
            return True
        if state in (states.SANDBOX_STATE_STOPPED, states.SANDBOX_STATE_STOPPING):
            return False
        return None

    def terminate(self, sandbox_id: str) -> None:
        """Delete the sandbox; an already-absent sandbox counts as success."""
        try:
            self._sandboxes().delete_sandbox(_resource_name(sandbox_id))
        except Exception as exc:
            _reraise_owner_refusal(exc)
            if _is_not_found(exc):
                return
            raise click.ClickException(
                f"could not delete Databricks Sandbox '{sandbox_id}': {exc}"
            ) from exc

    # ── Transport ───────────────────────────────────────

    def put(self, sandbox_id: str, local_path: Path, remote_path: str) -> None:
        """Upload a local file through the native sandbox Files API."""
        if not remote_path.startswith("/"):
            raise click.ClickException("Databricks Sandbox upload paths must be absolute")
        try:
            with local_path.open("rb") as contents:
                self._sandboxes().upload_file(
                    _resource_name(sandbox_id), contents=contents, path=remote_path
                )
        except Exception as exc:
            _reraise_owner_refusal(exc)
            if _is_not_found(exc):
                raise SandboxGoneError(
                    f"Databricks Sandbox '{sandbox_id}' no longer exists"
                ) from exc
            raise click.ClickException(
                f"could not upload a file to Databricks Sandbox '{sandbox_id}': {exc}"
            ) from exc

    def download(self, sandbox_id: str, remote_path: str, local_path: Path) -> None:
        """Publish the complete download without overwriting an existing file."""
        if not remote_path.startswith("/"):
            raise click.ClickException("Databricks Sandbox download paths must be absolute")
        try:
            with tempfile.TemporaryDirectory(dir=local_path.parent) as stage:
                target = Path(stage) / "download"
                response = self._sandboxes().download_file(
                    _resource_name(sandbox_id), path=remote_path
                )
                if response.contents is None:
                    raise click.ClickException("Sandbox download returned no content stream")
                with response.contents as contents, target.open("xb") as output:
                    target.chmod(0o600)
                    shutil.copyfileobj(contents, output)
                    if response.content_length is not None and output.tell() != int(
                        response.content_length
                    ):
                        raise click.ClickException("Incomplete sandbox download")
                os.link(target, local_path)
        except FileExistsError as exc:
            raise click.ClickException(f"Destination already exists: {local_path}") from exc
        except Exception as exc:
            _reraise_owner_refusal(exc)
            raise click.ClickException(f"Sandbox download failed: {exc}") from exc

    def run(
        self,
        sandbox_id: str,
        command: str,
        *,
        check: bool = True,
        envs: dict[str, str] | None = None,
    ) -> RemoteCommandResult:
        """
        Run *command* under ``bash -c`` via ``execute_command_sync``.

        The SDK retries after a connection error or timeout, so *command* may
        run twice; the host launch holds :data:`_HOST_LOCK` for that reason.

        :param envs: Extra environment for the remote process. Carried in the
            API request body, so secrets passed here never appear in the
            sandbox's process argv (unlike an ``ENV=value cmd`` prefix).
        """
        statuses = _sandbox_sdk().ExecuteCommandStatus
        try:
            response = self._sandboxes().execute_command_sync(
                _resource_name(sandbox_id),
                "/bin/bash",
                args=["-c", _HOME_PRELUDE + command],
                envs=envs or None,
                execution_timeout=_duration(_EXEC_TIMEOUT_S),
            )
        except Exception as exc:
            _reraise_owner_refusal(exc)
            if _is_not_found(exc):
                raise SandboxGoneError(
                    f"Databricks Sandbox '{sandbox_id}' no longer exists"
                ) from exc
            raise click.ClickException(
                f"command execution failed on Databricks Sandbox '{sandbox_id}': {exc}"
            ) from exc
        status = response.status
        stdout = response.stdout or ""
        stderr = response.stderr or ""
        if response.truncated:
            stderr += "\n[omnigent: output truncated by the sandbox exec API]\n"
        if status == statuses.EXECUTE_COMMAND_STATUS_TIMED_OUT:
            returncode = 124
            stderr += f"\n[omnigent: command timed out after {_EXEC_TIMEOUT_S}s]\n"
        elif response.exit_code is None:
            # An unrecognized status decodes to None; treat it as a failure.
            returncode = 0 if status == statuses.EXECUTE_COMMAND_STATUS_COMPLETED else 1
        else:
            returncode = int(response.exit_code)
        if check and returncode != 0:
            detail = (stderr.strip() or stdout.strip())[-2000:]
            raise click.ClickException(
                f"Remote command failed on Databricks Sandbox '{sandbox_id}' "
                f"(exit {returncode}, {status.value if status else 'unknown'}): {detail}"
            )
        return RemoteCommandResult(returncode=returncode, stdout=stdout, stderr=stderr)

    # ── Streaming exec ──────────────────────────────────

    def _kill_tree(self, sandbox_id: str, pid: int) -> None:
        """SIGTERM *pid* and its children (the shell may have forked the command)."""
        self.run(sandbox_id, f"pkill -TERM -P {pid}; kill -TERM {pid}", check=False)

    def stream_exec(self, sandbox_id: str, command: str, *, pty: bool = False) -> RemoteProcess:
        """Spawn *command* and stream its combined output; ``close()`` stops it.

        The SDK starts a streaming command exactly once (no retry), unlike
        :meth:`run`. The Sandbox API has no PTY, so ``pty=True`` is refused.
        """
        return self._stream(sandbox_id, command, pty=pty)

    def _stream(
        self,
        sandbox_id: str,
        command: str,
        *,
        pty: bool = False,
        envs: dict[str, str] | None = None,
    ) -> RemoteProcess:
        if pty:
            raise self._capability_error("stream a remote process with a PTY")
        from databricks.sdk.mixins.sandbox import StreamMode

        try:
            process = self._sandboxes().execute_command(
                _resource_name(sandbox_id),
                "/bin/bash",
                args=["-c", _HOME_PRELUDE + command],
                envs=envs,
                stderr=StreamMode.STDOUT,
            )
        except Exception as exc:
            _reraise_owner_refusal(exc)
            if _is_not_found(exc):
                raise SandboxGoneError(
                    f"Databricks Sandbox '{sandbox_id}' no longer exists"
                ) from exc
            raise click.ClickException(
                f"could not start a command on Databricks Sandbox '{sandbox_id}': {exc}"
            ) from exc
        return _DatabricksRemoteProcess(process, lambda pid: self._kill_tree(sandbox_id, pid))

    def exec_foreground(self, sandbox_id: str, command: str) -> int:
        """Run *command*, echoing its output locally until it exits; Ctrl-C stops it."""
        # Native harnesses spawn tmux, which refuses a dumb/unset TERM.
        process = self._stream(sandbox_id, f"exec {command}", envs={"TERM": "xterm-256color"})
        try:
            for line in process.lines:
                click.echo(line, nl=False)
            return process.wait()
        except KeyboardInterrupt:
            click.echo("\n  → detaching; stopping the remote process")
            raise
        finally:
            process.close()

    # ── Front-door bearer (Databricks Apps OAuth proxy) ──

    def _current_bearer(self) -> str:
        """Return the owner's current access token (from the SDK auth)."""
        header = self._workspace_client().config.authenticate().get("Authorization", "")
        token = header.removeprefix("Bearer ").strip()
        if not token:
            raise click.ClickException("could not mint a bearer for the sandbox host")
        return token

    def _write_proxy_bearer(self, sandbox_id: str) -> str:
        """Atomically (re)write the proxy bearer file; return its absolute path."""
        result = self.run(
            sandbox_id,
            'umask 077; mkdir -p "$HOME/.omnigent" && '
            'printf %s "$OMNIGENT_PROXY_BEARER_VALUE" > "$HOME/.omnigent/proxy-bearer.tmp" && '
            'mv -f "$HOME/.omnigent/proxy-bearer.tmp" "$HOME/.omnigent/proxy-bearer" && '
            'printf %s "$HOME/.omnigent/proxy-bearer"',
            envs={"OMNIGENT_PROXY_BEARER_VALUE": self._current_bearer()},
        )
        return result.stdout.strip()

    def keep_alive(self, sandbox_id: str) -> bool | None:
        """
        Run a command on a RUNNING sandbox so it is not idle-stopped mid-session.

        The command refreshes the proxy bearer when enabled, else is a no-op.
        Never execs into a stopped sandbox: exec-sync auto-starts it, which
        would defeat the platform's idle stop once the session is idle.
        """
        states = _sandbox_sdk().SandboxState
        try:
            if _state_of(self._get(sandbox_id)) != states.SANDBOX_STATE_RUNNING:
                return None
            if self._proxy_bearer:
                self._write_proxy_bearer(sandbox_id)
            else:
                self.run(sandbox_id, "true")
        except (click.ClickException, SandboxGoneError) as exc:
            click.echo(f"  → warning: could not keep Databricks Sandbox {sandbox_id} alive: {exc}")
            return False
        return True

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
        on_stage: Callable[[str], None] | None = None,
    ) -> str:
        """
        Re-bootstrap and start ``omnigent host``.

        Runs on first launch AND on every wake (the platform restarts the box
        but not its processes). Any previous host supervisor is stopped first
        so a wake racing a still-alive host never leaves two hosts flapping one
        registration; then the optional :attr:`bootstrap_command` runs, then the
        workspace is prepared and the host is started detached under the
        standard restart supervisor.
        """
        if self.api_scopes is not None or self.persistence_enabled is not None:
            self._check_spec(self._get(sandbox_id))
        self.run(
            sandbox_id,
            # `[o]` keeps the pattern from matching this very bash -c argv.
            # Wait for the old host to exit only when there was one to stop.
            "pkill -f '[o]mnigent host' >/dev/null 2>&1 && sleep 1; true",
            check=False,
        )
        launch_envs: dict[str, str] = {}
        if self._native_proxy_bearer and self._workspace_host:
            launch_envs[SANDBOX_WORKSPACE_ENV_VAR] = self._workspace_host
            launch_envs[PROXY_BEARER_SERVER_URL_ENV_VAR] = server_url
        if self._proxy_bearer:
            launch_envs[PROXY_BEARER_FILE_ENV_VAR] = self._write_proxy_bearer(sandbox_id)
            launch_envs[PROXY_BEARER_SERVER_URL_ENV_VAR] = server_url
        if self._bootstrap_command:
            if on_stage is not None:
                on_stage("starting")
            self.run(sandbox_id, self._bootstrap_command)
        workspace = self.prepare_workspace(sandbox_id, repos=repos, on_stage=on_stage)
        if on_stage is not None:
            on_stage("starting")
        # Resumable: always (re)write, so a removed host_config is cleaned up.
        self.run(sandbox_id, render_host_config_write_command(host_config or {}))
        # The launch token rides in the exec request's `envs`, inherited by the
        # detached supervisor and every host restart — never in argv, where any
        # process in the sandbox could read it from `ps`.
        supervised = supervise_host_command(f"omnigent host --server {shlex.quote(server_url)}")
        # exec-sync waits on every holder of its pipes, so the host must fully
        # detach (setsid, redirects, </dev/null). Paths are double-quoted (not
        # shlex-quoted) so the remote shell expands $HOME.
        launch = (
            f'mkdir -p "{_HOST_LOG_DIR}"; '
            f'setsid nohup flock -n "{_HOST_LOCK}" sh -c {shlex.quote(supervised)} '
            f'>> "{_HOST_LOG}" 2>&1 < /dev/null & echo launched'
        )
        self.run(
            sandbox_id,
            launch,
            envs={
                HOST_TOKEN_ENV_VAR: token,
                HOST_ID_ENV_VAR: host_id,
                HOST_NAME_ENV_VAR: host_name,
                **launch_envs,
            },
        )
        return workspace


class DatabricksSandboxCliLauncher(DatabricksSandboxLauncher):
    """CLI bootstrap using the invoking machine's Databricks SDK authentication."""

    supports_cli_bootstrap: ClassVar[bool] = True

    @property
    def owner_credential_provider(self) -> str | None:
        return None

    def _workspace_config(self) -> Any:
        from databricks.sdk.config import Config

        config = Config(http_timeout_seconds=_EXEC_HTTP_TIMEOUT_S)
        if self._workspace_host and _normalize_host(config.host or "") != self._workspace_host:
            raise click.ClickException(
                "The local Databricks workspace does not match the server's workspace. "
                "Select a matching Databricks profile or check --server."
            )
        return config

    def attach(self, sandbox_id: str) -> None:
        """Validate an existing sandbox and resume it when stopped."""
        self.resume(sandbox_id)

    def cli_host_command(self, sandbox_id: str, server_url: str, host_name: str | None) -> str:
        """Keep just the host identity across restarts of images with a volatile config symlink."""
        self.attach(sandbox_id)
        script = """
import json, os, pathlib, sys, uuid
home = pathlib.Path.home() / '.omnigent'
config = home / 'config.yaml'
if config.is_symlink():
    saved = home / 'sandbox-identity.json'
    if saved.exists():
        identity = json.loads(saved.read_text())
    else:
        host = {}
        if config.exists():
            import yaml
            host = (yaml.safe_load(config.read_text()) or {}).get('host') or {}
        identity = {
            'host_id': host.get('host_id') or uuid.uuid4().hex,
            'name': host.get('name') or sys.argv[1],
        }
    if sys.argv[2]:
        identity['name'] = sys.argv[2]
    temporary = saved.with_suffix(f'.{os.getpid()}.tmp')
    temporary.write_text(json.dumps(identity))
    temporary.replace(saved)
    print(json.dumps(identity))
"""
        result = self.run(
            sandbox_id, shlex.join(["python3", "-c", script, sandbox_id, host_name or ""])
        )
        if not result.stdout.strip():
            return super().cli_host_command(sandbox_id, server_url, host_name)
        identity = json.loads(result.stdout)
        return shlex.join(
            [
                "env",
                f"{HOST_ID_ENV_VAR}={identity['host_id']}",
                f"{HOST_NAME_ENV_VAR}={identity['name']}",
                "omnigent",
                "host",
                "--server",
                server_url,
            ]
        )

    def forward_http(self, sandbox_id: str, remote_port: int, *, local_port: int = 0) -> Any:
        """Open the SDK's loopback HTTP listener, not a raw OAuth callback tunnel."""
        forward = getattr(self._sandboxes(), "forward", None)
        if forward is None:
            raise click.ClickException(
                "Sandbox HTTP forwarding requires databricks-sdk[sandbox]>=0.180"
            )
        try:
            return forward(_resource_name(sandbox_id), remote_port, local_port=local_port)
        except Exception as exc:
            raise click.ClickException(f"Could not forward sandbox port: {exc}") from exc

    def wheel_install_command(self, remote_tgz_path: str) -> str:
        """Install local wheels in a user-owned tool environment, not the base image."""
        return (
            "stage=$(mktemp -d) || exit 1; "
            "trap 'rm -rf \"$stage\"' EXIT; "
            f'tar xzf {shlex.quote(remote_tgz_path)} -C "$stage" && '
            "uv tool install --force "
            '--with "$stage"/omnigent_client-*.whl '
            '--with "$stage"/omnigent_ui_sdk-*.whl '
            '"$stage"/omnigent-*.whl'
        )
