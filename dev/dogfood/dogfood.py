#!/usr/bin/env python3
"""Run an Omnigent host from the latest main on Linux with systemd, and keep it current.

Each commit gets its own worktree and venv under ``$OMNIGENT_DOGFOOD_HOME/releases``.
``current`` and ``previous`` symlinks pick the running and the rollback release.
The host is the stock per-user service from ``omnigent host enable``; updates and
rollbacks run in a transient systemd unit so restarting the host can't kill them.
See ``dev/dogfood/README.md``.
"""

from __future__ import annotations

import argparse
import contextlib
import datetime
import fcntl
import hashlib
import json
import math
import os
import platform
import re
import secrets
import shlex
import shutil
import signal
import subprocess
import sys
import time
from collections.abc import Callable, Iterator, Mapping, Sequence
from dataclasses import dataclass
from pathlib import Path
from typing import TextIO

HOST_SYSTEMD_UNIT = "omnigent-host.service"
# Where the distro and the admin put units and drop-ins for every user's services.
SYSTEM_WIDE_USER_UNIT_DIRS = frozenset(
    {
        "/etc/systemd/user",
        "/run/systemd/user",
        "/usr/local/lib/systemd/user",
        "/usr/lib/systemd/user",
        "/lib/systemd/user",
    }
)
UPDATE_UNIT_PREFIX = "omnigent-dogfood-update"
READY_MARKER = ".dogfood-ready"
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
        "UV_INDEX_URL",
        "UV_DEFAULT_INDEX",
        "UV_EXTRA_INDEX_URL",
        "PIP_INDEX_URL",
    }
)
DETACH_ENV_PREFIXES = ("XDG_", "LC_", "OMNIGENT_DOGFOOD_")
# Bounds on each wait in a rollback, so the updater's TimeoutStopSec can cover them all:
# its probe of the failed host, the host's own stop (systemd's default 90 s) and its start.
ROLLBACK_PROBE_TIMEOUT_S = 15.0
HOST_STOP_TIMEOUT_S = 100.0
HOST_START_TIMEOUT_S = 30.0
# After a failed stop, the rollback asks systemd whether the host is gone.
MAIN_PID_TIMEOUT_S = 15.0
# Link renames, logging and the last health probe's overrun.
ROLLBACK_SLACK_S = 15


class DogfoodError(RuntimeError):
    """A step failed; the message says what to do next."""


class ProbeTimeout(DogfoodError):
    """A command ran past the deadline it was given and was killed."""


class StatusUnavailable(DogfoodError):
    """`host status` gave no usable answer: that says nothing about whether the host is idle."""


# The longest any one `host status` may take where no drain or health deadline applies.
STATUS_TIMEOUT_S = 60.0


@dataclass(frozen=True)
class Config:
    """Resolved settings; every field comes from an ``OMNIGENT_DOGFOOD_*`` variable."""

    home: Path
    server: str
    remote: str
    ref: str
    keep: int
    uv_sync_args: tuple[str, ...]
    drain_timeout: float
    health_timeout: float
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


# name -> default; the README's Settings table describes each one.
SETTINGS: dict[str, str] = {
    "OMNIGENT_DOGFOOD_SERVER": "",
    "OMNIGENT_DOGFOOD_HOME": "~/.omnigent/dogfood",
    "OMNIGENT_DOGFOOD_REMOTE": DEFAULT_REMOTE,
    "OMNIGENT_DOGFOOD_REF": "main",
    "OMNIGENT_DOGFOOD_KEEP": "2",
    "OMNIGENT_DOGFOOD_UV_SYNC_ARGS": "--frozen --extra all",
    "OMNIGENT_DOGFOOD_DRAIN_TIMEOUT": "900",
    "OMNIGENT_DOGFOOD_HEALTH_TIMEOUT": "120",
    "OMNIGENT_DOGFOOD_PASS_ENV": "",
    "OMNIGENT_DOGFOOD_ALLOW_UNWRAPPED": "0",
}


def _truthy(value: str) -> bool:
    return value.strip().lower() in {"1", "true", "yes", "on"}


def default_home(environ: Mapping[str, str]) -> Path:
    raw = environ.get("OMNIGENT_DOGFOOD_HOME") or SETTINGS["OMNIGENT_DOGFOOD_HOME"]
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


def write_private(path: Path, text: str | bytes) -> None:
    """Replace *path* atomically with a file only the user can read, from creation on."""
    path.parent.mkdir(parents=True, exist_ok=True)
    temp = path.with_name(f".{path.name}.tmp")
    temp.unlink(missing_ok=True)
    mode = "wb" if isinstance(text, bytes) else "w"
    with os.fdopen(os.open(temp, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600), mode) as handle:
        handle.write(text)
    os.replace(temp, path)


def write_env_file(path: Path, values: Mapping[str, str]) -> None:
    """Write a private ``KEY='value'`` file, one variable per line."""
    # Private, since a URL setting can carry a credential.
    write_private(
        path, "".join(f"{key}={shlex.quote(value)}\n" for key, value in sorted(values.items()))
    )


def resolved_settings(environ: Mapping[str, str]) -> dict[str, str]:
    """Each setting's value: the environment wins over the saved ``config.env``."""
    saved = read_env_file(default_home(environ) / "config.env")
    return {
        name: environ[name] if name in environ else saved.get(name, default)
        for name, default in SETTINGS.items()
    }


def load_config(environ: Mapping[str, str]) -> Config:
    """Resolve settings: the environment wins over the saved ``config.env``."""
    home = default_home(environ)
    values = resolved_settings(environ)

    def get(name: str) -> str:
        return values[name]

    try:
        keep = int(get("OMNIGENT_DOGFOOD_KEEP"))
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
        uv_sync_args=tuple(shlex.split(get("OMNIGENT_DOGFOOD_UV_SYNC_ARGS"))),
        drain_timeout=drain_timeout,
        health_timeout=health_timeout,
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


def python_override(name: str) -> bool:
    """``PYTHONPATH``, ``PYTHONHOME`` and the like would let another checkout stand in."""
    return name.startswith("PYTHON") and name != "PYTHON_KEYRING_BACKEND"


