#!/usr/bin/env python3
"""Run an Omnigent host and web UI from the latest main, and keep them current.

Each commit gets its own worktree and venv under ``$OMNIGENT_DOGFOOD_HOME/releases``.
``current`` and ``previous`` symlinks pick the running and the rollback release.
The host is the stock per-user service from ``omnigent host enable``; updates and
rollbacks run detached from the host so restarting it can't kill them.
See ``dev/dogfood/README.md``.
"""

from __future__ import annotations

import argparse
import contextlib
import datetime
import fcntl
import hashlib
import json
import os
import platform
import plistlib
import re
import secrets
import shlex
import shutil
import subprocess
import sys
import time
from collections.abc import Iterator, Mapping, Sequence
from dataclasses import dataclass
from pathlib import Path
from typing import TextIO

HOST_SYSTEMD_UNIT = "omnigent-host.service"
HOST_LAUNCHD_LABEL = "ai.omnigent.host"
UI_SYSTEMD_UNIT = "omnigent-dogfood-ui.service"
UI_LAUNCHD_LABEL = "ai.omnigent.dogfood-ui"
UPDATE_UNIT_PREFIX = "omnigent-dogfood-update"
READY_MARKER = ".dogfood-ready"
RECOVERY_SETTLE_S = 90
DEFAULT_REMOTE = "https://github.com/omnigent-ai/omnigent.git"
# Variables the calling agent session sets for itself; a host must not inherit them.
SESSION_ENV_PREFIXES = ("OMNIGENT_RUNNER_", "HARNESS_", "TMUX")
SESSION_ENV_NAMES = frozenset(
    {"OMNIGENT_PROCESS_LOG_FILE", "OMNIGENT_SESSION_ID", "TERM_SESSION_ID"}
)


# The only variables a detached update inherits: no tokens or other ambient secrets.
DETACH_ENV_NAMES = frozenset(
    {
        "PATH",
        "HOME",
        "USER",
        "LOGNAME",
        "SHELL",
        "LANG",
        "TZ",
        "OMNIGENT_REQUIRE_WRAPPER",
        "OMNIGENT_DATABRICKS_ORG_PIN",
        "OMNIGENT_CONFIG_HOME",
        "OMNIGENT_DATA_DIR",
        "DATABRICKS_CONFIG_PROFILE",
        "DATABRICKS_CONFIG_FILE",
        "DATABRICKS_HOST",
        "HTTP_PROXY",
        "HTTPS_PROXY",
        "NO_PROXY",
        "ALL_PROXY",
        "http_proxy",
        "https_proxy",
        "no_proxy",
        "all_proxy",
        "SSL_CERT_FILE",
        "SSL_CERT_DIR",
        "REQUESTS_CA_BUNDLE",
        "CURL_CA_BUNDLE",
        "NODE_EXTRA_CA_CERTS",
        "NODE_OPTIONS",
        "UV_INDEX_URL",
        "UV_DEFAULT_INDEX",
        "UV_EXTRA_INDEX_URL",
        "PIP_INDEX_URL",
        "NPM_CONFIG_REGISTRY",
        "npm_config_registry",
    }
)
DETACH_ENV_PREFIXES = ("XDG_", "LC_", "OMNIGENT_DOGFOOD_")
LAUNCHD_UNLOAD_TIMEOUT_S = 10.0
# The OMNIGENT_* names `omnigent host enable` keeps in a remote host's unit: the host's
# runner allowlist plus its identity variables. A test keeps this in step with the host.
HOST_KEPT_OMNIGENT_NAMES = frozenset(
    {
        "OMNIGENT_ACP_ENV_UNSET",
        "OMNIGENT_AUTH_ENABLED",
        "OMNIGENT_AUTH_PROVIDER",
        "OMNIGENT_BACKGROUND_TITLE_CLAUDE_MODEL",
        "OMNIGENT_CHROME_BROWSER_CDP_URL",
        "OMNIGENT_CHROME_BROWSER_PROFILE_SETUP",
        "OMNIGENT_CHROME_BROWSER_STATE_FILE",
        "OMNIGENT_CLAUDE_CODE_ENTRYPOINT",
        "OMNIGENT_CLAUDE_LAUNCHER",
        "OMNIGENT_CLAUDE_PATH",
        "OMNIGENT_CLAUDE_SDK_NO_SANDBOX",
        "OMNIGENT_CODEX_PATH",
        "OMNIGENT_CONFIG_HOME",
        "OMNIGENT_DATABRICKS_EXTRA_HEADERS",
        "OMNIGENT_DATABRICKS_ORG_PIN",
        "OMNIGENT_DATA_DIR",
        "OMNIGENT_DEBUG_LOG_CLIENT_ID",
        "OMNIGENT_DEBUG_LOG_CLIENT_SECRET",
        "OMNIGENT_DEBUG_LOG_CLIENT_SECRET_COMMAND",
        "OMNIGENT_DEBUG_LOG_ENDPOINT",
        "OMNIGENT_DEBUG_LOG_WORKSPACE_URL",
        "OMNIGENT_DISABLE_KEYRING",
        "OMNIGENT_FEATURES",
        "OMNIGENT_HARNESS_IDLE_TIMEOUT_S",
        "OMNIGENT_HARNESS_STDERR_ENABLED",
        "OMNIGENT_HOST_ID",
        "OMNIGENT_HOST_NAME",
        "OMNIGENT_HOST_SANDBOX_BACKEND",
        "OMNIGENT_HOST_SLICE_KEY_ENABLED",
        "OMNIGENT_HOST_TOKEN",
        "OMNIGENT_LOG_LEVEL",
        "OMNIGENT_LOG_TO_STDERR",
        "OMNIGENT_LOG_TTY_FD",
        "OMNIGENT_MCP_AUTH_STATUS_FILE",
        "OMNIGENT_NATIVE_PANE_IDLE_TIMEOUT_S",
        "OMNIGENT_PI_ENV_UNSET",
        "OMNIGENT_PI_PATH",
        "OMNIGENT_POLICY_UNAVAILABLE_ACTION",
        "OMNIGENT_PROXY_BEARER_FILE",
        "OMNIGENT_PROXY_BEARER_SERVER_URL",
        "OMNIGENT_RUNNER_ENV_PASSTHROUGH",
        "OMNIGENT_RUNNER_HUMAN_WAIT_HOLD_S",
        "OMNIGENT_TELEMETRY_ENABLED",
        "OMNIGENT_TERMINAL_IDLE_POLL_BACKOFF",
        "OMNIGENT_TUNNEL_AUTH_RETRY_BASE_S",
        "OMNIGENT_WRAPPER_COMMAND",
    }
)
HOST_KEPT_OMNIGENT_PREFIXES = ("OMNIGENT_OTEL_",)


class DogfoodError(RuntimeError):
    """A step failed; the message says what to do next."""


@dataclass(frozen=True)
class Config:
    """Resolved settings; every field comes from an ``OMNIGENT_DOGFOOD_*`` variable."""

    home: Path
    server: str
    remote: str
    ref: str
    keep: int
    ui: bool
    ui_host: str
    ui_port: int
    databricks_profile: str
    wrapper_command: str
    uv_sync_args: tuple[str, ...]
    drain_timeout: float
    health_timeout: float
    resume: bool
    allow_unwrapped: bool
    pass_env: tuple[str, ...]

    @property
    def repo(self) -> Path:
        return self.home / "repo"

    @property
    def releases(self) -> Path:
        return self.home / "releases"

    @property
    def current(self) -> Path:
        return self.home / "current"

    @property
    def previous(self) -> Path:
        return self.home / "previous"

    @property
    def state_path(self) -> Path:
        return self.home / "state.json"

    @property
    def logs(self) -> Path:
        return self.home / "logs"

    @property
    def ui_url(self) -> str:
        return f"http://{self.ui_host}:{self.ui_port}/"


