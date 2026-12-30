"""Native Pi TUI wrapper for the Omnigent CLI."""

from __future__ import annotations

import asyncio
import json
import logging
import os
import shutil
from collections.abc import Callable, Mapping, Sequence
from dataclasses import dataclass
from pathlib import Path
from tempfile import TemporaryDirectory

import click
import httpx
import yaml

from omnigent._platform import resolve_cli_binary
from omnigent._runner_startup import RunnerStartupProgress, runner_startup_progress
from omnigent._wrapper_labels import PI_NATIVE_WRAPPER_VALUE as _WRAPPER_LABEL_VALUE
from omnigent._wrapper_labels import WRAPPER_LABEL_KEY as _WRAPPER_LABEL_KEY
from omnigent.conversation_browser import conversation_url, open_conversation_link_if_enabled
from omnigent.entities.session_resources import terminal_resource_id
from omnigent.harnesses.pi_native.bridge import bridge_dir_for_session_id
from omnigent.host.daemon_launch import (
    error_text,
    launch_or_reuse_daemon_runner,
    open_daemon_client,
    wait_for_host_online,
    wait_for_runner_online,
)
from omnigent.native._native_resume_hint import echo_native_resume_hint
from omnigent.native.native_coding_agents import native_shell_terminal_spec
from omnigent.native.native_terminal import (
    DAEMON_HOST_ONLINE_TIMEOUT_S as _DAEMON_HOST_ONLINE_TIMEOUT_S,
)
from omnigent.native.native_terminal import (
    DAEMON_RUNNER_ONLINE_TIMEOUT_S as _DAEMON_RUNNER_ONLINE_TIMEOUT_S,
)
from omnigent.native.native_terminal import (
    DAEMON_TERMINAL_READY_TIMEOUT_S as _DAEMON_TERMINAL_READY_TIMEOUT_S,
)
from omnigent.native.native_terminal import bind_session_runner as _bind_session_runner
from omnigent.native.native_terminal import (
    normalize_extra_args as _normalize_extra_args,
)
from omnigent.native.native_terminal import url_component
from omnigent.util.json_types import JsonObject as _JsonObject

_logger = logging.getLogger(__name__)


_DEFAULT_PI_COMMAND = "pi"
_PI_PATH_ENV = "OMNIGENT_PI_PATH"
# Deprecated alias — remove in v0.8.0 (read via the legacy branch below, which warns).
_LEGACY_HARNESS_PI_PATH_ENV = "HARNESS_PI_PATH"
_AGENT_NAME = "pi-native-ui"
_TERMINAL_NAME = "pi"
_TERMINAL_SESSION_KEY = "main"
_SESSION_LABELS = {
    "omnigent.ui": "terminal",
    _WRAPPER_LABEL_KEY: _WRAPPER_LABEL_VALUE,
}


@dataclass(frozen=True)
class NativeHarnessIdentity:
    """The harness-specific seams the native launch machinery keys on.

    The daemon-runner launch path (session create/resume, terminal ensure,
    tmux attach) is protocol-generic: a harness that speaks pi's RPC protocol
    rides the exact same extension and terminal mechanics. What differs per
    harness is identity — the agent/bundle name, the wrapper label the resume
    picker filters on, the terminal resource name, and the display name in
    progress/error text. This descriptor carries those seams so a second
    pi-protocol harness (omp) can reuse the machinery instead of duplicating
    it. ``PI_IDENTITY`` is the default, so every existing call is unchanged.
    """

    agent_name: str
    wrapper_label: str
    terminal_name: str
    terminal_session_key: str
    display_name: str

    @property
    def session_labels(self) -> dict[str, str]:
        """The session metadata labels marking a session as this harness."""
        return {"omnigent.ui": "terminal", _WRAPPER_LABEL_KEY: self.wrapper_label}

    @property
    def bundle_filename(self) -> str:
        """The gzipped bundle part filename for ``POST /v1/sessions``."""
        return f"{self.agent_name}.tar.gz"

    def terminal_resource_id(self) -> str:
        """The deterministic terminal resource id for this harness."""
        return terminal_resource_id(self.terminal_name, self.terminal_session_key)