def caller_environment(environ: Mapping[str, str]) -> dict[str, str]:
    """The caller's environment minus the calling session's identity and Python overrides."""
    return {
        key: value
        for key, value in environ.items()
        if ENV_NAME.fullmatch(key)
        and key not in SESSION_ENV_NAMES
        and (key == RUNNER_PASSTHROUGH_ENV or not key.startswith(SESSION_ENV_PREFIXES))
        and not python_override(key)
    }


def host_enable_environment(config: Config, environ: Mapping[str, str]) -> dict[str, str]:
    """Environment for the release's own ``omnigent`` commands; never through a wrapper.

    A wrapper runs its own bundled omnigent, so leaving it set would make the
    service run that code instead of the release.
    """
    env = caller_environment(environ)
    env.pop("OMNIGENT_WRAPPER_COMMAND", None)
    env.pop("VIRTUAL_ENV", None)
    if wrapper_required(environ) and config.allow_unwrapped:
        # Only these omnigent calls pass the guard; nothing is exported globally.
        env["OMNIGENT_WRAPPER_BYPASS"] = "1"
    return env


def discovery(env: Mapping[str, str]) -> dict[str, str]:
    """The variables that say where `host status` and `host enable` find hosts."""
    return {name: env[name] for name in DISCOVERY_ENV_NAMES if name in env}


def status_environment(config: Config, environ: Mapping[str, str]) -> dict[str, str]:
    """Look for the installed host where it registered, not where this caller would."""
    env = host_enable_environment(config, environ)
    try:
        installed = unit_environment(host_service_path(environ).read_bytes())
    except OSError:
        return env  # no unit yet: the caller's context, which `host enable` will use
    for name in DISCOVERY_ENV_NAMES:
        if name in installed:
            env[name] = installed[name]
        else:
            env.pop(name, None)
    return env


# --- existing host service ------------------------------------------------------------


@dataclass(frozen=True)
class ExistingHost:
    """What the current per-user host service runs."""

    path: Path
    command: tuple[str, ...]
    ours: bool
    # Drop-ins systemd applies on top of the unit file; they can replace ExecStart.
    overrides: tuple[str, ...] = ()


def host_service_path(environ: Mapping[str, str]) -> Path:
    config_home = Path(environ.get("XDG_CONFIG_HOME") or Path.home() / ".config")
    return config_home / "systemd" / "user" / HOST_SYSTEMD_UNIT


# Where a host keeps its daemon registry and config; its unit records both.
DISCOVERY_ENV_NAMES = ("OMNIGENT_DATA_DIR", "OMNIGENT_CONFIG_HOME")
UNIT_ESCAPE = re.compile(r"\\(.)|%%")


def unit_environment(content: bytes) -> dict[str, str]:
    """The ``Environment=`` values a host unit sets, unquoted as `host enable` quoted them."""

    def unescape(match: re.Match[str]) -> str:
        escaped = match.group(1)
        if escaped is None:
            return "%"
        return "\n" if escaped == "n" else escaped

    values: dict[str, str] = {}
    for line in content.decode(errors="replace").splitlines():
        if line.startswith('Environment="') and line.endswith('"'):
            text = UNIT_ESCAPE.sub(unescape, line.removeprefix('Environment="')[:-1])
            name, sep, value = text.partition("=")
            if sep:
                values[name] = value
    return values


def service_command(content: bytes) -> tuple[str, ...]:
    """Return the argv a host unit runs."""
    for line in content.decode(errors="replace").splitlines():
        if line.startswith("ExecStart="):
            return tuple(shlex.split(line.removeprefix("ExecStart=")))
    return ()


def loaded_unit() -> dict[str, str]:
    """What systemd has loaded for the host unit: its file, drop-ins and reload state.

    An empty ``FragmentPath`` means no unit; a failed or incomplete answer raises, since
    it could hide a unit dogfood didn't write.
    """
    names = ("FragmentPath", "DropInPaths", "NeedDaemonReload")
    properties = [f"--property={name}" for name in names]
    result = subprocess.run(
        ["systemctl", "--user", "show", *properties, HOST_SYSTEMD_UNIT],
        capture_output=True,
        text=True,
        check=False,
    )
    pairs = (line.partition("=") for line in result.stdout.splitlines())
    loaded = {key: value.strip() for key, _, value in pairs}
    if result.returncode != 0 or not set(names) <= set(loaded):
        raise DogfoodError(
            f"systemd didn't say which {HOST_SYSTEMD_UNIT} it has loaded "
            f"(`systemctl --user show` exited {result.returncode}). "
            "Run this again once `systemctl --user status` works."
        )
    return loaded


def classify_host_service(
    path: Path, content: bytes, recorded: object, loaded: Mapping[str, str]
) -> ExistingHost:
    """Tell a dogfood host from a user's own one: only the exact unit setup wrote is dogfood's.

    The file must match what setup recorded, and systemd must run that file as is: no
    drop-in of its own or from the user's ``service.d/``, no other fragment, and nothing
    pending a daemon-reload.

    :param recorded: ``state.json``'s ``host_unit`` record of the unit dogfood last wrote.
    :param loaded: :func:`loaded_unit`'s properties for the host unit.
    """
    # Drop-ins for this unit (its own and its `omnigent-` prefix's) always count. Of the
    # `service.d/` ones that apply to every service, only the distro- and admin-wide ones
    # don't: any user-level directory (config, data or runtime) can override ExecStart.
    unit_dirs = {f"{HOST_SYSTEMD_UNIT}.d", "omnigent-.service.d"}

    def counts(drop_in: Path) -> bool:
        if drop_in.parent.name in unit_dirs:
            return True
        return str(drop_in.parent.parent) not in SYSTEM_WIDE_USER_UNIT_DIRS

    drop_ins = loaded.get("DropInPaths", "").split()
    overrides = tuple(drop_in for drop_in in drop_ins if counts(Path(drop_in)))
    fragment = loaded.get("FragmentPath", "")
    ours = (
        isinstance(recorded, dict)
        and recorded.get("path") == str(path)
        and recorded.get("sha256") == hashlib.sha256(content).hexdigest()
        and bool(fragment)
        and os.path.realpath(fragment) == os.path.realpath(path)
        and not overrides
        and loaded.get("NeedDaemonReload") != "yes"
    )
    command = service_command(content)
    return ExistingHost(path=path, command=command, ours=ours, overrides=overrides)