# name -> (default, description); the README documents the same table.
SETTINGS: dict[str, tuple[str, str]] = {
    "OMNIGENT_DOGFOOD_SERVER": ("", "Omnigent server URL the host and UI use (required)."),
    "OMNIGENT_DOGFOOD_HOME": ("~/.omnigent/dogfood", "State root: clone, releases, logs."),
    "OMNIGENT_DOGFOOD_REMOTE": (DEFAULT_REMOTE, "Git remote to clone."),
    "OMNIGENT_DOGFOOD_REF": ("main", "Branch to track."),
    "OMNIGENT_DOGFOOD_KEEP": ("2", "Releases to keep on disk (at least 2)."),
    "OMNIGENT_DOGFOOD_UI": ("1", "Build and serve the web UI (1/0)."),
    "OMNIGENT_DOGFOOD_UI_HOST": ("127.0.0.1", "Address the UI listens on."),
    "OMNIGENT_DOGFOOD_UI_PORT": ("6790", "Port the UI listens on."),
    "OMNIGENT_DOGFOOD_DATABRICKS_PROFILE": ("", "Databricks CLI profile the UI proxy uses."),
    "OMNIGENT_DOGFOOD_WRAPPER_COMMAND": ("", "Wrapper that runs a given checkout's code."),
    "OMNIGENT_DOGFOOD_UV_SYNC_ARGS": ("--frozen --extra all", "Arguments for `uv sync`."),
    "OMNIGENT_DOGFOOD_DRAIN_TIMEOUT": ("900", "Seconds to wait for running turns."),
    "OMNIGENT_DOGFOOD_HEALTH_TIMEOUT": ("120", "Seconds for the new host to come online."),
    "OMNIGENT_DOGFOOD_RESUME": ("1", "Opt the host into interrupted-turn recovery (1/0)."),
    "OMNIGENT_DOGFOOD_PASS_ENV": (
        "",
        "Extra variable names (comma-separated) a detached update inherits.",
    ),
    "OMNIGENT_DOGFOOD_ALLOW_UNWRAPPED": (
        "0",
        "Run the host from source where OMNIGENT_REQUIRE_WRAPPER is set (1/0).",
    ),
}


def _truthy(value: str) -> bool:
    return value.strip().lower() in {"1", "true", "yes", "on"}


def default_home(environ: Mapping[str, str]) -> Path:
    raw = environ.get("OMNIGENT_DOGFOOD_HOME") or SETTINGS["OMNIGENT_DOGFOOD_HOME"][0]
    return Path(os.path.expanduser(raw))


def read_env_file(path: Path) -> dict[str, str]:
    """Read ``KEY=value`` lines written by :func:`write_env_file`."""
    if not path.exists():
        return {}
    values: dict[str, str] = {}
    for line in path.read_text().splitlines():
        if not line.strip() or line.lstrip().startswith("#") or "=" not in line:
            continue
        key, _, raw = line.partition("=")
        parts = shlex.split(raw)
        values[key.strip()] = parts[0] if parts else ""
    return values


def write_env_file(path: Path, values: Mapping[str, str]) -> None:
    """Write a private ``KEY='value'`` file, one variable per line."""
    path.parent.mkdir(parents=True, exist_ok=True)
    text = "".join(f"{key}={shlex.quote(value)}\n" for key, value in sorted(values.items()))
    temp = path.with_name(f".{path.name}.tmp")
    temp.write_text(text)
    temp.chmod(0o600)
    os.replace(temp, path)


def resolved_settings(environ: Mapping[str, str]) -> dict[str, str]:
    """Each setting's value: the environment wins over the saved ``config.env``."""
    saved = read_env_file(default_home(environ) / "config.env")
    return {
        name: environ[name] if name in environ else saved.get(name, default)
        for name, (default, _) in SETTINGS.items()
    }


def load_config(environ: Mapping[str, str]) -> Config:
    """Resolve settings: the environment wins over the saved ``config.env``."""
    home = default_home(environ)
    values = resolved_settings(environ)

    def get(name: str) -> str:
        return values[name]

    try:
        keep = int(get("OMNIGENT_DOGFOOD_KEEP"))
        ui_port = int(get("OMNIGENT_DOGFOOD_UI_PORT"))
        drain_timeout = float(get("OMNIGENT_DOGFOOD_DRAIN_TIMEOUT"))
        health_timeout = float(get("OMNIGENT_DOGFOOD_HEALTH_TIMEOUT"))
    except ValueError as exc:
        raise DogfoodError(f"Invalid numeric OMNIGENT_DOGFOOD_* setting: {exc}") from exc
    return Config(
        home=home,
        server=get("OMNIGENT_DOGFOOD_SERVER").strip(),
        remote=get("OMNIGENT_DOGFOOD_REMOTE"),
        ref=get("OMNIGENT_DOGFOOD_REF"),
        keep=max(2, keep),
        ui=_truthy(get("OMNIGENT_DOGFOOD_UI")),
        ui_host=get("OMNIGENT_DOGFOOD_UI_HOST"),
        ui_port=ui_port,
        databricks_profile=get("OMNIGENT_DOGFOOD_DATABRICKS_PROFILE"),
        wrapper_command=get("OMNIGENT_DOGFOOD_WRAPPER_COMMAND").strip(),
        uv_sync_args=tuple(shlex.split(get("OMNIGENT_DOGFOOD_UV_SYNC_ARGS"))),
        drain_timeout=drain_timeout,
        health_timeout=health_timeout,
        resume=_truthy(get("OMNIGENT_DOGFOOD_RESUME")),
        allow_unwrapped=_truthy(get("OMNIGENT_DOGFOOD_ALLOW_UNWRAPPED")),
        pass_env=tuple(
            name.strip() for name in get("OMNIGENT_DOGFOOD_PASS_ENV").split(",") if name.strip()
        ),
    )


def saved_settings(config: Config, environ: Mapping[str, str]) -> dict[str, str]:
    """Settings to persist so a detached update sees what setup saw."""
    previous = read_env_file(config.home / "config.env")
    values = {name: environ[name] for name in SETTINGS if name in environ}
    return {**previous, **values, "OMNIGENT_DOGFOOD_HOME": str(config.home)}


ENV_NAME = re.compile(r"[A-Za-z_][A-Za-z0-9_]*")
# The host's own setting naming extra variables to forward; not a session identity.
RUNNER_PASSTHROUGH_ENV = "OMNIGENT_RUNNER_ENV_PASSTHROUGH"


def caller_environment(environ: Mapping[str, str]) -> dict[str, str]:
    """The caller's environment minus the calling session's own identity."""
    return {
        key: value
        for key, value in environ.items()
        if ENV_NAME.fullmatch(key)
        and key not in SESSION_ENV_NAMES
        and (key == RUNNER_PASSTHROUGH_ENV or not key.startswith(SESSION_ENV_PREFIXES))
        and "\n" not in value
        and "\x00" not in value
    }