PI_IDENTITY = NativeHarnessIdentity(
    agent_name=_AGENT_NAME,
    wrapper_label=_WRAPPER_LABEL_VALUE,
    terminal_name=_TERMINAL_NAME,
    terminal_session_key=_TERMINAL_SESSION_KEY,
    display_name="Pi",
)


class PiNativeCliOutdatedError(RuntimeError):
    """The installed Pi CLI is below Omnigent's supported floor.

    The message names the installed version, the floor, and the upgrade
    command, so the native-terminal-start error path can show it verbatim.
    """


def check_pi_cli_version_floor(version: tuple[int, int, int]) -> None:
    """Fail the launch when the installed Pi CLI is below Omnigent's floor.

    A Pi older than the installer's ``min_version`` rejects ``--provider
    omnigent`` and exits 1, which otherwise surfaces as a generic
    terminal-start failure the person retries unchanged.

    :param version: Probed Pi CLI version, e.g. ``(0, 84, 2)``.
    :raises PiNativeCliOutdatedError: When *version* is below the floor.
    """
    from omnigent.onboarding.harness_install import (
        PI_KEY,
        harness_install_display,
        harness_install_spec,
    )

    spec = harness_install_spec(PI_KEY)
    floor = spec.min_version if spec is not None else None
    if floor is None or version >= tuple(int(part) for part in floor.split(".")):
        return
    installed = ".".join(str(part) for part in version)
    raise PiNativeCliOutdatedError(
        f"The installed Pi CLI ({installed}) is older than the minimum Omnigent "
        f"supports ({floor}). Upgrade with: {harness_install_display(PI_KEY)}, "
        "then start the session again."
    )


@dataclass(frozen=True)
class NativePiLaunch:
    """Resolved native Pi process launch."""

    executable: str
    argv: list[str]


@dataclass(frozen=True)
class LaunchedPiTerminal:
    """Terminal resource returned by the Omnigent runner launch path."""

    terminal_id: str
    tmux_socket: Path | None
    tmux_target: str | None


@dataclass(frozen=True)
class PreparedPiTerminal:
    """Prepared native Pi terminal attachment details."""

    session_id: str
    terminal_id: str
    tmux_socket: Path | None
    tmux_target: str | None
    reattached: bool


def _configured_pi_command(env: Mapping[str, str]) -> str:
    """Return the configured Pi executable name/path from *env*.

    Reads ``OMNIGENT_PI_PATH`` (canonical) then the deprecated
    ``HARNESS_PI_PATH`` (emitting a one-time-per-process deprecation warning
    via the shared helper so wording/dedupe stay consistent).
    """
    value = env.get(_PI_PATH_ENV, "").strip()
    if value:
        return value
    legacy = env.get(_LEGACY_HARNESS_PI_PATH_ENV, "").strip()
    if legacy:
        from omnigent.harness_startup_config import _warn_legacy_path

        _warn_legacy_path(_LEGACY_HARNESS_PI_PATH_ENV, _PI_PATH_ENV)
        return legacy
    return _DEFAULT_PI_COMMAND


def resolve_pi_executable(
    *,
    env: Mapping[str, str] | None = None,
    which: Callable[[str], str | None] | None = None,
) -> str:
    """
    Resolve the native Pi executable.

    :param env: Environment mapping to inspect. Defaults to ``os.environ``.
    :param which: Resolver hook for tests; defaults to ``shutil.which``.
    :returns: Absolute executable path.
    :raises click.ClickException: If no Pi CLI is available.
    """
    env = os.environ if env is None else env
    which = shutil.which if which is None else which
    command = _configured_pi_command(env)
    resolved = resolve_cli_binary(command, which=which)
    if resolved is None:
        raise click.ClickException(
            "Native Pi requires the 'pi' CLI on PATH. Install Pi, add it to PATH, "
            "or install it with: npm install -g @earendil-works/pi-coding-agent. "
            f"You can also set {_PI_PATH_ENV}=/path/to/pi."
        )
    return resolved