def existing_host(config: Config, environ: Mapping[str, str]) -> ExistingHost | None:
    path = host_service_path(environ)
    loaded = loaded_unit()
    if not path.exists():
        fragment = loaded.get("FragmentPath", "")
        if not fragment or os.path.realpath(fragment) == os.path.realpath(path):
            return None
        # systemd loads a host unit from elsewhere, e.g. /etc/systemd/user: a per-user
        # file from `host enable` would shadow it, so it counts as a foreign unit.
        other = Path(fragment)
        try:
            content = other.read_bytes()
        except OSError:
            content = b""  # unreadable here, e.g. root-only: still foreign, command unknown
        return ExistingHost(path=other, command=service_command(content), ours=False)
    recorded = read_state(config).get("host_unit")
    return classify_host_service(path, path.read_bytes(), recorded, loaded)


def regenerate_host_unit(config: Config, runner: Runner, environ: Mapping[str, str]) -> None:
    """Run `host enable` and record its unit; on any failure, put dogfood's old unit back.

    `host enable` can fail, or be interrupted, after it has replaced the unit. Setup has
    checked that the old one is dogfood's, and the recorded hash still names it.
    """
    path = host_service_path(environ)
    previous = path.read_bytes() if path.exists() else None
    try:
        enable_host(config, runner, environ)
        record_host_unit(config, environ)
    except BaseException:
        if previous is not None and (not path.exists() or path.read_bytes() != previous):
            with contextlib.suppress(Exception):
                write_private(path, previous)
                runner.run(["systemctl", "--user", "daemon-reload"], timeout=HOST_START_TIMEOUT_S)
                runner.say(f"put the previous {HOST_SYSTEMD_UNIT} back")
        raise


def record_host_unit(config: Config, environ: Mapping[str, str]) -> None:
    """Remember the unit `host enable` just wrote, so later runs know it is ours."""
    path = host_service_path(environ)
    if path.exists():
        digest = hashlib.sha256(path.read_bytes()).hexdigest()
        write_state(config, host_unit={"path": str(path), "sha256": digest})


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


# Through the authority's last `@`: a password may itself contain `@`.
CREDENTIAL_IN_URL = re.compile(r"(://)[^/\s?#]*@")


URL_USERINFO = re.compile(r"^(?P<scheme>[A-Za-z][A-Za-z0-9+.-]*)://(?P<userinfo>[^/@\s]+)@")


def remote_has_credentials(url: str) -> bool:
    """A password in the URL, or any userinfo over http(s), where it is a token.

    ``ssh://git@host/repo`` names only the ssh user, so it doesn't count.
    """
    found = URL_USERINFO.match(url)
    if found is None:
        return False
    return ":" in found["userinfo"] or found["scheme"].lower() in {"http", "https"}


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

    def _write(self, text: str) -> None:
        # A full disk must not stop a rollback halfway: the log is only a diagnostic.
        with contextlib.suppress(OSError):
            self.log.write(text)
            self.log.flush()

    def say(self, message: str) -> None:
        stamp = datetime.datetime.now(datetime.UTC).strftime("%H:%M:%S")
        self._write(f"[{stamp}] {redact(message)}\n")

    def run(
        self,
        args: Sequence[str | os.PathLike[str]],
        *,
        cwd: Path | None = None,
        env: Mapping[str, str] | None = None,
        check: bool = True,
        capture: bool = False,
        timeout: float | None = None,
    ) -> subprocess.CompletedProcess[str]:
        """Run *args*, logging the command and its redacted output.

        :param timeout: Seconds before the command is killed and :class:`ProbeTimeout` raised.
        """
        argv = [str(arg) for arg in args]
        self.say("$ " + shlex.join(argv))
        try:
            result = subprocess.run(
                argv,
                cwd=cwd,
                env=dict(env) if env is not None else None,
                text=True,
                # A stray non-UTF-8 byte from a build tool must not fail the step.
                errors="replace",
                stdin=subprocess.DEVNULL,
                stdout=subprocess.PIPE,
                stderr=subprocess.PIPE if capture else subprocess.STDOUT,
                check=False,
                timeout=timeout,
            )
        except subprocess.TimeoutExpired as exc:
            self.say(f"killed after {timeout:.0f} s")
            raise ProbeTimeout(
                f"`{redact(shlex.join(argv))}` took longer than {timeout:.0f} s"
            ) from exc
        # Child diagnostics can carry index or remote URLs with credentials; the log never does.
        logged = result.stderr if capture else result.stdout
        if logged:
            self._write(redact(logged))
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
    # Private: it records error messages, which can quote commands and their URLs.
    write_private(config.state_path, json.dumps(state, indent=2, sort_keys=True) + "\n")


def now_iso() -> str:
    return datetime.datetime.now(datetime.UTC).isoformat(timespec="seconds")


# --- build ----------------------------------------------------------------------------


def refuse_credential_remote(config: Config) -> None:
    """git would keep such a URL in repo/.git/config, outside any file dogfood keeps private."""
    if remote_has_credentials(config.remote):
        raise DogfoodError(
            "OMNIGENT_DOGFOOD_REMOTE contains credentials, which git would store in the\n"
            "clone's config. Use the URL without them and a git credential helper instead."
        )


def fetch(config: Config, runner: Runner) -> str:
    """Clone or fetch the dedicated repo and return the tracked commit."""
    if not (config.repo / ".git").exists() and not (config.repo / "HEAD").exists():
        # Setup checks this too, but an update also clones when repo/ is missing.
        refuse_credential_remote(config)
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