def host_enable_environment(config: Config, environ: Mapping[str, str]) -> dict[str, str]:
    """Environment for ``omnigent host enable``: no wrapper unless one is configured.

    A wrapper runs its own bundled omnigent, so leaving it set would make the
    service run that code instead of the release.
    """
    env = caller_environment(environ)
    env.pop("OMNIGENT_WRAPPER_COMMAND", None)
    env.pop("VIRTUAL_ENV", None)
    if config.wrapper_command:
        env["OMNIGENT_WRAPPER_COMMAND"] = config.wrapper_command
    if wrapper_required(environ) and config.allow_unwrapped:
        # Only these omnigent calls pass the guard; nothing is exported globally.
        env["OMNIGENT_WRAPPER_BYPASS"] = "1"
    return env


# --- existing host service ------------------------------------------------------------


@dataclass(frozen=True)
class ExistingHost:
    """What the current per-user host service runs."""

    path: Path
    command: tuple[str, ...]
    ours: bool
    wrapper: tuple[str, ...]


def host_service_path(environ: Mapping[str, str], system: str) -> Path:
    if system == "Darwin":
        return Path.home() / "Library" / "LaunchAgents" / f"{HOST_LAUNCHD_LABEL}.plist"
    config_home = Path(environ.get("XDG_CONFIG_HOME") or Path.home() / ".config")
    return config_home / "systemd" / "user" / HOST_SYSTEMD_UNIT


def service_command(content: bytes, system: str) -> tuple[str, ...]:
    """Return the argv a host unit or plist runs."""
    if system == "Darwin":
        payload = plistlib.loads(content)
        return tuple(str(part) for part in payload.get("ProgramArguments", []))
    for line in content.decode(errors="replace").splitlines():
        if line.startswith("ExecStart="):
            return tuple(shlex.split(line.removeprefix("ExecStart=")))
    return ()


def classify_host_service(
    path: Path, content: bytes, home: Path, system: str, recorded: object = None
) -> ExistingHost:
    """Tell a dogfood host from a user's own one, and name its wrapper if it has one.

    :param recorded: ``state.json``'s ``host_unit`` record of the unit dogfood last wrote.
    """
    command = service_command(content, system)
    executable = command[0] if command else ""
    ours = executable.startswith(str(home) + os.sep) or (
        isinstance(recorded, dict)
        and recorded.get("path") == str(path)
        and recorded.get("sha256") == hashlib.sha256(content).hexdigest()
    )
    wrapper: tuple[str, ...] = ()
    if "host-service-entry" in command:
        wrapper = command[: command.index("host-service-entry")]
    return ExistingHost(path=path, command=command, ours=ours, wrapper=wrapper)


def existing_host(config: Config, environ: Mapping[str, str]) -> ExistingHost | None:
    path = host_service_path(environ, platform.system())
    if not path.exists():
        return None
    return classify_host_service(
        path,
        path.read_bytes(),
        config.home,
        platform.system(),
        read_state(config).get("host_unit"),
    )


def record_host_unit(config: Config, environ: Mapping[str, str]) -> None:
    """Remember the unit `host enable` just wrote, so later runs know it is ours."""
    path = host_service_path(environ, platform.system())
    if path.exists():
        digest = hashlib.sha256(path.read_bytes()).hexdigest()
        write_state(config, host_unit={"path": str(path), "sha256": digest})


def describe_wrapper_drop(host: ExistingHost) -> str:
    """Explain to the user what replacing a wrapper-run host gives up."""
    wrapper = shlex.join(host.wrapper)
    return (
        f"Your host service ({host.path}) runs through the wrapper `{wrapper}`.\n"
        "The dogfood host runs the release's own omnigent without that wrapper, so it drops\n"
        "whatever the wrapper does before it starts omnigent (for example its own omnigent\n"
        "build, its server default, sign-in and harness tool setup). Set\n"
        "OMNIGENT_DOGFOOD_WRAPPER_COMMAND only if the wrapper can run a given checkout's code."
    )


# --- releases and symlinks ------------------------------------------------------------


def release_dir(config: Config, sha: str) -> Path:
    return config.releases / sha[:12]


def resolve_link(link: Path) -> Path | None:
    return link.resolve() if link.is_symlink() else None


def replace_symlink(link: Path, target: Path) -> None:
    """Point *link* at *target* atomically."""
    temp = link.with_name(f".{link.name}.tmp")
    with contextlib.suppress(FileNotFoundError):
        temp.unlink()
    temp.symlink_to(target)
    os.replace(temp, link)


def releases_to_prune(
    releases: Sequence[Path], keep: int, protected: Sequence[Path | None]
) -> list[Path]:
    """Return the oldest releases beyond *keep*; never a protected one."""
    keep_set = {path.resolve() for path in protected if path is not None}
    newest_first = sorted(releases, key=lambda path: path.stat().st_mtime, reverse=True)
    kept = len(keep_set)
    pruned: list[Path] = []
    for path in newest_first:
        if path.resolve() in keep_set:
            continue
        if kept < keep:
            kept += 1
            continue
        pruned.append(path)
    return pruned


# --- process helpers ------------------------------------------------------------------


CREDENTIAL_IN_URL = re.compile(r"(://)[^/@\s]+@")


def redact(text: str) -> str:
    """Hide ``user:password@`` in URLs, e.g. a package index passed as an argument."""
    return CREDENTIAL_IN_URL.sub(r"\1***@", text)


def open_private(path: Path) -> TextIO:
    """Open a log for appending, readable only by the user."""
    path.parent.mkdir(parents=True, exist_ok=True)
    return os.fdopen(os.open(path, os.O_WRONLY | os.O_CREAT | os.O_APPEND, 0o600), "a")


class Runner:
    """Run commands, echoing them and their output to a log."""

    def __init__(self, log: TextIO) -> None:
        self.log = log

    def say(self, message: str) -> None:
        stamp = datetime.datetime.now(datetime.UTC).strftime("%H:%M:%S")
        self.log.write(f"[{stamp}] {redact(message)}\n")
        self.log.flush()

    def run(
        self,
        args: Sequence[str | os.PathLike[str]],
        *,
        cwd: Path | None = None,
        env: Mapping[str, str] | None = None,
        check: bool = True,
        capture: bool = False,
    ) -> subprocess.CompletedProcess[str]:
        argv = [str(arg) for arg in args]
        self.say("$ " + shlex.join(argv))
        result = subprocess.run(
            argv,
            cwd=cwd,
            env=dict(env) if env is not None else None,
            text=True,
            stdin=subprocess.DEVNULL,
            stdout=subprocess.PIPE if capture else self.log,
            stderr=subprocess.PIPE if capture else subprocess.STDOUT,
            check=False,
        )
        if capture and result.stderr:
            self.log.write(result.stderr)
        if check and result.returncode != 0:
            raise DogfoodError(f"`{redact(shlex.join(argv))}` exited with {result.returncode}")
        return result