# Pi 0.79.0 added ``--approve``; 0.80.4 added the ``agent_settled`` RPC event
# that marks a prompt's run as fully finished (after retries and compaction).
PI_APPROVE_MIN_VERSION = (0, 79, 0)
PI_AGENT_SETTLED_MIN_VERSION = (0, 80, 4)


def pi_version(
    executable: str,
    *,
    env: Mapping[str, str] | None = None,
    cwd: str | Path | None = None,
) -> tuple[int, int, int] | None:
    """Return the Pi CLI version as ``(major, minor, patch)``, or ``None``.

    Runs ``pi --version`` synchronously with a short timeout. Returns
    ``None`` on any failure (not installed, hung, unexpected output) so
    callers treat an unknown version as "feature not supported" and avoid
    passing flags the installed Pi may not recognise.

    :param executable: Resolved path to the Pi CLI.
    :param env: Explicit subprocess environment; defaults to inheritance.
    :param cwd: Working directory for the version probe.
    :returns: Parsed version tuple, e.g. ``(0, 79, 10)``, or ``None``.
    """
    import re

    from omnigent.inner._proc import run_isolated

    try:
        # The parent owns scratch cleanup even if the sandbox launcher is killed.
        with TemporaryDirectory(prefix="omnigent-pi-probe-") as probe_tmpdir:
            probe_env = {**(os.environ if env is None else env), "TMPDIR": probe_tmpdir}
            result = run_isolated(
                [executable, "--version"],
                capture_output=True,
                text=True,
                timeout=5.0,
                env=probe_env,
                cwd=cwd,
            )
    except Exception:  # noqa: BLE001
        return None
    # Older Pi (mariozechner package) prints the version to stderr via
    # console.error; newer Pi (earendil-works) prints to stdout via
    # console.log. Check both so the probe works across all versions.
    # Only accept version lines; launcher diagnostics can contain versioned paths.
    combined = result.stdout + "\n" + result.stderr
    match = re.search(
        r"^\s*(?:(?:pi|@[\w.-]+/pi-coding-agent)\s+(?:version\s+)?)?"
        r"v?(\d+)\.(\d+)\.(\d+)(?:[-+]\S+)?\s*$",
        combined,
        re.MULTILINE | re.IGNORECASE,
    )
    if match is None:
        return None
    return (int(match.group(1)), int(match.group(2)), int(match.group(3)))


def pi_supports_approve(executable: str) -> bool:
    """Return ``True`` when the Pi CLI at *executable* supports ``--approve``.

    ``--approve`` (``projectTrustOverride=true``) was added in
    ``@earendil-works/pi-coding-agent@0.79.0``. Passing it to an older
    version produces an "Unknown option" error and Pi exits immediately.

    Fails open — returns ``False`` on any version-probe error so an older
    Pi keeps working without the flag.

    :param executable: Resolved path to the Pi CLI.
    :returns: ``True`` iff the installed Pi version is >= 0.79.0.
    """
    ver = pi_version(executable)
    if ver is None:
        return False
    return ver >= PI_APPROVE_MIN_VERSION


def build_pi_launch(
    pi_args: Sequence[str],
    *,
    env: Mapping[str, str] | None = None,
    which: Callable[[str], str | None] | None = None,
) -> NativePiLaunch:
    """Build the argv for a native Pi process."""
    executable = resolve_pi_executable(env=env, which=which)
    return NativePiLaunch(executable=executable, argv=[executable, *pi_args])