def build_environment(environ: Mapping[str, str]) -> dict[str, str]:
    env = caller_environment(environ)
    for name in ("VIRTUAL_ENV", "UV_PROJECT_ENVIRONMENT", "OMNIGENT_WRAPPER_COMMAND"):
        env.pop(name, None)
    return env


def remove_release(config: Config, release: Path, runner: Runner) -> None:
    runner.run(["git", "-C", config.repo, "worktree", "remove", "--force", release], check=False)
    shutil.rmtree(release, ignore_errors=True)
    runner.run(["git", "-C", config.repo, "worktree", "prune"], check=False)


def build_release(config: Config, sha: str, runner: Runner, environ: Mapping[str, str]) -> Path:
    """Create, install and smoke-test the release for *sha*."""
    release = release_dir(config, sha)
    if (release / READY_MARKER).exists():
        runner.say(f"release {sha[:12]} is already built")
        return release
    if release.exists():
        remove_release(config, release, runner)
    config.releases.mkdir(parents=True, exist_ok=True)
    env = build_environment(environ)
    try:
        runner.run(["git", "-C", config.repo, "worktree", "add", "--detach", release, sha])
        runner.run(["uv", "sync", *config.uv_sync_args], cwd=release, env=env)
        # A mirror index rewrites the registry URLs in uv.lock; keep the tree clean.
        runner.run(["git", "-C", release, "checkout", "--", "uv.lock"], check=False)
        python = release_python(release)
        smoke = "import omnigent.cli, omnigent.host.service_entry"
        runner.run([python, "-I", "-c", smoke], cwd=release, env=env)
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
    config: Config,
    runner: Runner,
    environ: Mapping[str, str],
    release: Path | None = None,
    *,
    timeout: float = STATUS_TIMEOUT_S,
    installed: bool = True,
) -> list[dict[str, object]]:
    """Return ``host status`` daemons serving this server's workspace (``[]`` for none).

    :param installed: Look where the installed host registered; else where `host enable`
        would register one now.

    Scoped with ``--server`` so another workspace's healthy host can't stand in for ours.
    ``host status --sessions`` makes several requests in a row, so the whole command gets
    *timeout*; past it, :class:`ProbeTimeout` is raised. A failed command or unreadable
    output raises :class:`StatusUnavailable`.
    """
    args = ("host", "status", "--json", "--sessions", "--server", config.server)
    result = runner.run(
        omnigent_command(config, *args, release=release),
        env=(status_environment if installed else host_enable_environment)(config, environ),
        check=False,
        capture=True,
        timeout=timeout,
    )
    try:
        daemons = json.loads(result.stdout)["daemons"]
    except (json.JSONDecodeError, KeyError, TypeError) as exc:
        raise StatusUnavailable(f"`host status` failed (exit {result.returncode})") from exc
    if result.returncode != 0 or not isinstance(daemons, list):
        raise StatusUnavailable(f"`host status` failed (exit {result.returncode})")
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
) -> bool:
    """Wait a bounded time for running turns; return whether some may still be running.

    Each status probe gets only what is left of the deadline (at least a second); a probe
    that runs past it counts as a drain that timed out. A probe without a usable session
    listing (a failed or unlaunchable command, or a daemon reporting an error) is retried
    until the deadline: an unknown host isn't an idle one.
    """
    deadline = time.monotonic() + config.drain_timeout

    def probe() -> list[str] | None:
        left = max(deadline - time.monotonic(), 1.0)
        try:
            daemons = host_status(config, runner, environ, release, timeout=left)
        except (StatusUnavailable, OSError) as exc:  # e.g. an interpreter that can't launch
            runner.say(f"can't list the host's sessions: {exc}")
            return None
        if any(daemon.get("error") for daemon in daemons):
            runner.say(f"can't list the host's sessions: {daemons[0].get('error')}")
            return None
        return running_session_ids(daemons)

    try:
        running = probe()
        while running != [] and (left := deadline - time.monotonic()) > 0:
            known = f"{len(running)} running session(s)" if running else "the host's sessions"
            runner.say(f"waiting for {known} to finish")
            time.sleep(min(10.0, left))
            running = probe()
    except ProbeTimeout:
        return True
    return running != []


def enable_host(config: Config, runner: Runner, environ: Mapping[str, str]) -> None:
    # Setup has already drained for a bounded time; don't let `host enable` wait unbounded.
    args = ("host", "enable", "--server", config.server, "--force")
    runner.run(omnigent_command(config, *args), env=host_enable_environment(config, environ))


def host_service(runner: Runner, action: str) -> None:
    timeout = HOST_STOP_TIMEOUT_S if action == "stop" else HOST_START_TIMEOUT_S
    runner.run(["systemctl", "--user", action, HOST_SYSTEMD_UNIT], timeout=timeout)


def wait_for_health(
    config: Config, runner: Runner, environ: Mapping[str, str], old_pid: object
) -> bool:
    """Whether a new host comes online before the health deadline, probes included."""
    deadline = time.monotonic() + config.health_timeout
    while (left := deadline - time.monotonic()) > 0:
        try:
            daemons = host_status(config, runner, environ, timeout=max(left, 1.0))
        except ProbeTimeout:
            return False
        except StatusUnavailable:
            daemons = []  # no answer yet; ask again until the deadline
        if host_is_healthy(daemons, old_pid):
            return True
        time.sleep(min(5.0, max(deadline - time.monotonic(), 0.0)))
    return False


# --- flows ----------------------------------------------------------------------------


def switch_links(config: Config, current: Path, previous: Path | None) -> None:
    replace_symlink(config.current, current)
    if previous is None:
        config.previous.unlink(missing_ok=True)
    else:
        replace_symlink(config.previous, previous)