@contextlib.contextmanager
def update_lock(config: Config) -> Iterator[None]:
    """Allow one update, rollback or setup at a time."""
    config.home.mkdir(parents=True, exist_ok=True)
    with (config.home / "update.lock").open("w") as handle:
        try:
            fcntl.flock(handle, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except BlockingIOError as exc:
            raise DogfoodError("Another dogfood update or rollback is running.") from exc
        yield


def read_state(config: Config) -> dict[str, object]:
    try:
        return json.loads(config.state_path.read_text())
    except (FileNotFoundError, json.JSONDecodeError):
        return {}


def write_state(config: Config, **changes: object) -> None:
    state = {**read_state(config), **changes}
    config.home.mkdir(parents=True, exist_ok=True)
    temp = config.state_path.with_name(".state.json.tmp")
    temp.write_text(json.dumps(state, indent=2, sort_keys=True) + "\n")
    os.replace(temp, config.state_path)


def now_iso() -> str:
    return datetime.datetime.now(datetime.UTC).isoformat(timespec="seconds")


# --- build ----------------------------------------------------------------------------


def fetch(config: Config, runner: Runner) -> str:
    """Clone or fetch the dedicated repo and return the tracked commit."""
    if not (config.repo / ".git").exists() and not (config.repo / "HEAD").exists():
        runner.run(
            ["git", "clone", "--filter=blob:none", "--no-checkout", config.remote, config.repo]
        )
    refspec = f"+refs/heads/{config.ref}:refs/remotes/origin/{config.ref}"
    runner.run(["git", "-C", config.repo, "fetch", "--prune", "origin", refspec])
    result = runner.run(
        ["git", "-C", config.repo, "rev-parse", f"refs/remotes/origin/{config.ref}^{{commit}}"],
        capture=True,
    )
    return result.stdout.strip()


def release_python(release: Path) -> Path:
    return release / ".venv" / "bin" / "python"


def build_environment(config: Config, environ: Mapping[str, str]) -> dict[str, str]:
    env = caller_environment(environ)
    for name in ("VIRTUAL_ENV", "UV_PROJECT_ENVIRONMENT", "OMNIGENT_WRAPPER_COMMAND"):
        env.pop(name, None)
    env["OMNIGENT_URL"] = config.server
    env.setdefault("NODE_OPTIONS", "--max-old-space-size=12000")
    return env


def remove_release(config: Config, release: Path, runner: Runner) -> None:
    runner.run(["git", "-C", config.repo, "worktree", "remove", "--force", release], check=False)
    shutil.rmtree(release, ignore_errors=True)
    runner.run(["git", "-C", config.repo, "worktree", "prune"], check=False)


def build_release(config: Config, sha: str, runner: Runner, environ: Mapping[str, str]) -> Path:
    """Create, install, build and smoke-test the release for *sha*."""
    release = release_dir(config, sha)
    if (release / READY_MARKER).exists():
        runner.say(f"release {sha[:12]} is already built")
        return release
    if release.exists():
        remove_release(config, release, runner)
    config.releases.mkdir(parents=True, exist_ok=True)
    env = build_environment(config, environ)
    try:
        runner.run(["git", "-C", config.repo, "worktree", "add", "--detach", release, sha])
        runner.run(["uv", "sync", *config.uv_sync_args], cwd=release, env=env)
        # A mirror index rewrites the registry URLs in uv.lock; keep the tree clean.
        runner.run(["git", "-C", release, "checkout", "--", "uv.lock"], check=False)
        python = release_python(release)
        runner.run(
            [python, "-P", "-c", "import omnigent.cli, omnigent.host.service_entry"], cwd=release
        )
        if config.ui:
            runner.run(
                ["pnpm", "install", "--frozen-lockfile", "--filter", "web"], cwd=release, env=env
            )
            runner.run(
                [
                    "pnpm",
                    "--dir",
                    "web",
                    "exec",
                    "vite",
                    "build",
                    "--outDir",
                    release / "web-dist",
                ],
                cwd=release,
                env=env,
            )
    except DogfoodError:
        remove_release(config, release, runner)
        raise
    (release / READY_MARKER).write_text(now_iso() + "\n")
    return release


# --- host -----------------------------------------------------------------------------


def omnigent_command(config: Config, *args: str, release: Path | None = None) -> list[str]:
    """Run omnigent from *release*, by default through the stable ``current`` path."""
    python = release_python(release or config.current)
    return [str(python), "-P", "-m", "omnigent", *args]


def host_status(
    config: Config, runner: Runner, environ: Mapping[str, str], release: Path | None = None
) -> list[dict[str, object]]:
    """Return ``host status`` daemons serving this server's workspace, or ``[]``.

    Scoped with ``--server`` so another workspace's healthy host can't stand in for ours.
    """
    args = ("host", "status", "--json", "--sessions", "--server", config.server)
    result = runner.run(
        omnigent_command(config, *args, release=release),
        env=host_enable_environment(config, environ),
        check=False,
        capture=True,
    )
    try:
        daemons = json.loads(result.stdout).get("daemons", [])
    except (json.JSONDecodeError, AttributeError):
        return []
    return [daemon for daemon in daemons if isinstance(daemon, dict)]


def running_session_ids(daemons: Sequence[Mapping[str, object]]) -> list[str]:
    ids: list[str] = []
    for daemon in daemons:
        sessions = daemon.get("sessions")
        for session in sessions if isinstance(sessions, list) else []:
            if isinstance(session, dict) and session.get("status") == "running":
                ids.append(str(session.get("id") or session.get("session_id")))
    return ids


def host_is_healthy(daemons: Sequence[Mapping[str, object]], old_pid: object) -> bool:
    """A new daemon process is online and the server sees the host online."""
    return any(
        daemon.get("process") == "online"
        and daemon.get("host_status") == "online"
        and daemon.get("pid") != old_pid
        for daemon in daemons
    )


def host_pid(daemons: Sequence[Mapping[str, object]]) -> object:
    for daemon in daemons:
        if daemon.get("process") == "online":
            return daemon.get("pid")
    return None


def drain(
    config: Config, runner: Runner, environ: Mapping[str, str], release: Path | None = None
) -> tuple[list[str], bool]:
    """Wait for running turns; return the ones running at the start and whether it timed out."""
    started = running_session_ids(host_status(config, runner, environ, release))
    deadline = time.monotonic() + config.drain_timeout
    running = started
    while running and time.monotonic() < deadline:
        runner.say(f"waiting for {len(running)} running session(s) to finish")
        time.sleep(10)
        running = running_session_ids(host_status(config, runner, environ, release))
    return started, bool(running)


# `omnigent config set` takes only top-level keys, so these use the CLI's config helpers.
READ_RESUME_CODE = (
    "import json; from omnigent.cli import _load_global_config; "
    "host = _load_global_config().get('host') or {}; "
    "print(json.dumps({'present': 'recover_interrupted_sessions' in host, "
    "'value': host.get('recover_interrupted_sessions')}))"
)
SET_RESUME_CODE = (
    "from omnigent.cli import _save_global_config; "
    "_save_global_config({'host': {'recover_interrupted_sessions': True}}, (), ('host',))"
)
RESTORE_RESUME_CODE = (
    "import json, sys; from omnigent.cli import _load_global_config, _save_global_config; "
    "prior = json.loads(sys.argv[1]); host = dict(_load_global_config().get('host') or {}); "
    "host.pop('recover_interrupted_sessions', None); "
    "host.update({'recover_interrupted_sessions': prior['value']} if prior['present'] else {}); "
    "_save_global_config({'host': host})"
)


def enable_resume(config: Config, runner: Runner, environ: Mapping[str, str]) -> None:
    """Set ``host.recover_interrupted_sessions: true``, remembering the value it replaces."""
    python = [str(release_python(config.current)), "-P", "-c"]
    env = host_enable_environment(config, environ)
    if "resume_prior" not in read_state(config):
        result = runner.run([*python, READ_RESUME_CODE], env=env, capture=True)
        write_state(config, resume_prior=json.loads(result.stdout))
    runner.run([*python, SET_RESUME_CODE], env=env)


def restore_resume(config: Config, runner: Runner, environ: Mapping[str, str]) -> None:
    """Put ``host.recover_interrupted_sessions`` back to what it was before setup."""
    prior = read_state(config).get("resume_prior")
    if prior is None or resolve_link(config.current) is None:
        return
    python = [str(release_python(config.current)), "-P", "-c"]
    restored = runner.run(
        [*python, RESTORE_RESUME_CODE, json.dumps(prior)],
        env=host_enable_environment(config, environ),
        check=False,
    )
    if restored.returncode != 0:
        raise DogfoodError(
            "Could not restore host.recover_interrupted_sessions in your omnigent config; "
            "its previous value stays recorded in state.json."
        )
    state = read_state(config)
    state.pop("resume_prior", None)
    config.state_path.write_text(json.dumps(state, indent=2, sort_keys=True) + "\n")


def enable_host(
    config: Config, runner: Runner, environ: Mapping[str, str], *, force: bool
) -> None:
    args = ["host", "enable", "--server", config.server]
    if force:
        args.append("--force")
    runner.run(omnigent_command(config, *args), env=host_enable_environment(config, environ))


def restart_host(runner: Runner) -> None:
    if platform.system() == "Darwin":
        runner.run(["launchctl", "kickstart", "-k", f"gui/{os.getuid()}/{HOST_LAUNCHD_LABEL}"])
    else:
        runner.run(["systemctl", "--user", "restart", HOST_SYSTEMD_UNIT])


def wait_for_health(
    config: Config, runner: Runner, environ: Mapping[str, str], old_pid: object
) -> bool:
    deadline = time.monotonic() + config.health_timeout
    while time.monotonic() < deadline:
        if host_is_healthy(host_status(config, runner, environ), old_pid):
            return True
        time.sleep(5)
    return False


# --- web UI service -------------------------------------------------------------------


def ui_command(config: Config) -> list[str]:
    vite = config.current / "web" / "node_modules" / ".bin" / "vite"
    return [
        str(vite),
        "preview",
        "--outDir",
        str(config.current / "web-dist"),
        "--host",
        config.ui_host,
        "--port",
        str(config.ui_port),
        "--strictPort",
    ]


def ui_environment(config: Config, environ: Mapping[str, str]) -> dict[str, str]:
    env = {"OMNIGENT_URL": config.server, "PATH": environ.get("PATH", "/usr/bin:/bin")}
    if "HOME" in environ:
        env["HOME"] = environ["HOME"]
    if config.databricks_profile:
        env["OMNIGENT_DATABRICKS_PROFILE"] = config.databricks_profile
    return env


def systemd_quote(value: str) -> str:
    escaped = value.replace("\\", "\\\\").replace('"', '\\"').replace("%", "%%")
    return f'"{escaped}"'


def ui_systemd_unit(config: Config, environ: Mapping[str, str]) -> str:
    env_lines = [
        f"Environment={systemd_quote(f'{key}={value}')}"
        for key, value in sorted(ui_environment(config, environ).items())
    ]
    command = ui_command(config)
    exec_start = " ".join(
        systemd_quote(part if index == 0 else part.replace("$", "$$"))
        for index, part in enumerate(command)
    )
    return "\n".join(
        [
            "[Unit]",
            "Description=Omnigent dogfood web UI",
            "",
            "[Service]",
            "Type=simple",
            # systemd takes this path verbatim: quotes would make it relative.
            f"WorkingDirectory={str(config.current / 'web').replace('%', '%%')}",
            *env_lines,
            f"ExecStart={exec_start}",
            "Restart=on-failure",
            "RestartSec=5s",
            "",
            "[Install]",
            "WantedBy=default.target",
            "",
        ]
    )


def ui_launchd_plist(config: Config, environ: Mapping[str, str]) -> bytes:
    payload = {
        "Label": UI_LAUNCHD_LABEL,
        "ProgramArguments": ui_command(config),
        "EnvironmentVariables": ui_environment(config, environ),
        "WorkingDirectory": str(config.current / "web"),
        "RunAtLoad": True,
        "KeepAlive": {"SuccessfulExit": False},
        "StandardOutPath": str(config.logs / "ui.log"),
        "StandardErrorPath": str(config.logs / "ui.log"),
    }
    return plistlib.dumps(payload, sort_keys=True)


def ui_service_path(environ: Mapping[str, str]) -> Path:
    if platform.system() == "Darwin":
        return Path.home() / "Library" / "LaunchAgents" / f"{UI_LAUNCHD_LABEL}.plist"
    config_home = Path(environ.get("XDG_CONFIG_HOME") or Path.home() / ".config")
    return config_home / "systemd" / "user" / UI_SYSTEMD_UNIT


def wait_launchd_unloaded(runner: Runner, target: str) -> None:
    """``launchctl bootout`` returns before the job is gone; wait for the unload."""
    deadline = time.monotonic() + LAUNCHD_UNLOAD_TIMEOUT_S
    while runner.run(["launchctl", "print", target], check=False, capture=True).returncode == 0:
        if time.monotonic() >= deadline:
            raise DogfoodError(f"launchd job {target} did not unload in time.")
        time.sleep(0.2)


def install_ui(config: Config, runner: Runner, environ: Mapping[str, str]) -> None:
    """Write the UI service and (re)start it on the current release."""
    path = ui_service_path(environ)
    path.parent.mkdir(parents=True, exist_ok=True)
    if platform.system() == "Darwin":
        config.logs.mkdir(parents=True, exist_ok=True)
        domain = f"gui/{os.getuid()}"
        runner.run(["launchctl", "bootout", f"{domain}/{UI_LAUNCHD_LABEL}"], check=False)
        wait_launchd_unloaded(runner, f"{domain}/{UI_LAUNCHD_LABEL}")
        path.write_bytes(ui_launchd_plist(config, environ))
        runner.run(["launchctl", "bootstrap", domain, path])
        return
    path.write_text(ui_systemd_unit(config, environ))
    runner.run(["systemctl", "--user", "daemon-reload"])
    runner.run(["systemctl", "--user", "enable", UI_SYSTEMD_UNIT])
    runner.run(["systemctl", "--user", "restart", UI_SYSTEMD_UNIT])


def remove_ui(runner: Runner, environ: Mapping[str, str]) -> None:
    path = ui_service_path(environ)
    if platform.system() == "Darwin":
        runner.run(["launchctl", "bootout", f"gui/{os.getuid()}/{UI_LAUNCHD_LABEL}"], check=False)
    else:
        runner.run(["systemctl", "--user", "disable", "--now", UI_SYSTEMD_UNIT], check=False)
    path.unlink(missing_ok=True)
    if platform.system() != "Darwin":
        runner.run(["systemctl", "--user", "daemon-reload"], check=False)
        # Vite exits non-zero on SIGTERM; don't leave a failed unit behind.
        runner.run(["systemctl", "--user", "reset-failed", UI_SYSTEMD_UNIT], check=False)


# --- flows ----------------------------------------------------------------------------


def switch_links(config: Config, current: Path, previous: Path | None) -> None:
    replace_symlink(config.current, current)
    if previous is None:
        config.previous.unlink(missing_ok=True)
    else:
        replace_symlink(config.previous, previous)


def restart_services(
    config: Config,
    runner: Runner,
    environ: Mapping[str, str],
    *,
    old_pid: object,
    regenerate: bool,
    force_host: bool = False,
) -> bool:
    """Restart the host and UI on ``current`` and report whether a new host came online.

    Only setup regenerates the host unit. Updates and rollbacks restart it as installed:
    its ExecStart goes through ``current``, and its environment is the one setup saw.
    """
    if config.resume:
        enable_resume(config, runner, environ)
    if regenerate:
        enable_host(config, runner, environ, force=force_host)
        record_host_unit(config, environ)
        # An unchanged unit isn't restarted by `host enable`; make sure the new code runs.
        if old_pid is not None and host_pid(host_status(config, runner, environ)) == old_pid:
            restart_host(runner)
    else:
        restart_host(runner)
    if config.ui:
        install_ui(config, runner, environ)
    healthy = wait_for_health(config, runner, environ, old_pid)
    runner.say("host is online" if healthy else "host did not come online in time")
    return healthy


# Expected failures while switching releases; any of these triggers a rollback.
SWITCH_ERRORS = (DogfoodError, OSError, subprocess.SubprocessError)


def try_switch(
    config: Config,
    runner: Runner,
    environ: Mapping[str, str],
    links: tuple[Path, Path | None],
    *,
    old_pid: object,
    regenerate: bool,
    force_host: bool,
) -> bool:
    """Point the links at *links* and restart; report failures instead of raising."""
    try:
        switch_links(config, *links)
        return restart_services(
            config,
            runner,
            environ,
            old_pid=old_pid,
            regenerate=regenerate,
            force_host=force_host,
        )
    except SWITCH_ERRORS as exc:
        runner.say(f"switching releases failed: {exc}")
        return False


def switch_to(
    config: Config,
    release: Path,
    runner: Runner,
    environ: Mapping[str, str],
    *,
    regenerate: bool = False,
    force_host: bool = False,
) -> tuple[bool, bool]:
    """Make *release* current; on any failure put both links back and restart the old one.

    :returns: ``(healthy, outcome)``, where *outcome* is ``None`` on success, else
        ``"failed"`` (nothing to go back to), ``"rolled back"`` or ``"rollback failed"``.
    """
    old_current = resolve_link(config.current)
    old_previous = resolve_link(config.previous)
    old_pid = host_pid(host_status(config, runner, environ)) if old_current else None
    release = release.resolve()
    new_previous = old_current if old_current not in (None, release) else old_previous
    options = {"regenerate": regenerate, "force_host": force_host}
    if try_switch(config, runner, environ, (release, new_previous), old_pid=old_pid, **options):
        return True, None
    if old_current is None or old_current == release:
        return False, "failed"
    runner.say(f"rolling back to {old_current.name}")
    failed_pid = host_pid(host_status(config, runner, environ))
    options["force_host"] = True
    back = (old_current, old_previous)
    if try_switch(config, runner, environ, back, old_pid=failed_pid, **options):
        return False, "rolled back"
    runner.say(f"rolling back to {old_current.name} failed too; the host may be down")
    return False, "rollback failed"


def session_summary(
    config: Config, runner: Runner, environ: Mapping[str, str], ids: Sequence[str]
) -> dict[str, object]:
    """Report where the sessions that were running before the restart ended up.

    Recovery re-dispatches interrupted turns about every 30 s, so wait a bounded
    while for them to leave the stale ``running`` state first.
    """
    deadline = time.monotonic() + (RECOVERY_SETTLE_S if ids else 0)
    while True:
        sessions: dict[str, object] = {}
        for daemon in host_status(config, runner, environ):
            for session in daemon.get("sessions") or []:
                if isinstance(session, dict):
                    session_id = str(session.get("id") or session.get("session_id"))
                    sessions[session_id] = session.get("status")
        after = {sid: sessions.get(sid) for sid in ids}
        if "running" not in after.values() or time.monotonic() >= deadline:
            return {"interrupted": list(ids), "status_after": after}
        time.sleep(10)


def do_update(config: Config, runner: Runner, environ: Mapping[str, str], *, force: bool) -> int:
    with update_lock(config):
        write_state(config, last_update={"started": now_iso(), "result": "running"})
        try:
            sha = fetch(config, runner)
            current = resolve_link(config.current)
            if not force and current is not None and current == release_dir(config, sha).resolve():
                runner.say(f"already on {sha[:12]}")
                write_state(
                    config, last_update={"finished": now_iso(), "result": "up to date", "sha": sha}
                )
                return 0
            host = existing_host(config, environ)
            if host is None or not host.ours:
                raise DogfoodError("The host service isn't the one setup installed; run setup.")
            release = build_release(config, sha, runner, environ)
            started, timed_out = drain(config, runner, environ)
            healthy, outcome = switch_to(config, release, runner, environ)
        except SWITCH_ERRORS as exc:
            runner.say(f"update failed: {exc}")
            write_state(config, last_update={"finished": now_iso(), "result": f"failed: {exc}"})
            return 1
        if outcome in ("rolled back", "rollback failed"):
            write_state(config, last_update={"finished": now_iso(), "result": outcome, "sha": sha})
            return 1
        prune(config, runner)
        write_state(
            config,
            current=sha,
            last_update={
                "finished": now_iso(),
                "result": "ok" if healthy else "unhealthy",
                "sha": sha,
                "drain_timed_out": timed_out,
                "sessions": session_summary(config, runner, environ, started),
            },
        )
        return 0 if healthy else 1


def do_rollback(config: Config, runner: Runner, environ: Mapping[str, str]) -> int:
    with update_lock(config):
        target = resolve_link(config.previous)
        if target is None or not target.exists():
            raise DogfoodError("There is no previous release to roll back to.")
        healthy, outcome = switch_to(config, target, runner, environ)
        current = resolve_link(config.current)
        write_state(
            config,
            current=current.name if current else None,
            last_rollback={
                "finished": now_iso(),
                "release": target.name,
                "healthy": healthy,
                "outcome": outcome or "ok",
            },
        )
        return 0 if healthy else 1


def prune(config: Config, runner: Runner) -> None:
    releases = (
        [path for path in config.releases.iterdir() if path.is_dir()]
        if config.releases.exists()
        else []
    )
    protected = [resolve_link(config.current), resolve_link(config.previous)]
    for path in releases_to_prune(releases, config.keep, protected):
        runner.say(f"pruning release {path.name}")
        remove_release(config, path, runner)


def lingering() -> bool:
    """Whether systemd keeps this user's services running without a login session."""
    if shutil.which("loginctl") is None:
        return True
    result = subprocess.run(
        ["loginctl", "show-user", str(os.getuid()), "--property=Linger"],
        capture_output=True,
        text=True,
        check=False,
    )
    return result.returncode != 0 or result.stdout.strip() == "Linger=yes"


def wrapper_required(environ: Mapping[str, str]) -> bool:
    return _truthy(environ.get("OMNIGENT_REQUIRE_WRAPPER", ""))


UNWRAPPED_EXPLANATION = (
    "OMNIGENT_REQUIRE_WRAPPER is set: whoever manages this machine runs omnigent through\n"
    "a CLI wrapper. A dogfood host runs from source without that wrapper, so it drops\n"
    "whatever the wrapper sets up before omnigent starts (for example its own omnigent\n"
    "build, its server default, sign-in and harness tool setup). To run it anyway, set\n"
    "OMNIGENT_DOGFOOD_ALLOW_UNWRAPPED=1. The script then passes OMNIGENT_WRAPPER_BYPASS=1\n"
    "to its own omnigent commands only."
)


def check_wrapper_policy(config: Config, environ: Mapping[str, str]) -> None:
    """Stop where an operator requires the wrapper, unless the user opted in."""
    if wrapper_required(environ) and not config.allow_unwrapped:
        raise DogfoodError(UNWRAPPED_EXPLANATION)


def check_tools(config: Config) -> list[str]:
    tools = ["git", "uv"] + (["pnpm", "node"] if config.ui else [])
    tools.append("launchctl" if platform.system() == "Darwin" else "systemctl")
    return [tool for tool in tools if shutil.which(tool) is None]


def setup_preflight(
    config: Config, environ: Mapping[str, str], *, replace_existing: bool
) -> ExistingHost | None:
    """Check everything setup needs before it changes anything; return a host to replace."""
    if not config.server:
        raise DogfoodError("Set OMNIGENT_DOGFOOD_SERVER to your Omnigent server URL.")
    if missing := check_tools(config):
        raise DogfoodError(f"Missing tools on PATH: {', '.join(missing)}")
    host = existing_host(config, environ)
    if host is None or host.ours:
        return None
    if not replace_existing:
        message = (
            f"A host service you set up yourself exists: {host.path}\n"
            f"  runs: {shlex.join(host.command)}\n"
        )
        if host.wrapper:
            message += describe_wrapper_drop(host) + "\n"
        raise DogfoodError(
            message + "Re-run with --replace-existing to back it up and replace it."
        )
    return host


def back_up(config: Config, host: ExistingHost, runner: Runner) -> None:
    """Keep the user's unit as the one to restore; archive an older, different backup."""
    backup = config.home / "backup" / host.path.name
    content = host.path.read_bytes()
    if backup.exists() and backup.read_bytes() == content:
        return
    backup.parent.mkdir(parents=True, exist_ok=True)
    if backup.exists():
        archived = backup.with_name(f"{backup.name}.replaced-{secrets.token_hex(4)}")
        os.replace(backup, archived)
        runner.say(f"archived the older backup as {archived}")
    shutil.copy2(host.path, backup)
    runner.say(f"backed up {host.path} to {backup}")


def do_setup(
    config: Config, runner: Runner, environ: Mapping[str, str], args: argparse.Namespace
) -> int:
    host = setup_preflight(config, environ, replace_existing=args.replace_existing)
    if platform.system() == "Linux" and not lingering():
        runner.say(
            "warning: user services stop when you log out. "
            "Keep them running with: loginctl enable-linger"
        )
    write_env_file(config.home / "config.env", saved_settings(config, environ))
    install_self(config)
    with update_lock(config):
        if host is not None:
            back_up(config, host, runner)
        sha = fetch(config, runner)
        release = build_release(config, sha, runner, environ)
        # A host already serving this workspace is replaced; let its running turns finish.
        _, timed_out = drain(config, runner, environ, release)
        healthy, _ = switch_to(
            config, release, runner, environ, regenerate=True, force_host=timed_out
        )
        current = resolve_link(config.current)
        write_state(
            config,
            current=current.name if current else None,
            setup={"finished": now_iso(), "healthy": healthy},
        )
    service = HOST_LAUNCHD_LABEL if platform.system() == "Darwin" else HOST_SYSTEMD_UNIT
    print(f"Host: {service} on {sha[:12]}")
    if config.ui:
        print(f"Web UI: {config.ui_url}")
    return 0 if healthy else 1


def install_self(config: Config) -> Path:
    """Copy this script out of any release, so pruning can't remove a running updater."""
    target = config.home / "bin" / "dogfood.py"
    target.parent.mkdir(parents=True, exist_ok=True)
    shutil.copy2(Path(__file__).resolve(), target)
    return target


def detach_environment(config: Config, environ: Mapping[str, str]) -> dict[str, str]:
    """The allowlisted variables a detached update inherits; never tokens."""
    names = DETACH_ENV_NAMES | set(config.pass_env)
    return {
        key: value
        for key, value in caller_environment(environ).items()
        if key in names or key.startswith(DETACH_ENV_PREFIXES)
    }


def setup_environment(config: Config, environ: Mapping[str, str]) -> dict[str, str]:
    """What a detached setup inherits: the allowlist plus names `host enable` can keep.

    That is ``DATABRICKS_*``, the listed ``OMNIGENT_*`` names, and the names in
    ``OMNIGENT_RUNNER_ENV_PASSTHROUGH``; anything else needs ``OMNIGENT_DOGFOOD_PASS_ENV``.
    """
    caller = caller_environment(environ)
    forwarded = {name.strip() for name in caller.get(RUNNER_PASSTHROUGH_ENV, "").split(",")}
    kept = {
        key: value
        for key, value in caller.items()
        if key.startswith(("DATABRICKS_", *HOST_KEPT_OMNIGENT_PREFIXES))
        or key in HOST_KEPT_OMNIGENT_NAMES
        or key in forwarded
    }
    return {**detach_environment(config, environ), **kept}


def detach_command(
    script: Path, unit: str, names: Sequence[str], args: Sequence[str]
) -> list[str]:
    """Build the transient unit that runs an update outside the host's cgroup.

    ``--setenv=NAME`` copies each value from systemd-run's own environment, so values
    never appear on a command line or in a file.
    """
    return [
        "systemd-run",
        "--user",
        f"--unit={unit}",
        "--collect",
        "--quiet",
        *(f"--setenv={name}" for name in sorted(names)),
        sys.executable,
        str(script),
        *args,
        "--foreground",
    ]


def detach(config: Config, environ: Mapping[str, str], args: Sequence[str]) -> int:
    """Start this command in the background, outside the host service.

    Setup also passes the variables `host enable` can keep in the unit; everything else
    gets only the allowlist. A purge deletes the home, so its log goes next to it.
    """
    script = install_self(config)
    stamp = datetime.datetime.now(datetime.UTC).strftime("%Y%m%dT%H%M%SZ")
    run_id = f"{stamp}-{secrets.token_hex(3)}"
    if "--purge" in args:
        log_path = config.home.parent / f"dogfood-{args[0]}-{run_id}.log"
    else:
        log_path = config.logs / f"{args[0]}-{run_id}.log"
    inherited = (
        setup_environment(config, environ)
        if args[0] == "setup"
        else detach_environment(config, environ)
    )
    env = {**inherited, "OMNIGENT_DOGFOOD_LOG": str(log_path)}
    if platform.system() == "Darwin" or shutil.which("systemd-run") is None:
        with open_private(log_path) as log:
            subprocess.Popen(
                [sys.executable, str(script), *args, "--foreground"],
                env=env,
                stdin=subprocess.DEVNULL,
                stdout=log,
                stderr=subprocess.STDOUT,
                start_new_session=True,
            )
        print(f"Started {args[0]} in the background. Log: {log_path}")
        return 0
    unit = f"{UPDATE_UNIT_PREFIX}-{run_id}"
    started = subprocess.run(
        detach_command(script, unit, list(env), args),
        env=env,
        capture_output=True,
        text=True,
        check=False,
    )
    if started.returncode != 0:
        raise DogfoodError(f"systemd-run could not start {unit}: {started.stderr.strip()}")
    print(f"Started {args[0]} as {unit}. Log: {log_path}")
    print(f"Follow it with: {Path(__file__).name} logs   (or journalctl --user -u {unit})")
    return 0


def do_status(config: Config, runner: Runner, args: argparse.Namespace) -> int:
    state = read_state(config)
    current = resolve_link(config.current)
    previous = resolve_link(config.previous)
    report: dict[str, object] = {
        "home": str(config.home),
        "server": config.server,
        "current": current.name if current else None,
        "previous": previous.name if previous else None,
        "ui_url": config.ui_url if config.ui else None,
        "state": state,
    }
    if args.fetch and current is not None:
        sha = fetch(config, runner)
        running = runner.run(["git", "-C", current, "rev-parse", "HEAD"], capture=True)
        behind = runner.run(
            ["git", "-C", config.repo, "rev-list", "--count", f"{running.stdout.strip()}..{sha}"],
            capture=True,
            check=False,
        )
        report["latest"] = sha[:12]
        report["commits_behind"] = (
            int(behind.stdout.strip() or 0) if behind.returncode == 0 else None
        )
    if platform.system() != "Darwin":
        for unit in (HOST_SYSTEMD_UNIT, UI_SYSTEMD_UNIT):
            active = subprocess.run(
                ["systemctl", "--user", "is-active", unit],
                capture_output=True,
                text=True,
                check=False,
            )
            report[unit] = active.stdout.strip()
    print(json.dumps(report, indent=2, sort_keys=True))
    return 0


def do_logs(config: Config, args: argparse.Namespace) -> int:
    logs = (
        sorted(config.logs.glob("*.log"), key=lambda path: path.stat().st_mtime)
        if config.logs.exists()
        else []
    )
    logs = [path for path in logs if path.name != "ui.log"]
    if not logs:
        print("No update logs yet.")
        return 0
    lines = logs[-1].read_text(errors="replace").splitlines()
    print(f"==> {logs[-1]}")
    print("\n".join(lines[-args.lines :]))
    return 0


def restore_backup(config: Config, runner: Runner, environ: Mapping[str, str]) -> None:
    """Put the user's own host unit back, then retire the backup so it isn't reused."""
    target = host_service_path(environ, platform.system())
    backup = config.home / "backup" / target.name
    if not backup.exists():
        return
    target.parent.mkdir(parents=True, exist_ok=True)
    shutil.copy2(backup, target)
    os.replace(backup, backup.with_name(f"{backup.name}.restored-{secrets.token_hex(4)}"))
    write_state(config, host_unit=None)
    runner.say(f"restored {target}")
    if platform.system() == "Darwin":
        runner.run(["launchctl", "bootstrap", f"gui/{os.getuid()}", target])
    else:
        runner.run(["systemctl", "--user", "daemon-reload"])
        runner.run(["systemctl", "--user", "enable", "--now", HOST_SYSTEMD_UNIT])


def do_uninstall(
    config: Config, runner: Runner, environ: Mapping[str, str], args: argparse.Namespace
) -> int:
    failures: list[str] = []
    with update_lock(config):
        steps = (
            ("restore the recovery setting", lambda: restore_resume(config, runner, environ)),
            ("disable the dogfood host", lambda: disable_host(config, runner, environ)),
            ("remove the web UI service", lambda: remove_ui(runner, environ)),
            ("restore your host service", lambda: restore_backup(config, runner, environ)),
        )
        for name, step in steps:
            try:
                step()
            except SWITCH_ERRORS as exc:
                runner.say(f"could not {name}: {exc}")
                failures.append(f"{name}: {exc}")
    if failures:
        raise DogfoodError("Uninstall left work undone:\n- " + "\n- ".join(failures))
    if args.purge:
        shutil.rmtree(config.home)
        print(f"Removed {config.home}")
    return 0


def disable_host(config: Config, runner: Runner, environ: Mapping[str, str]) -> None:
    if resolve_link(config.current) is not None:
        runner.run(
            omnigent_command(config, "host", "disable"),
            env=host_enable_environment(config, environ),
        )


def parser() -> argparse.ArgumentParser:
    root = argparse.ArgumentParser(prog="dogfood", description=__doc__.splitlines()[0])
    commands = root.add_subparsers(dest="command", required=True)
    setup = commands.add_parser("setup", help="Clone, build and start the host and UI.")
    setup.add_argument(
        "--replace-existing",
        action="store_true",
        help="Back up and replace your own host service.",
    )
    setup.add_argument("--foreground", action="store_true", help="Run here instead of detached.")
    for name, text in (
        ("update", "Move to the latest commit."),
        ("rollback", "Go back to the previous release."),
    ):
        command = commands.add_parser(name, help=text)
        command.add_argument(
            "--foreground", action="store_true", help="Run here instead of detached."
        )
        if name == "update":
            command.add_argument(
                "--force",
                action="store_true",
                help="Re-activate the latest release even if it is current.",
            )
    status = commands.add_parser("status", help="Show releases, services and the last update.")
    status.add_argument("--fetch", action="store_true", help="Fetch to count commits behind.")
    logs = commands.add_parser("logs", help="Show the latest update or rollback log.")
    logs.add_argument("-n", "--lines", type=int, default=60)
    commands.add_parser(
        "login", help="Sign the release's omnigent in to the server (interactive)."
    )
    commands.add_parser("settings", help="List the OMNIGENT_DOGFOOD_* settings.")
    uninstall = commands.add_parser(
        "uninstall", help="Remove the dogfood services and restore yours."
    )
    uninstall.add_argument("--purge", action="store_true", help="Also delete the state directory.")
    uninstall.add_argument(
        "--foreground", action="store_true", help="Run here instead of detached."
    )
    return root


def open_log(config: Config, command: str, environ: Mapping[str, str]) -> TextIO:
    if path := environ.get("OMNIGENT_DOGFOOD_LOG"):
        return open_private(Path(path))
    if command in {"setup", "update", "rollback", "uninstall"}:
        stamp = datetime.datetime.now(datetime.UTC).strftime("%Y%m%dT%H%M%SZ")
        return _Tee(open_private(config.logs / f"{command}-{stamp}.log"), sys.stderr)
    return sys.stderr


class _Tee:
    """Write to a log file and the terminal."""

    def __init__(self, *streams: TextIO) -> None:
        self.streams = streams

    def write(self, text: str) -> int:
        for stream in self.streams:
            stream.write(text)
        return len(text)

    def flush(self) -> None:
        for stream in self.streams:
            stream.flush()

    def fileno(self) -> int:
        return self.streams[0].fileno()


# They stop or replace the host, so they run outside it: an agent on that host survives.
DETACHED_COMMANDS = frozenset({"setup", "update", "rollback", "uninstall"})


def main(argv: Sequence[str] | None = None) -> int:
    args = parser().parse_args(argv)
    environ = dict(os.environ)
    try:
        config = load_config(environ)
        if args.command == "settings":
            for name, value in resolved_settings(environ).items():
                print(f"{name}={value!s:<28} {SETTINGS[name][1]}")
            return 0
        if args.command in {"setup", "update", "rollback", "login"}:
            check_wrapper_policy(config, environ)
        if args.command in DETACHED_COMMANDS and not args.foreground:
            if args.command == "setup":
                setup_preflight(config, environ, replace_existing=args.replace_existing)
                write_env_file(config.home / "config.env", saved_settings(config, environ))
            elif not config.server:
                raise DogfoodError("Run setup first (OMNIGENT_DOGFOOD_SERVER is not set).")
            flags = {
                "force": "--force",
                "replace_existing": "--replace-existing",
                "purge": "--purge",
            }
            passed = [flag for name, flag in flags.items() if getattr(args, name, False)]
            return detach(config, environ, [args.command, *passed])
        if args.command == "login":
            return subprocess.call(
                omnigent_command(config, "login", "--server", config.server),
                env=host_enable_environment(config, environ),
            )
        runner = Runner(open_log(config, args.command, environ))
        if args.command == "setup":
            return do_setup(config, runner, environ, args)
        if args.command == "update":
            return do_update(config, runner, environ, force=args.force)
        if args.command == "rollback":
            return do_rollback(config, runner, environ)
        if args.command == "status":
            return do_status(config, runner, args)
        if args.command == "logs":
            return do_logs(config, args)
        return do_uninstall(config, runner, environ, args)
    except DogfoodError as exc:
        print(f"dogfood: {redact(str(exc))}", file=sys.stderr)
        return 1


if __name__ == "__main__":
    raise SystemExit(main())