def run_pi_native(
    *,
    server: str | None,
    session_id: str | None,
    extra_args: tuple[str, ...] | None = None,
    pi_args: tuple[str, ...] | None = None,
    resume_picker: bool = False,
    auto_open_conversation: bool = False,
) -> None:
    """
    Launch Pi TUI in an Omnigent terminal.

    :param server: Resolved Omnigent server URL.
    :param session_id: Optional existing Omnigent conversation id.
    :param pi_args: Raw Pi CLI args to persist for the runner-owned TUI.
    :param resume_picker: ``True`` runs the Pi-native picker.
    :param auto_open_conversation: When ``True``, open the browser
        conversation URL after launch.
    :returns: None after the terminal attach session ends.
    """
    pi_args = _normalize_extra_args(
        extra_args=extra_args, legacy_args=pi_args, legacy_param="pi_args"
    )
    _preflight_local_tools()
    if server is None:
        raise click.ClickException(
            "Pi requires a resolved Omnigent server URL. The CLI should call "
            "_ensure_backend before run_pi_native."
        )
    with TemporaryDirectory(prefix="omnigent-pi-native-") as tmpdir:
        spec_path = _materialize_pi_agent_spec(Path(tmpdir))
        _run_with_remote_server(
            server.rstrip("/"),
            spec_path,
            session_id=session_id,
            resume_picker=resume_picker,
            pi_args=pi_args,
            auto_open_conversation=auto_open_conversation,
        )


def _materialize_pi_agent_spec(tmpdir: Path) -> Path:
    """
    Write the terminal-first agent spec used by ``omnigent pi``.

    :param tmpdir: Temporary directory for the generated YAML file.
    :returns: Path to the generated YAML spec.
    """
    yaml_path = tmpdir / "pi-native-ui.yaml"
    raw: _JsonObject = {
        "name": _AGENT_NAME,
        "prompt": (
            "Pi is running in the session terminal. Web UI messages are "
            "forwarded into that Pi process through the native extension bridge."
        ),
        "executor": {"harness": "pi-native"},
        "spawn": True,
        "os_env": {
            "type": "caller_process",
            "cwd": ".",
            "sandbox": {"type": "none"},
        },
        # Default shell terminal for the web-UI "+ New shell" affordance;
        # its command follows the user's ``$SHELL`` (zsh/fish/bash).
        "terminals": native_shell_terminal_spec(),
    }
    yaml_path.write_text(yaml.safe_dump(raw, sort_keys=False), encoding="utf-8")
    return yaml_path