def activate(
    config: Config,
    runner: Runner,
    environ: Mapping[str, str],
    links: tuple[Path, Path | None],
    *,
    old_pid: object,
    regenerate: bool,
) -> bool:
    """Stop the host, point the links at *links*, start it and report whether it came online.

    The host runs through ``current``, so it stops before ``current`` moves: a live host
    never sees another release's files. On success the downtime is a restart's.
    Only setup regenerates the host unit. Updates and rollbacks start it as installed,
    with the environment setup saw.
    """
    if host_service_path(environ).exists():
        host_service(runner, "stop")
    switch_links(config, *links)
    if regenerate:
        # `host enable` starts the stopped unit (`enable --now`).
        regenerate_host_unit(config, runner, environ)
    else:
        host_service(runner, "start")
    healthy = wait_for_health(config, runner, environ, old_pid)
    runner.say("host is online" if healthy else "host did not come online in time")
    return healthy


# Expected failures of an update; any of them leaves the running release alone.
SWITCH_ERRORS = (DogfoodError, OSError, subprocess.SubprocessError)


def restore(
    config: Config,
    runner: Runner,
    environ: Mapping[str, str],
    links: tuple[Path, Path | None],
    *,
    old_pid: object,
    start: Callable[[], None],
) -> bool:
    """Put the links back and start the installed unit; it always ends in a start attempt.

    A rollback never reruns `host enable`: whatever made it fail (an expired sign-in,
    say) would fail the old release's enable too, and the unit file is still the old
    one. A failed stop or flip is logged, and the start runs anyway, so the host isn't
    left stopped. It succeeds only if both links name the old releases again and the
    host comes online.
    """
    if host_service_path(environ).exists():
        try:
            host_service(runner, "stop")
        except SWITCH_ERRORS as exc:
            runner.say(f"stopping the host failed: {exc!r}")
            if not host_stopped(runner):
                # A live host runs from `current`'s files, so `current` mustn't move under it.
                runner.say("the failed release still runs, so the links stay on it")
                return False
    try:
        switch_links(config, *links)
    except OSError as exc:
        runner.say(f"putting the links back failed: {exc!r}")
    # What the links name now, whether or not that rename worked (they may never have moved).
    links_restored = (resolve_link(config.current), resolve_link(config.previous)) == links
    try:
        start()
        healthy = wait_for_health(config, runner, environ, old_pid)
    except Exception as exc:  # noqa: BLE001 - report it as a failed rollback
        runner.say(f"starting the host failed: {exc!r}")
        return False
    runner.say("host is online" if healthy else "host did not come online in time")
    if not links_restored:
        # The start still ran, but on whatever `current` names: not a rollback.
        runner.say("the links weren't put back, so this isn't a rollback")
    return healthy and links_restored


def try_switch(
    config: Config,
    runner: Runner,
    environ: Mapping[str, str],
    links: tuple[Path, Path | None],
    *,
    old_pid: object,
    regenerate: bool,
) -> bool:
    """Switch to *links* with :func:`activate`; report any error instead of raising."""
    try:
        return activate(config, runner, environ, links, old_pid=old_pid, regenerate=regenerate)
    except Exception as exc:  # noqa: BLE001 - any failure after the flip rolls back
        runner.say(f"switching releases failed: {exc!r}")
        return False


def switch_to(
    config: Config,
    release: Path,
    runner: Runner,
    environ: Mapping[str, str],
    *,
    regenerate: bool = False,
    on_rollback: Callable[[str], None] = lambda _result: None,
) -> tuple[bool, str | None]:
    """Make *release* current; on any failure put both links back and restart the old one.

    :param on_rollback: Called with the result to record (``"rolling back"`` or
        ``"interrupted; rolling back"``) before a rollback's first step.
    :returns: ``(healthy, outcome)``, where *outcome* is ``None`` on success, else
        ``"failed"`` (nothing to go back to), ``"rolled back"`` or ``"rollback failed"``.
    """
    old_current = resolve_link(config.current)
    old_previous = resolve_link(config.previous)
    # The old host's pid from systemd, not `host status`: the release being left may be
    # what broke. Unknown is fine; the old host is stopped before the new one is judged.
    old_pid = None
    if old_current is not None:
        with contextlib.suppress(*SWITCH_ERRORS):
            old_pid = service_main_pid(runner)
    release = release.resolve()
    new_previous = old_current if old_current not in (None, release) else old_previous
    options = {"regenerate": regenerate}

    def roll_back(old: Path, recorded: str) -> str:
        start_attempted = False

        def start_host() -> None:
            nonlocal start_attempted
            start_attempted = True
            host_service(runner, "start")

        try:
            # Recorded first, and stop signals are held off, before the rollback's first step.
            on_rollback(recorded)
            runner.say(f"rolling back to {old.name}")
            try:
                # Probe with the old release: the failed one's interpreter may be what broke.
                failed_pid = host_pid(
                    host_status(config, runner, environ, old, timeout=ROLLBACK_PROBE_TIMEOUT_S)
                )
            except SWITCH_ERRORS:
                failed_pid = None
            back = (old, old_previous)
            if restore(config, runner, environ, back, old_pid=failed_pid, start=start_host):
                return "rolled back"
        except BaseException as exc:
            # A second Ctrl-C: put the links back on the release that was running, but only
            # once the failed host has stopped; a live host runs from `current`'s files.
            outcome = "rollback interrupted; the failed release may still run"
            with contextlib.suppress(Exception):
                if host_stopped(runner):
                    switch_links(config, old, old_previous)
                    outcome = "rollback interrupted; the host may be down"
            exc.dogfood_outcome = outcome  # type: ignore[attr-defined]
            raise
        finally:
            # Whatever went wrong above, never leave the host stopped (start is idempotent).
            if not start_attempted:
                with contextlib.suppress(Exception):
                    host_service(runner, "start")
        runner.say(f"rolling back to {old.name} failed too; the host may be down")
        return "rollback failed"

    def restart_same_release(recorded: str) -> None:
        # Nothing to roll back to, but the switch stopped the host: start the installed
        # unit again, without rerunning `host enable` or picking an older release. Like
        # a rollback, it's recorded first and holds off further stop signals.
        if old_current is not None and host_service_path(environ).exists():
            on_rollback(recorded)
            with contextlib.suppress(Exception):
                host_service(runner, "start")

    can_roll_back = old_current is not None and old_current != release
    try:
        if try_switch(
            config, runner, environ, (release, new_previous), old_pid=old_pid, **options
        ):
            return True, None
    except BaseException as exc:
        # Ctrl-C or a stop signal: put back the old release's links and its running host.
        runner.say("interrupted")
        outcome = "no rollback"
        if old_current and can_roll_back:
            outcome = roll_back(old_current, "interrupted; rolling back")
        else:
            restart_same_release("interrupted; restarting")
        exc.dogfood_outcome = outcome  # type: ignore[attr-defined]
        raise
    if old_current is None or not can_roll_back:
        restart_same_release("restarting")
        return False, "failed"
    return False, roll_back(old_current, "rolling back")


@contextlib.contextmanager
def record_interruption(config: Config, key: str) -> Iterator[Callable[[], None]]:
    """Leave a final result in ``state.json`` when Ctrl-C or a stop signal ends a run.

    Yields the callback to run before any rollback starts.
    """

    def rolling_back(result: str) -> None:
        # systemd sends SIGTERM to the whole unit again; finish the rollback it started.
        # The unit's TimeoutStopSec bounds it.
        if signal.getsignal(signal.SIGTERM) is raise_on_sigterm:
            signal.signal(signal.SIGTERM, signal.SIG_IGN)
        # If the rollback is killed too, status still says what was going on. A full disk
        # must not keep the rollback from running, so this is best-effort.
        with contextlib.suppress(OSError):
            write_state(config, **{key: {"since": now_iso(), "result": result}})

    try:
        yield rolling_back
    except (KeyboardInterrupt, SystemExit) as exc:
        outcome = getattr(exc, "dogfood_outcome", "links unchanged")
        write_state(config, **{key: {"finished": now_iso(), "result": f"interrupted; {outcome}"}})
        raise


def do_update(config: Config, runner: Runner, environ: Mapping[str, str], *, force: bool) -> int:
    with update_lock(config), record_interruption(config, "last_update") as rolling_back:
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
            require_own_host(config, environ)
            release = build_release(config, sha, runner, environ)
            # Through the built release: the current one's interpreter may be what broke.
            timed_out = drain(config, runner, environ, release)
            # The build and drain take minutes; a unit replaced meanwhile isn't touched.
            require_own_host(config, environ)
            healthy, outcome = switch_to(
                config, release, runner, environ, on_rollback=rolling_back
            )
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
            },
        )
        return 0 if healthy else 1


def require_own_host(config: Config, environ: Mapping[str, str]) -> None:
    """Update and rollback only restart the host unit setup wrote, never a user's own."""
    host = existing_host(config, environ)
    if host is None or not host.ours:
        overridden = f" (drop-ins override it: {', '.join(host.overrides)})" if host else ""
        raise DogfoodError(
            f"The host service isn't the one setup installed{overridden}; run setup."
        )


def do_rollback(config: Config, runner: Runner, environ: Mapping[str, str]) -> int:
    with update_lock(config), record_interruption(config, "last_rollback") as rolling_back:
        require_own_host(config, environ)
        target = resolve_link(config.previous)
        if target is None or not target.exists():
            raise DogfoodError("There is no previous release to roll back to.")
        healthy, outcome = switch_to(config, target, runner, environ, on_rollback=rolling_back)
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


RELEASE_NAME = re.compile(r"[0-9a-f]{12}")


def built_releases(config: Config) -> list[Path]:
    """The releases dogfood built; anything else under ``releases/`` is left alone."""
    if not config.releases.exists():
        return []
    return [
        path
        for path in config.releases.iterdir()
        if RELEASE_NAME.fullmatch(path.name)
        and not path.is_symlink()
        and (path / READY_MARKER).is_file()
    ]


def prune(config: Config, runner: Runner) -> None:
    releases = built_releases(config)
    protected = [resolve_link(config.current), resolve_link(config.previous)]
    for path in releases_to_prune(releases, config.keep, protected):
        runner.say(f"pruning release {path.name}")
        remove_release(config, path, runner)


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


def check_tools() -> list[str]:
    return [tool for tool in ("git", "uv") if shutil.which(tool) is None]


def check_platform() -> None:
    """dogfood needs systemd user services, and systemd-run to update outside the host."""
    missing = [tool for tool in ("systemctl", "systemd-run") if shutil.which(tool) is None]
    if platform.system() == "Linux" and not missing:
        return
    found = f"{platform.system()}, missing {', '.join(missing)}" if missing else platform.system()
    raise DogfoodError(
        f"dogfood supports only Linux with systemd user services ({found} here). It runs\n"
        "updates in a transient `systemd-run --user` unit so restarting the host can't kill\n"
        "them. Without that, run your host yourself from a checkout you keep current, e.g.\n"
        "`uv sync` there, then `omnigent host enable --server <url>`. macOS is a follow-up."
    )


def check_saved_server(config: Config) -> None:
    """One dogfood home serves one server; switching means removing it first."""
    saved = read_env_file(config.home / "config.env").get("OMNIGENT_DOGFOOD_SERVER", "")
    if saved and config.server and saved.strip() != config.server:
        raise DogfoodError(
            f"dogfood is set up for {saved}, not {config.server}, and doesn't switch servers.\n"
            "Follow 'Removing it' in dev/dogfood/README.md, then run setup with the new\n"
            "OMNIGENT_DOGFOOD_SERVER. Or set OMNIGENT_DOGFOOD_HOME to a separate home, once the\n"
            "other host is removed: there is one host service per user."
        )


def manual_replace_steps(host: ExistingHost) -> str:
    """What the user does by hand to switch from their own host service to dogfood."""
    overrides = "".join(f"  overridden by: {path}\n" for path in host.overrides)
    drop_ins = "  Also remove those drop-ins, then `systemctl --user daemon-reload`.\n"
    return (
        f"A host service that isn't exactly the one dogfood installed exists: {host.path}\n"
        f"  runs: {shlex.join(host.command)}\n"
        f"{overrides}"
        "dogfood never replaces a host service it didn't write. To switch to dogfood:\n"
        f"  1. Keep a copy of {host.path} to go back to later.\n"
        "  2. Remove it the way you installed it, e.g. `omnigent host disable`.\n"
        f"{drop_ins if host.overrides else ''}"
        "  3. Run setup again.\n"
        "See 'Switching from your own host' in dev/dogfood/README.md."
    )