def _run_with_remote_server(
    base_url: str,
    spec_path: Path,
    *,
    session_id: str | None,
    resume_picker: bool,
    pi_args: tuple[str, ...],
    auto_open_conversation: bool = False,
    identity: NativeHarnessIdentity = PI_IDENTITY,
) -> None:
    """
    Launch a native pi-protocol harness on an Omnigent server via a
    daemon-spawned runner.

    :param base_url: Omnigent server base URL.
    :param spec_path: Generated wrapper agent spec.
    :param session_id: Optional existing Omnigent session id.
    :param resume_picker: When ``True``, run the harness resume picker.
    :param pi_args: Raw CLI args.
    :param auto_open_conversation: Whether to open the web conversation URL.
    :param identity: The harness identity seams (default pi).
    """
    from omnigent.chat import _bundle_agent, _remote_headers
    from omnigent.cli import _ensure_host_daemon
    from omnigent.host.identity import load_or_create_host_identity

    headers = _remote_headers(server_url=base_url, host_id=None)
    try:
        resolved_session_id = _resolve_session_id_for_resume(
            base_url=base_url,
            headers=headers,
            session_id=session_id,
            resume_picker=resume_picker,
            identity=identity,
        )
        if resolved_session_id is None and resume_picker and session_id is None:
            return

        async def _drive() -> None:
            with runner_startup_progress(
                initial_message=f"Preparing {identity.display_name}..."
            ) as progress:
                _update_startup_progress(progress, "Connecting to local daemon...")
                _ensure_host_daemon(base_url)
                host_id = load_or_create_host_identity().host_id
                bundle = None if resolved_session_id is not None else _bundle_agent(spec_path)
                prepared = await _prepare_pi_terminal_via_daemon(
                    base_url=base_url,
                    headers=headers,
                    session_id=resolved_session_id,
                    session_bundle=bundle,
                    pi_args=pi_args,
                    host_id=host_id,
                    workspace=str(Path.cwd().resolve()),
                    startup_progress=progress,
                    identity=identity,
                )
            click.echo(f"Web UI: {conversation_url(base_url, prepared.session_id)}", err=True)
            open_conversation_link_if_enabled(
                base_url=base_url,
                conversation_id=prepared.session_id,
                enabled=auto_open_conversation,
                warn=lambda message: click.echo(message, err=True),
            )
            await _attach_terminal_resource(prepared)
            if resolved_session_id is None:
                echo_native_resume_hint(
                    native_command=identity.terminal_name,
                    session_id=prepared.session_id,
                    server=base_url,
                )

        asyncio.run(_drive())
    except httpx.ConnectError as exc:
        raise click.ClickException(
            f"Could not reach the omnigent server at {base_url}. "
            "Confirm the server is running and reachable from here "
            f"(e.g. `curl {base_url}/health`), and that --server is correct."
        ) from exc


async def _prepare_pi_terminal_via_daemon(
    *,
    base_url: str,
    headers: dict[str, str],
    session_id: str | None,
    session_bundle: bytes | None,
    pi_args: tuple[str, ...],
    host_id: str,
    workspace: str,
    startup_progress: RunnerStartupProgress | None = None,
    identity: NativeHarnessIdentity = PI_IDENTITY,
) -> PreparedPiTerminal:
    """
    Create or resume a native pi-protocol session through a daemon runner.

    :param base_url: Omnigent server base URL.
    :param headers: HTTP auth headers for Omnigent requests.
    :param session_id: Existing session id to resume, or ``None``.
    :param session_bundle: Gzipped wrapper bundle for fresh sessions.
    :param pi_args: User pass-through CLI args.
    :param host_id: Local host daemon id.
    :param workspace: Absolute workspace path for the runner cwd.
    :param startup_progress: Optional user-visible progress renderer.
    :param identity: The harness identity seams (default pi).
    :returns: Prepared terminal details for attaching.
    """
    display = identity.display_name
    persist_args = list(pi_args)
    timeout = httpx.Timeout(30.0, read=120.0)
    async with open_daemon_client(base_url, headers, host_id, timeout=timeout) as client:
        reattached = session_id is not None
        fresh_session = session_id is None
        if session_id is None:
            if session_bundle is None:
                raise click.ClickException(
                    f"Creating a {display} session requires a session bundle."
                )
            _update_startup_progress(startup_progress, f"Creating {display} session...")
            session_id, _ = await asyncio.gather(
                _create_pi_session(
                    client,
                    session_bundle,
                    terminal_launch_args=persist_args or None,
                    identity=identity,
                ),
                wait_for_host_online(client, host_id, timeout_s=_DAEMON_HOST_ONLINE_TIMEOUT_S),
            )
        else:
            _update_startup_progress(startup_progress, f"Loading {display} session...")
            payload = await _fetch_pi_session(client, session_id)
            labels = payload.get("labels") if isinstance(payload, dict) else None
            if (
                not isinstance(labels, dict)
                or labels.get(_WRAPPER_LABEL_KEY) != identity.wrapper_label
            ):
                raise click.ClickException(
                    f"Conversation {session_id!r} is not a {identity.wrapper_label} session."
                )
            existing_terminal = await _find_running_pi_terminal(
                client, session_id, identity=identity
            )
            if existing_terminal is not None:
                if persist_args:
                    click.echo(
                        f"Ignoring {display} launch args for an already-running terminal; "
                        "restart the session terminal to apply them.",
                        err=True,
                    )
                _update_startup_progress(startup_progress, f"{display} terminal ready.")
                return PreparedPiTerminal(
                    session_id=session_id,
                    terminal_id=existing_terminal.terminal_id,
                    tmux_socket=existing_terminal.tmux_socket,
                    tmux_target=existing_terminal.tmux_target,
                    reattached=True,
                )
            if persist_args:
                _update_startup_progress(startup_progress, f"Updating {display} session...")
                resp = await client.patch(
                    f"/v1/sessions/{url_component(session_id)}",
                    json={"terminal_launch_args": persist_args},
                )
                if resp.status_code >= 400:
                    raise click.ClickException(
                        f"{display} session launch config update failed "
                        f"({resp.status_code}): {error_text(resp)}"
                    )

        if not fresh_session:
            await wait_for_host_online(client, host_id, timeout_s=_DAEMON_HOST_ONLINE_TIMEOUT_S)
        _update_startup_progress(startup_progress, "Starting runner...")
        runner_id = await launch_or_reuse_daemon_runner(
            client,
            host_id=host_id,
            session_id=session_id,
            workspace=workspace,
            fresh=fresh_session,
        )
        _update_startup_progress(startup_progress, "Waiting for runner...")
        await wait_for_runner_online(client, runner_id, timeout_s=_DAEMON_RUNNER_ONLINE_TIMEOUT_S)
        await _bind_session_runner(client, session_id, runner_id)
        _update_startup_progress(startup_progress, f"Starting {display} terminal...")
        await _ensure_pi_terminal_on_runner(client, session_id, identity=identity)
        terminal = await _wait_for_pi_terminal_ready(
            client,
            session_id,
            timeout_s=_DAEMON_TERMINAL_READY_TIMEOUT_S,
            identity=identity,
        )
        _update_startup_progress(startup_progress, f"{display} terminal ready.")
    return PreparedPiTerminal(
        session_id=session_id,
        terminal_id=terminal.terminal_id,
        tmux_socket=terminal.tmux_socket,
        tmux_target=terminal.tmux_target,
        reattached=reattached,
    )