def setup_preflight(config: Config, environ: Mapping[str, str]) -> None:
    """Check everything setup needs before it changes anything."""
    if not config.server:
        raise DogfoodError("Set OMNIGENT_DOGFOOD_SERVER to your Omnigent server URL.")
    refuse_credential_remote(config)
    if missing := check_tools():
        raise DogfoodError(f"Missing tools on PATH: {', '.join(missing)}")
    host = existing_host(config, environ)
    if host is not None and not host.ours:
        raise DogfoodError(manual_replace_steps(host))


def host_stopped(runner: Runner) -> bool:
    """Whether systemd says the host service has no main process; ``False`` if unknown."""
    try:
        return service_main_pid(runner) is None
    except SWITCH_ERRORS:
        return False


def service_main_pid(runner: Runner) -> int | None:
    """The host service's running main process, or ``None`` when systemd reports none.

    A failed or unreadable answer raises :class:`StatusUnavailable`, and one that takes
    longer than :data:`MAIN_PID_TIMEOUT_S` raises :class:`ProbeTimeout`: neither is a
    stopped host.
    """
    args = ["systemctl", "--user", "show", "--property=MainPID", "--value", HOST_SYSTEMD_UNIT]
    result = runner.run(args, check=False, capture=True, timeout=MAIN_PID_TIMEOUT_S)
    output = result.stdout.strip()
    if result.returncode != 0 or not output.isdigit():
        raise StatusUnavailable(f"systemd didn't report the host's MainPID: {output!r}")
    return int(output) or None


def refuse_foreign_daemon(
    config: Config, runner: Runner, environ: Mapping[str, str], release: Path
) -> None:
    """Stop before `host enable` would end another host's sessions for this server.

    A unit file isn't enough: the live host must be the dogfood service's own process.
    It looks where the installed host registered and, if this setup names another data
    or config directory, where `host enable --force` will look too.
    """
    contexts = [True]
    if discovery(status_environment(config, environ)) != discovery(
        host_enable_environment(config, environ)
    ):
        contexts.append(False)
    for installed in contexts:
        try:
            daemons = host_status(config, runner, environ, release, installed=installed)
        except StatusUnavailable as exc:
            raise DogfoodError(
                f"Setup couldn't check whether another host serves {config.server}: {exc}. "
                "Run setup again once `omnigent host status` works."
            ) from exc
        pid = host_pid(daemons)
        if pid is not None and not (
            existing_host(config, environ) and pid == service_main_pid(runner)
        ):
            break
    else:
        return
    raise DogfoodError(
        f"A host (pid {pid}) already serves {config.server}, and the dogfood service didn't "
        "start it. Stop it yourself once its sessions are idle, e.g. "
        f"`omnigent host stop --server {config.server}`, then run setup again."
    )


def check_ownership(
    config: Config, runner: Runner, environ: Mapping[str, str], release: Path
) -> ExistingHost | None:
    """Refuse a host unit, or a live host, that isn't dogfood's; return the unit if any."""
    host = existing_host(config, environ)
    if host is not None and not host.ours:
        raise DogfoodError(manual_replace_steps(host))
    refuse_foreign_daemon(config, runner, environ, release)
    return host


def do_setup(config: Config, runner: Runner, environ: Mapping[str, str]) -> int:
    setup_preflight(config, environ)
    with update_lock(config), record_interruption(config, "setup") as rolling_back:
        # Under the lock: a setup that loses it, or comes second, can't change the settings
        # the host was set up with.
        check_saved_server(config)
        write_env_file(config.home / "config.env", saved_settings(config, environ))
        install_self(config)
        sha = fetch(config, runner)
        release = build_release(config, sha, runner, environ)
        # The build and the drain take minutes; a unit or host installed meanwhile is
        # checked again after each, right before the switch.
        host = check_ownership(config, runner, environ, release)
        if host is not None:
            drain(config, runner, environ, release)
            check_ownership(config, runner, environ, release)
        healthy, outcome = switch_to(
            config, release, runner, environ, regenerate=True, on_rollback=rolling_back
        )
        current = resolve_link(config.current)
        running = current.name if current else None
        write_state(
            config,
            current=running,
            setup={"finished": now_iso(), "healthy": healthy, "result": outcome or "ok"},
        )
    # After a rollback that's the old release, not the commit setup built.
    print(f"Host: {HOST_SYSTEMD_UNIT} on {running}" + (f" ({outcome})" if outcome else ""))
    print(f"Web UI: run `just dev ui --prod --server {config.server}` from {config.current}")
    return 0 if healthy else 1


def install_self(config: Config) -> Path:
    """Copy this script out of any release, so pruning can't remove a running updater."""
    target = config.home / "bin" / "dogfood.py"
    source = Path(__file__).resolve()
    target.parent.mkdir(parents=True, exist_ok=True)
    if not (target.exists() and target.samefile(source)):
        # A transient updater starting now must never read a half-written copy.
        temp = target.with_name(f".{target.name}.tmp")
        shutil.copy2(source, temp)
        os.replace(temp, target)
    return target


def detach_environment(config: Config, environ: Mapping[str, str]) -> dict[str, str]:
    """The allowlisted variables a detached update inherits; never tokens."""
    names = DETACH_ENV_NAMES | set(config.pass_env)
    return {
        key: value
        for key, value in caller_environment(environ).items()
        if key in names or key.startswith(DETACH_ENV_PREFIXES)
    }


def detach_command(
    script: Path, unit: str, names: Sequence[str], args: Sequence[str], stop_timeout: int
) -> list[str]:
    """Build the transient unit that runs an update outside the host's cgroup.

    ``--setenv=NAME`` copies each value from systemd-run's own environment, so values
    never appear on a command line or in a file.

    :param stop_timeout: Seconds a stop waits for the rollback its SIGTERM starts.
    """
    return [
        "systemd-run",
        "--user",
        f"--unit={unit}",
        "--collect",
        "--quiet",
        f"--property=TimeoutStopSec={stop_timeout}",
        *(f"--setenv={name}" for name in sorted(names)),
        # -I: the user manager's PYTHONPATH or PYTHONHOME can't affect the updater's startup.
        sys.executable,
        "-I",
        str(script),
        *args,
        "--foreground",
    ]


def rollback_stop_timeout(config: Config) -> int:
    """A stop's SIGTERM ends a drain at once; only the rollback it starts needs time.

    That rollback's waits run one after another, and each is bounded: the sum covers them.
    """
    waits = (
        ROLLBACK_PROBE_TIMEOUT_S + HOST_STOP_TIMEOUT_S + MAIN_PID_TIMEOUT_S + HOST_START_TIMEOUT_S
    )
    return math.ceil(waits + config.health_timeout) + ROLLBACK_SLACK_S


# Set in the transient unit, where the updater trims its own environment on start.
DETACHED_MARKER = "OMNIGENT_DOGFOOD_DETACHED"


def keep_only_detached_environment() -> None:
    """Drop what the user manager adds: a transient unit inherits its variables too."""
    keep = detach_environment(load_config(os.environ), os.environ)
    os.environ.clear()
    os.environ.update(keep)


def detach(config: Config, environ: Mapping[str, str], args: Sequence[str]) -> int:
    """Start an update or rollback in the background, outside the host service."""
    script = install_self(config)
    stamp = datetime.datetime.now(datetime.UTC).strftime("%Y%m%dT%H%M%SZ")
    run_id = f"{stamp}-{secrets.token_hex(3)}"
    log_path = config.logs / f"{args[0]}-{run_id}.log"
    env = {
        **detach_environment(config, environ),
        "OMNIGENT_DOGFOOD_LOG": str(log_path),
        DETACHED_MARKER: "1",
    }
    unit = f"{UPDATE_UNIT_PREFIX}-{run_id}"
    started = subprocess.run(
        detach_command(script, unit, list(env), args, rollback_stop_timeout(config)),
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


def do_status(config: Config) -> int:
    state = read_state(config)
    current = resolve_link(config.current)
    previous = resolve_link(config.previous)
    report: dict[str, object] = {
        "home": str(config.home),
        "server": config.server,
        "current": current.name if current else None,
        "previous": previous.name if previous else None,
        "state": state,
    }
    active = subprocess.run(
        ["systemctl", "--user", "is-active", HOST_SYSTEMD_UNIT],
        capture_output=True,
        text=True,
        check=False,
    )
    report[HOST_SYSTEMD_UNIT] = active.stdout.strip()
    print(json.dumps(report, indent=2, sort_keys=True))
    return 0


def do_logs(config: Config, args: argparse.Namespace) -> int:
    logs = (
        sorted(config.logs.glob("*.log"), key=lambda path: path.stat().st_mtime)
        if config.logs.exists()
        else []
    )
    if not logs:
        print("No update logs yet.")
        return 0
    lines = logs[-1].read_text(errors="replace").splitlines()
    print(f"==> {logs[-1]}")
    print("\n".join(lines[-args.lines :]))
    return 0


def parser() -> argparse.ArgumentParser:
    root = argparse.ArgumentParser(prog="dogfood", description=__doc__.splitlines()[0])
    commands = root.add_subparsers(dest="command", required=True)
    commands.add_parser("setup", help="Clone, build and start the host.")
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
    commands.add_parser("status", help="Show releases, services and the last update.")
    logs = commands.add_parser("logs", help="Show the latest setup, update or rollback log.")
    logs.add_argument("-n", "--lines", type=int, default=60)
    return root


def open_log(config: Config, command: str, environ: Mapping[str, str]) -> TextIO:
    if path := environ.get("OMNIGENT_DOGFOOD_LOG"):
        return open_private(Path(path))
    if command in {"setup", "update", "rollback"}:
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


def raise_on_sigterm(signum: int, _frame: object) -> None:
    raise SystemExit(128 + signum)


@contextlib.contextmanager
def exit_on_sigterm() -> Iterator[None]:
    """Turn SIGTERM (``systemctl --user stop``, a logout) into SystemExit.

    A switch then undoes itself instead of dying with the links flipped.
    """
    previous = signal.signal(signal.SIGTERM, raise_on_sigterm)
    try:
        yield
    finally:
        signal.signal(signal.SIGTERM, previous)


# They restart the host, so they run outside it: an agent on that host survives.
DETACHED_COMMANDS = frozenset({"update", "rollback"})


def main(argv: Sequence[str] | None = None) -> int:
    args = parser().parse_args(argv)
    try:
        if os.environ.get(DETACHED_MARKER) == "1":
            keep_only_detached_environment()
        environ = dict(os.environ)
        config = load_config(environ)
        if args.command in {"setup", "update", "rollback"}:
            check_wrapper_policy(config, environ)
        if args.command != "logs":
            check_platform()
        if args.command in {"setup", "update", "rollback"}:
            check_saved_server(config)
        if args.command in DETACHED_COMMANDS and not args.foreground:
            if not config.server:
                raise DogfoodError("Run setup first (OMNIGENT_DOGFOOD_SERVER is not set).")
            forced = ["--force"] if getattr(args, "force", False) else []
            return detach(config, environ, [args.command, *forced])
        runner = Runner(open_log(config, args.command, environ))
        with exit_on_sigterm():
            if args.command == "setup":
                return do_setup(config, runner, environ)
            if args.command == "update":
                return do_update(config, runner, environ, force=args.force)
            if args.command == "rollback":
                return do_rollback(config, runner, environ)
        if args.command == "status":
            return do_status(config)
        return do_logs(config, args)
    except DogfoodError as exc:
        print(f"dogfood: {redact(str(exc))}", file=sys.stderr)
        return 1
    except KeyboardInterrupt:
        print("dogfood: interrupted", file=sys.stderr)
        return 130


if __name__ == "__main__":
    raise SystemExit(main())