async def _create_pi_session(
    client: httpx.AsyncClient,
    bundle: bytes,
    *,
    terminal_launch_args: list[str] | None = None,
    identity: NativeHarnessIdentity = PI_IDENTITY,
) -> str:
    """
    Create a bundled terminal-first native session.

    :param client: HTTP client pointed at Omnigent.
    :param bundle: Gzipped agent bundle.
    :param terminal_launch_args: Pass-through CLI args to persist.
    :param identity: The harness identity seams (default pi).
    :returns: New Omnigent session id.
    """
    metadata: _JsonObject = {"labels": dict(identity.session_labels)}
    if terminal_launch_args:
        metadata["terminal_launch_args"] = terminal_launch_args
    resp = await client.post(
        "/v1/sessions",
        data={"metadata": json.dumps(metadata)},
        files={"bundle": (identity.bundle_filename, bundle, "application/gzip")},
        timeout=120.0,
    )
    if resp.status_code >= 400:
        raise click.ClickException(
            f"{identity.display_name} session creation failed "
            f"({resp.status_code}): {error_text(resp)}"
        )
    body = resp.json()
    new_session_id = body.get("session_id")
    if not isinstance(new_session_id, str) or not new_session_id:
        raise click.ClickException(
            f"{identity.display_name} session creation response did not include session_id."
        )
    return new_session_id


async def _fetch_pi_session(client: httpx.AsyncClient, session_id: str) -> _JsonObject:
    """Fetch an existing Omnigent session."""
    resp = await client.get(f"/v1/sessions/{url_component(session_id)}")
    if resp.status_code == 404:
        raise click.ClickException(f"Conversation {session_id!r} not found on the server.")
    if resp.status_code >= 400:
        raise click.ClickException(
            f"Failed to fetch conversation {session_id!r} ({resp.status_code}): {error_text(resp)}"
        )
    payload = resp.json()
    if not isinstance(payload, dict):
        raise click.ClickException("Conversation fetch returned non-object JSON.")
    return payload


async def _ensure_pi_terminal_on_runner(
    client: httpx.AsyncClient,
    session_id: str,
    *,
    identity: NativeHarnessIdentity = PI_IDENTITY,
) -> None:
    """Ask the bound runner to ensure the native terminal exists."""
    resp = await client.post(
        f"/v1/sessions/{url_component(session_id)}/resources/terminals",
        json={
            "terminal": identity.terminal_name,
            "session_key": identity.terminal_session_key,
            "ensure_native_terminal": True,
        },
        timeout=60.0,
    )
    if resp.status_code >= 400:
        raise click.ClickException(
            f"{identity.display_name} terminal ensure failed "
            f"({resp.status_code}): {error_text(resp)}"
        )


async def _wait_for_pi_terminal_ready(
    client: httpx.AsyncClient,
    session_id: str,
    *,
    timeout_s: float,
    identity: NativeHarnessIdentity = PI_IDENTITY,
) -> LaunchedPiTerminal:
    """Wait until the runner exposes the native terminal resource."""
    loop = asyncio.get_running_loop()
    deadline = loop.time() + timeout_s
    while loop.time() < deadline:
        terminal = await _find_running_pi_terminal(client, session_id, identity=identity)
        if terminal is not None:
            return terminal
        await asyncio.sleep(0.2)
    raise click.ClickException(
        f"The runner did not create the {identity.display_name} terminal for "
        f"{session_id!r} within {timeout_s:.0f}s."
    )


async def _find_running_pi_terminal(
    client: httpx.AsyncClient,
    session_id: str,
    *,
    identity: NativeHarnessIdentity = PI_IDENTITY,
) -> LaunchedPiTerminal | None:
    """Return the existing running native terminal id if present."""
    terminal_id = identity.terminal_resource_id()
    resp = await client.get(
        f"/v1/sessions/{url_component(session_id)}"
        f"/resources/terminals/{url_component(terminal_id)}"
    )
    if resp.status_code == 404:
        return None
    if resp.status_code >= 400:
        text = error_text(resp)
        if resp.status_code in {409, 503} and (
            "not bound to a runner" in text or "offline" in text
        ):
            return None
        raise click.ClickException(
            f"Failed to fetch {identity.display_name} terminal ({resp.status_code}): {text}"
        )
    payload = resp.json()
    metadata = payload.get("metadata") if isinstance(payload, dict) else None
    if isinstance(metadata, dict) and metadata.get("running") is False:
        return None
    return _launched_pi_terminal_from_payload(payload)


def _launched_pi_terminal_from_payload(payload: object) -> LaunchedPiTerminal:
    """Decode terminal launch metadata returned by the runner."""
    if not isinstance(payload, dict):
        raise click.ClickException("Pi terminal launch returned non-object JSON.")
    terminal_id = payload.get("id")
    if not isinstance(terminal_id, str) or not terminal_id:
        raise click.ClickException("Pi terminal launch response did not include terminal id.")
    metadata = payload.get("metadata")
    tmux_socket: Path | None = None
    tmux_target: str | None = None
    if isinstance(metadata, dict):
        raw_socket = metadata.get("tmux_socket")
        raw_target = metadata.get("tmux_target")
        if isinstance(raw_socket, str) and raw_socket:
            tmux_socket = Path(raw_socket)
        if isinstance(raw_target, str) and raw_target:
            tmux_target = raw_target
    return LaunchedPiTerminal(
        terminal_id=terminal_id,
        tmux_socket=tmux_socket,
        tmux_target=tmux_target,
    )


async def _attach_terminal_resource(prepared: PreparedPiTerminal) -> None:
    """Attach the current terminal to the prepared Pi terminal resource."""
    direct_tmux_error = _direct_tmux_unavailable_reason(prepared)
    if direct_tmux_error is not None:
        raise click.ClickException(
            f"Runner-owned Pi terminal requires direct tmux attach, but {direct_tmux_error}"
        )
    if prepared.tmux_socket is None or prepared.tmux_target is None:
        raise click.ClickException("Pi tmux attach metadata was incomplete.")
    await _attach_direct_tmux(prepared.tmux_socket, prepared.tmux_target)


async def _attach_direct_tmux(socket_path: Path, tmux_target: str) -> None:
    """Attach the current terminal directly to the runner-owned tmux pane."""
    env = dict(os.environ)
    env.pop("TMUX", None)
    process = await asyncio.create_subprocess_exec(
        "tmux",
        "-S",
        str(socket_path),
        "-f",
        os.devnull,
        "attach",
        "-t",
        tmux_target,
        env=env,
    )
    await process.wait()


def _direct_tmux_unavailable_reason(prepared: PreparedPiTerminal) -> str | None:
    """Explain why direct tmux attach is unavailable."""
    if prepared.tmux_socket is None:
        return "the terminal resource did not include a tmux socket path."
    if prepared.tmux_target is None:
        return "the terminal resource did not include a tmux target."
    if not prepared.tmux_socket.exists():
        return f"tmux socket {prepared.tmux_socket} is not reachable from this CLI process."
    if shutil.which("tmux") is None:
        return "tmux is not available on PATH."
    return None


def _resolve_session_id_for_resume(
    *,
    base_url: str,
    headers: dict[str, str],
    session_id: str | None,
    resume_picker: bool,
    identity: NativeHarnessIdentity = PI_IDENTITY,
) -> str | None:
    """Translate resume inputs into a concrete native-harness session id."""
    if session_id is not None:
        return session_id
    if not resume_picker:
        return None
    from omnigent.cli_auth import open_sdk_client
    from omnigent.host.identity import load_host_identity_if_present
    from omnigent.repl._resume_picker import pick_conversation_by_wrapper_label_from_sdk

    # Native harness state is host-local, so scope the picker to this machine's
    # host id. A machine that never registered as a host lists top-level rows
    # unfiltered.
    try:
        host_identity = load_host_identity_if_present()
    except ValueError as exc:
        raise click.ClickException(
            f"Could not resolve this machine's host identity: {exc}"
        ) from exc
    invoking_host_id = host_identity.host_id if host_identity is not None else None

    async def _drive() -> str | None:
        async with open_sdk_client(base_url, headers=headers if headers else None) as client:
            return await pick_conversation_by_wrapper_label_from_sdk(
                client,
                wrapper_value=identity.wrapper_label,
                agent_name=identity.agent_name,
                host_id=invoking_host_id,
            )

    return asyncio.run(_drive())


def _update_startup_progress(
    startup_progress: RunnerStartupProgress | None,
    message: str,
) -> None:
    """Show one concise Pi startup milestone when a renderer is active."""
    if startup_progress is not None:
        startup_progress.update(message)


def _preflight_local_tools() -> None:
    """Verify local executables required by the native Pi wrapper."""
    if shutil.which("tmux") is None:
        raise click.ClickException(
            "tmux was not found on local PATH. The native Pi wrapper "
            "attaches to the runner-owned Pi tmux terminal."
        )


def pi_terminal_resource_id() -> str:
    """Return the deterministic terminal resource id for Pi."""
    return terminal_resource_id(_TERMINAL_NAME, _TERMINAL_SESSION_KEY)


def pi_bridge_dir_for_session(session_id: str) -> Path:
    """Return the Pi-native bridge dir for *session_id*."""
    return bridge_dir_for_session_id(session_id)
