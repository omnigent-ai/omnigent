"""
Provider-agnostic interface for running Omnigent hosts in remote sandboxes.

A *sandbox launcher* wraps one sandbox provider (Databricks Lakebox, Modal,
Daytona, …) behind the small set of transport / lifecycle primitives that the
generic bootstrap flow in :mod:`omnigent.onboarding.sandboxes.bootstrap`
composes: provision a sandbox, run commands in it, ship files into it, stream
a PTY-backed process out of it, forward a local port into it, and hold a
foreground process open. Everything provider-specific (CLI bootstrap, SSH
quirks, image contents, pip flags) lives behind a :class:`SandboxLauncher`
implementation; everything provider-agnostic (wheel builds, the in-sandbox
App OAuth dance, host registration) lives in ``bootstrap``.

Injected host config uses the loader's ``OMNIGENT_CONFIG_HOME`` resolution,
atomically replaces its config and ownership-marker files, and removes a
previously injected value only while it remains unchanged by the user.
"""

from __future__ import annotations

import base64
import json
import logging
import math
import os
import secrets
import shlex
from abc import ABC, abstractmethod
from contextlib import AbstractContextManager, nullcontext
from dataclasses import dataclass, field
from functools import partial
from typing import TYPE_CHECKING, ClassVar

import click

from omnigent.host import HOST_FATAL_EXIT_CODE, HOST_SIGTERM_EXIT_CODE
from omnigent.host.identity import HOST_ID_ENV_VAR, HOST_NAME_ENV_VAR, HOST_TOKEN_ENV_VAR
from omnigent.onboarding.sandboxes import types as _sandbox_types

if TYPE_CHECKING:
    from collections.abc import Callable, Iterator, Mapping, Sequence
    from pathlib import Path

    from omnigent.onboarding.sandboxes.profiles import (
        ProviderSandboxProfile,
        SandboxProfileContext,
    )
    from omnigent.onboarding.sandboxes.types import RepoWorkspace


DEFAULT_HOST_IMAGE: str = "ghcr.io/omnigent-ai/omnigent-host:latest"
"""Default sandbox image across providers: the official prebaked
Omnigent host image, published by CI from the ``host`` target of
``deploy/docker/Dockerfile`` (``:latest`` tracks main; ``:sha-<short>``
pins a commit). It bakes the full omnigent install plus git / tmux /
curl and the coding-harness CLIs, so sandbox creation skips the
in-sandbox dependency install. Providers layer their own override
mechanisms (env var / server config) on top of this default."""

_logger = logging.getLogger(__name__)

# Where the detached in-sandbox host writes its stdout and stderr.
HOST_STDOUT_LOG_PATH: str = "/tmp/omnigent-host.log"
# Bounds on each log tail read by ``capture_logs`` so a huge or single-line
# log cannot bloat the server log.
_LOG_TAIL_LINES: int = 100
_LOG_TAIL_MAX_BYTES: int = 8192
# In-sandbox process-log destinations tailed by ``capture_logs``.
_CAPTURED_PROCESS_LOG_DESTINATIONS: tuple[str, ...] = ("host", "runner")

MANAGED_KEEPALIVE_INTERVAL_ENV_VAR: str = "OMNIGENT_MANAGED_KEEPALIVE_INTERVAL_S"
"""Environment variable overriding the managed-sandbox keepalive cadence (seconds)."""

# Global default keepalive cadence, used by every managed provider except
# agent_sandbox. Providers whose keep_alive is idempotent ("configure once")
# don't need a fast cadence, so the default stays cheap.
_DEFAULT_MANAGED_KEEPALIVE_INTERVAL_S: float = 600.0
# agent_sandbox pushes an absolute shutdownTime forward and runs a SHORT window,
# so it must refresh fast (its window floor is twice this). Scoped to the
# provider so lowering it does not multiply every other provider's write load.
_AGENT_SANDBOX_KEEPALIVE_INTERVAL_S: float = 60.0
_MIN_MANAGED_KEEPALIVE_INTERVAL_S: float = 5.0
# Ceiling so a finite-but-huge override (e.g. 1e308) cannot overflow the
# window-floor math (ceil(2 * interval)); an hour is already far past useful.
_MAX_MANAGED_KEEPALIVE_INTERVAL_S: float = 3600.0


def resolve_managed_keepalive_interval_s(provider: str | None = None) -> float:
    """
    How often the server refreshes a live managed sandbox's liveness, in seconds.

    Provider-scoped default: ``agent_sandbox`` refreshes fast (60s) because it
    pushes an absolute deadline forward under a short window; every other
    provider uses the cheaper 600s default. :data:`MANAGED_KEEPALIVE_INTERVAL_ENV_VAR`
    overrides both when set (advanced/experimental — the operator-facing knob is
    ``keep_warm_s``), floored at a small minimum so a typo cannot spin the loop.
    Resolved live from the env on each call (no snapshot), so the server loop
    cadence and the ``agent_sandbox`` window floor cannot disagree.
    """
    default = (
        _AGENT_SANDBOX_KEEPALIVE_INTERVAL_S
        if provider == "agent_sandbox"
        else _DEFAULT_MANAGED_KEEPALIVE_INTERVAL_S
    )
    raw = os.environ.get(MANAGED_KEEPALIVE_INTERVAL_ENV_VAR, "").strip()
    if not raw:
        return default
    try:
        parsed = float(raw)
    except ValueError:
        _logger.warning(
            "ignoring %s=%r (not a number); using %ss",
            MANAGED_KEEPALIVE_INTERVAL_ENV_VAR,
            raw,
            default,
        )
        return default
    if not math.isfinite(parsed):
        # "nan"/"inf" parse cleanly but blow up downstream in int/ceil(2 * x);
        # a non-finite typo must fail safe like any other bad value.
        _logger.warning(
            "ignoring %s=%r (not a finite number); using %ss",
            MANAGED_KEEPALIVE_INTERVAL_ENV_VAR,
            raw,
            default,
        )
        return default
    if parsed < _MIN_MANAGED_KEEPALIVE_INTERVAL_S:
        _logger.warning(
            "%s=%r is below the %ss minimum; using %ss",
            MANAGED_KEEPALIVE_INTERVAL_ENV_VAR,
            raw,
            _MIN_MANAGED_KEEPALIVE_INTERVAL_S,
            _MIN_MANAGED_KEEPALIVE_INTERVAL_S,
        )
        return _MIN_MANAGED_KEEPALIVE_INTERVAL_S
    if parsed > _MAX_MANAGED_KEEPALIVE_INTERVAL_S:
        _logger.warning(
            "%s=%r is above the %ss maximum; using %ss",
            MANAGED_KEEPALIVE_INTERVAL_ENV_VAR,
            raw,
            _MAX_MANAGED_KEEPALIVE_INTERVAL_S,
            _MAX_MANAGED_KEEPALIVE_INTERVAL_S,
        )
        return _MAX_MANAGED_KEEPALIVE_INTERVAL_S
    return parsed


# Ceiling for the in-sandbox host restart backoff, so a host that crashes on
# every attempt settles into a slow retry instead of a hot loop.
_RESTART_MAX_DELAY_S: int = 30


def host_image_wheel_install_command(remote_tgz_path: str) -> str:
    """
    Build the remote shell command that overlays locally-built wheels
    onto a sandbox booted from the prebaked host image
    (:data:`DEFAULT_HOST_IMAGE`).

    Shared by every launcher whose sandboxes boot from that image
    (Modal, Daytona): the right pip flags are a property of the image,
    not the provider.

    ``--force-reinstall`` is required because the host image bakes
    omnigent at the same ``0.1.0`` version. Without it, pip sees the
    version satisfied and silently skips, leaving the sandbox on the
    baked code while the CLI reports success.

    ``--no-deps`` skips the (already baked) dependency tree, so the
    overlay is just the three local wheels. A local checkout that adds
    a brand-new dependency surfaces as ImportError at runtime until
    the official image rebuilds with it (next main commit) — one-time
    manual pip-install of that package per affected sandbox in the
    meantime.

    The image's venv pip is first on PATH, so the install lands in the
    venv and entry points stay in ``/opt/venv/bin``.

    :param remote_tgz_path: Sandbox path of the shipped tarball, e.g.
        ``"/tmp/oa-wheels.tgz"``.
    :returns: Shell command string for :meth:`SandboxLauncher.run`.
    """
    return (
        "cd /tmp && rm -rf oa-wheels && mkdir oa-wheels && "
        f"tar xzf {remote_tgz_path} -C oa-wheels --warning=no-unknown-keyword && "
        "pip install --quiet --force-reinstall --no-deps "
        "--no-warn-script-location oa-wheels/*.whl"
    )


# Prefix for the private dir a launcher creates under world-writable ``/tmp``
# to record the pid of an exec'd foreground process (several providers' SDKs
# expose no kill handle for exec'd processes, so the pid is recorded and a
# second exec signals it on detach). The dir carries an unpredictable random
# suffix and is created mode 700 with a bare ``mkdir`` that fails closed if
# the path already exists, so a co-tenant on the sandbox can't pre-create,
# symlink-redirect, or read the pidfile in ``/tmp``.
_FOREGROUND_RUNDIR_PREFIX: str = "/tmp/oa-foreground-"


def foreground_pidfile() -> tuple[str, str]:
    """Allocate a private, unpredictably-named pidfile under ``/tmp``.

    Used by :meth:`SandboxLauncher.exec_foreground` implementations whose
    SDK cannot kill an exec'd process through its handle (Modal,
    CoreWeave, OpenShell). The caller records the remote pid with
    :func:`foreground_record_prefix` and tears it down with
    :func:`foreground_kill_command`, both of which operate on the paths
    returned here.

    The pidfile lives in a fresh dir created ``mode 700`` with a bare
    ``mkdir`` (no ``-p``) so it **fails closed** if the path already
    exists — a co-tenant can't pre-seed a symlink we'd write through, nor
    read our pid back, in the world-writable ``/tmp`` it lives under.

    :returns: A ``(run_dir, pidfile)`` pair of absolute ``/tmp`` paths.
        ``run_dir`` is ``/tmp/oa-foreground-<32 hex chars>`` and
        ``pidfile`` is ``<run_dir>/pid``.
    """
    run_dir = f"{_FOREGROUND_RUNDIR_PREFIX}{secrets.token_hex(16)}"
    return run_dir, f"{run_dir}/pid"


def foreground_record_prefix(pidfile: str) -> str:
    """Shell prefix that creates the run dir and records the shell pid.

    ``mkdir -m 700`` (no ``-p``) fails closed if the path exists, and
    ``echo $$`` writes the shell pid before the caller swaps in the real
    command via ``exec`` (which keeps the pid across the swap). Both
    paths are :func:`shlex.quote`-d before interpolation so the function
    stays safe even if a future caller passes a non-hex path; the
    standard hex paths from :func:`foreground_pidfile` quote harmlessly.

    :param pidfile: The pidfile path returned by :func:`foreground_pidfile`.
    :returns: A shell fragment such as ``"mkdir -m 700 /tmp/… && echo $$ > /tmp/…/pid && "``
        to prepend before the foreground command.
    """
    run_dir = pidfile.rsplit("/", 1)[0]
    q_dir = shlex.quote(run_dir)
    q_pid = shlex.quote(pidfile)
    return f"mkdir -m 700 {q_dir} && echo $$ > {q_pid} && "


def foreground_kill_command(pidfile: str) -> str:
    """Shell command that signals the recorded pid and drops the run dir.

    Only a fully-numeric pid read back from the private pidfile is ever
    signalled — the ``case`` rejects empty and non-numeric content, so
    unvalidated file contents never reach ``kill``. The run dir is then
    removed so a successful foreground run leaves nothing behind in
    ``/tmp``.

    :param pidfile: The pidfile path returned by :func:`foreground_pidfile`.
    :returns: A self-contained shell command string for a second exec.
    """
    run_dir = pidfile.rsplit("/", 1)[0]
    q_dir = shlex.quote(run_dir)
    q_pid = shlex.quote(pidfile)
    return (
        f"pid=$(cat {q_pid} 2>/dev/null); "
        f'case "$pid" in ""|*[!0-9]*) ;; *) kill "$pid" 2>/dev/null ;; esac; '
        f"rm -rf {q_dir}"
    )


# In-sandbox write of an injected host config, run via ``python3 -c``.
# Self-contained on purpose (stdlib + yaml, both baked into any image that can
# run ``omnigent host``): importing merge logic from the sandbox's installed
# omnigent package would tie the feature to the IMAGE's package version, and
# operator-supplied images may predate it. ``__PAYLOAD__`` is replaced with a
# base64 Python literal — its alphabet has no quote or shell metacharacter, so
# arbitrary YAML content can never break out of the script.
#
# A marker records the previous payload. Each run removes exactly the names it
# injected last time — the server OWNS the names/keys it injects, so a renamed
# gateway or a removed block never strands a stale entry that could collide on a
# ``default`` scope. User-created entries under OTHER names are never in the
# marker and so are never touched. A missing or corrupt marker skips removal
# entirely — never delete without evidence of what was injected.
_HOST_CONFIG_WRITE_SCRIPT: str = """\
import base64, json, os, tempfile, yaml

config_home = os.environ.get("OMNIGENT_CONFIG_HOME")
config_dir = config_home if config_home else os.path.join(os.path.expanduser("~"), ".omnigent")
path = os.path.join(config_dir, "config.yaml")
marker = os.path.join(config_dir, ".injected_host_config.json")
existing = {}
if os.path.exists(path):
    with open(path) as f:
        loaded = yaml.safe_load(f)
    if isinstance(loaded, dict):
        existing = loaded
previous = {}
try:
    with open(marker) as f:
        loaded = json.load(f)
    if isinstance(loaded, dict):
        previous = loaded
except (OSError, ValueError):
    pass
for key, value in previous.items():
    if key == "providers" and isinstance(value, dict):
        current = existing.get(key)
        if isinstance(current, dict):
            for name in value:
                current.pop(name, None)
            if not current:
                existing.pop(key, None)
    else:
        existing.pop(key, None)
injected = json.loads(base64.b64decode(__PAYLOAD__).decode())
for key, value in injected.items():
    current = existing.get(key)
    if key == "providers" and isinstance(current, dict) and isinstance(value, dict):
        existing[key] = {**current, **value}
    else:
        existing[key] = value

def atomic_write(path, dump):
    temp_path = None
    try:
        with tempfile.NamedTemporaryFile("w", dir=os.path.dirname(path), delete=False) as f:
            temp_path = f.name
            dump(f)
            f.flush()
            os.fsync(f.fileno())
        os.replace(temp_path, path)
    except BaseException:
        if temp_path is not None:
            try:
                os.remove(temp_path)
            except OSError:
                pass
        raise

if injected or previous:
    os.makedirs(config_dir, exist_ok=True)
    atomic_write(
        path,
        lambda f: yaml.safe_dump(existing, f, default_flow_style=False, sort_keys=True),
    )
if injected:
    atomic_write(marker, lambda f: json.dump(injected, f))
elif previous:
    os.remove(marker)
"""


def render_host_config_write_command(host_config: dict[str, object]) -> str:
    """
    Build the remote command that installs *host_config* into the
    sandbox's config directory before ``omnigent host`` starts. The directory
    is ``$OMNIGENT_CONFIG_HOME`` when truthy, otherwise ``~/.omnigent``, exactly
    matching :func:`omnigent.onboarding.provider_config._config_path`.

    Server-managed replacement semantics: the server OWNS the names/keys it
    injects. Entries recorded in the previous marker are removed first BY NAME,
    then the current payload merges in with
    ``omnigent.cli._save_global_config``'s
    ``deep_merge_keys=("providers",)`` semantics — ``providers`` one
    level deep and every other top-level key wholesale. Removing by name (rather
    than only when unchanged) is deliberate: a renamed gateway must not leave
    its old entry behind, since two entries claiming the same ``default`` scope
    is a sandbox load error. User-created config under names the server never
    injects is never in the marker and so always survives; a name the server
    injects is server-managed, and an in-sandbox edit to it does not persist
    across the next replacement. An empty *host_config* renders a pure cleanup
    command. A missing or corrupt marker skips removal rather than guessing
    ownership. Shared by both launch seams — the exec-model
    :meth:`SandboxLauncher.start_host` and the Kubernetes init container — so the
    behavior cannot drift between providers.

    Both config and marker writes use a fully-written, fsynced temporary file
    in the destination directory followed by :func:`os.replace`, so an
    interrupted write cannot expose a truncated destination file. A pre-existing
    ``config.yaml`` symlink is replaced by a real file — durability of the write
    is favored over following the link, which a sandbox config never
    relies on.

    The payload travels as base64-encoded JSON substituted into a fixed
    Python script, and the whole script is ``shlex.quote``-wrapped —
    operator-supplied YAML content (quotes, ``$``, newlines) never
    reaches shell or Python quoting.

    :param host_config: The validated ``sandbox.host_config`` mapping
        (see :func:`omnigent.server.managed_hosts.parse_sandbox_config`),
        or ``{}`` to only remove previously injected entries.
    :returns: A ``python3 -c '<script>'`` shell command, safe to pass to
        :meth:`SandboxLauncher.run` or embed in a larger shell script.
    """
    payload = base64.b64encode(json.dumps(host_config).encode()).decode()
    script = _HOST_CONFIG_WRITE_SCRIPT.replace("__PAYLOAD__", repr(payload))
    return f"python3 -c {shlex.quote(script)}"


class SandboxCapabilityError(click.ClickException, _sandbox_types.SandboxError):
    """
    Raised when a launcher does not support an optional primitive.

    The only optional primitive today is
    :meth:`SandboxLauncher.forward_local_port` — providers without a
    local-to-sandbox forwarding path (e.g. Modal) raise this, and
    callers surface the message to the user. The OAuth flow's copy
    names the ``--no-auth`` escape hatch; a preview caller surfacing
    this error should use its own wording instead.
    """


class SandboxGoneError(click.ClickException, _sandbox_types.SandboxError):
    """Raised when a sandbox generation definitively no longer exists.

    Resumable providers use this only for a definitive absence, never for a
    timeout, connectivity failure, or unknown state. The managed-host wake path
    catches it and provisions a fresh sandbox generation instead.
    """


class OwnerCredentialMissingError(click.ClickException, _sandbox_types.SandboxError):
    """Raised when an owner-identity launcher has no credential for the host's owner.

    An owner-identity launcher (:attr:`SandboxHostLauncher.owner_credential_provider`)
    acts on the provider *as the user who owns the host*, never as the server.
    When that user has not connected the provider (or the server has no
    connection flow for it), the launcher refuses with this error rather than
    falling back to a shared server identity. The message tells the user what
    to connect.
    """


@dataclass
class RemoteCommandResult:
    """
    Outcome of a command run inside a sandbox via
    :meth:`SandboxLauncher.run`.

    :param returncode: The remote command's exit code, e.g. ``0``.
    :param stdout: Captured standard output. Providers that merge the
        two streams put the combined output here.
    :param stderr: Captured standard error; empty for providers that
        merge streams into ``stdout``.
    """

    returncode: int
    stdout: str
    stderr: str


# Exit code of the in-sandbox clone-credential step when the server confirms the
# owner has not linked GitHub, so the image's own git credentials stay in place.
# Kubernetes workspace prep uses the same code for the same case.
_CLONE_CREDENTIALS_NOT_LINKED_EXIT: int = 10

_GITHUB_HELPER_KEY: str = "credential.https://github.com.helper"


@dataclass(frozen=True)
class CloneCredentials:
    """
    What the in-sandbox clone step needs to fetch the owner's GitHub token.

    :param server_url: The Omnigent server the sandbox reaches, e.g.
        ``"https://omnigent.example.com"``.
    :param host_id: The managed host's id, e.g. ``"host-1"``.
    :param token: The host launch token; it authorizes the credential fetch.
    :raises ValueError: When any field is empty.
    """

    server_url: str
    host_id: str
    token: str = field(repr=False)

    def __post_init__(self) -> None:
        """Reject empty fields: each one is required to fetch the credential."""
        empty = [name for name in ("server_url", "host_id", "token") if not getattr(self, name)]
        if empty:
            raise ValueError(f"CloneCredentials fields must be non-empty: {', '.join(empty)}")


def render_clone_credentials_command(server_url: str, host_id: str) -> str:
    """
    Build the in-sandbox command that wires git's per-user GitHub broker.

    It runs :func:`omnigent.git_credential_github.configure_clone_credentials`
    and checks the result the way Kubernetes workspace prep does:

    - exit ``0``: the broker is git's only github.com helper;
    - exit :data:`_CLONE_CREDENTIALS_NOT_LINKED_EXIT`: the server confirmed
      the owner has not linked GitHub, and nothing was changed;
    - exit ``1`` with a reason on stderr: the launch token is missing, or git
      did not record the helper (e.g. an unwritable ``~/.gitconfig``).

    ``-I`` keeps the sandbox's cwd and ``PYTHONPATH`` off the import path. The
    caller supplies the launch token as
    :data:`~omnigent.host.identity.HOST_TOKEN_ENV_VAR` in the environment.

    :param server_url: The Omnigent server the sandbox reaches.
    :param host_id: The managed host's id.
    :returns: A shell command, safe to pass to :meth:`SandboxExecTransport.run`.
    """
    script = "\n".join(
        [
            "import os, subprocess, sys",
            "from omnigent.git_credential_github import configure_clone_credentials",
            # Without a token the library reports "not linked"; that must not
            # fall back to the image's shared credentials.
            f"if not (os.environ.get({HOST_TOKEN_ENV_VAR!r}) or '').strip():",
            "    sys.exit('the launch token is missing from the environment')",
            f"if not configure_clone_credentials({server_url!r}, {host_id!r}):",
            f"    sys.exit({_CLONE_CREDENTIALS_NOT_LINKED_EXIT})",
            # The library's git writes are best-effort, so read the chain back:
            # an inherited-helper reset ("") followed by the broker, nothing else.
            "helpers = subprocess.run(",
            f"    ['git', 'config', '--global', '--get-all', {_GITHUB_HELPER_KEY!r}],",
            "    capture_output=True, text=True,",
            ").stdout.splitlines()",
            "broker = 'omnigent.git_credential_github'",
            "if len(helpers) != 2 or helpers[0] or broker not in helpers[1]:",
            "    sys.exit('git did not record the GitHub credential helper')",
        ]
    )
    return f"python3 -Ic {shlex.quote(script)}"


class RemoteProcess(ABC):
    """
    A streaming remote process spawned by
    :meth:`SandboxLauncher.stream_exec`.

    Callers interleave reads of :attr:`lines` with control calls — the
    OAuth flow reads lines until it finds the verification URL, opens a
    port forward, then keeps reading the same stream until the process
    exits.
    """

    @property
    @abstractmethod
    def lines(self) -> Iterator[str]:
        """
        Line iterator over the process's combined stdout/stderr.

        Repeated accesses MUST return the same underlying iterator so a
        caller can consume a few lines, do other work, and resume the
        stream where it left off.

        :returns: Iterator yielding output lines (trailing newlines
            included, matching ``subprocess.Popen`` text-mode streams).
        """

    @abstractmethod
    def wait(self) -> int:
        """
        Block until the process exits.

        :returns: The process's exit code, e.g. ``0``.
        """

    @abstractmethod
    def close(self) -> None:
        """
        Terminate the process if it is still running and reap it.

        Idempotent: safe to call after :meth:`wait` returned or after a
        prior ``close``.
        """


class SandboxLifecycle(ABC):
    """
    Lifecycle + capability primitives for one sandbox provider.

    Every provider — exec-model or entrypoint-as-host — implements this
    base. It carries the provider identity, capability flags, and the
    provisioning / teardown / resume lifecycle. Transport (``run``, ``put``,
    …) lives on :class:`SandboxExecTransport`; the default host launch lives
    on :class:`ExecModelHostLauncher`.
    """

    # Short provider name used in CLI ``--provider`` choices and error
    # messages, e.g. ``"lakebox"``.
    provider: ClassVar[str]

    # Package index URL exported as ``UV_INDEX_URL`` for the local wheel
    # build, or ``None`` to use ambient uv configuration. Providers tied
    # to networks where public PyPI is unreachable (for example, Lakebox on a
    # restricted network) override this.
    wheel_build_index_url: ClassVar[str | None] = None

    # Legacy class vars — kept for backward compat while providers migrate
    # to explicit ``capabilities`` objects. New providers should override
    # the ``capabilities`` property directly instead of setting these.
    supports_local_port_forward: ClassVar[bool] = False
    supports_cli_bootstrap: ClassVar[bool] = True
    can_resume: ClassVar[bool] = False
    supports_managed_launch: ClassVar[bool] = True

    @property
    def capabilities(self) -> _sandbox_types.SandboxCapabilities:
        """
        Feature flags this provider declares.

        The returned object is derived from the provider's class vars and
        from which optional transport methods it has overridden. It is a
        transition shim: providers override this property with an explicit
        :class:`~omnigent.onboarding.sandboxes.types.SandboxCapabilities`
        object directly.
        """
        return _sandbox_types.SandboxCapabilities(
            cli_bootstrap=self.supports_cli_bootstrap,
            managed_launch=self.supports_managed_launch,
            local_port_forward=self.supports_local_port_forward,
            resume_stopped=self.can_resume,
            programmatic_terminate=self._is_capability_overridden("terminate"),
            file_copy=self._is_capability_overridden("put"),
            streaming_exec=self._is_capability_overridden("stream_exec"),
            foreground_exec=self._is_capability_overridden("exec_foreground"),
            git_clone_options=(
                getattr(type(self), "start_host", None) is ExecModelHostLauncher.start_host
                and getattr(type(self), "materialize_workspace", None)
                is ExecModelHostLauncher.materialize_workspace
            ),
        )

    def _is_capability_overridden(self, name: str) -> bool:
        """
        Return whether this provider overrides the named optional method.

        Used while the refactor is in transition so the capability object
        can reflect overridden methods without provider authors touching it.
        """
        self_method = getattr(type(self), name, None)
        if self_method is None:
            return False
        base_method = getattr(ExecModelHostLauncher, name, None)
        if base_method is None:
            return False
        return self_method is not base_method

    # Provider ID learned during start; managed launch persists it over the reserved ID.
    started_sandbox_id: str | None = None

    @abstractmethod
    def prepare(self) -> None:
        """
        Run local preflight: install/verify provider tooling and
        credentials on the machine invoking the CLI.

        Idempotent — called at the start of every bootstrap.

        :raises click.ClickException: When required local tooling or
            credentials are missing and cannot be installed.
        """

    @abstractmethod
    def provision(self, name: str) -> str:
        """
        Create a new sandbox and return its id.

        Exec-model providers create the box here. Entrypoint-as-host providers
        (whose sandbox boots running the host) may instead just RESERVE the id
        and defer materialization to :meth:`start_host` — which lets the server
        register the launch token against the id before the box exists, closing
        the host dial-back race by construction.

        :param name: Human-readable label for the sandbox, e.g.
            ``"omnigent-host"``.
        :returns: The provider-assigned (or reserved) sandbox id, e.g.
            ``"lovable-wattlebird-1530"``.
        :raises click.ClickException: If provisioning fails.
        """

    def attach(self, sandbox_id: str) -> None:
        """
        Validate / refresh access to an existing sandbox so subsequent
        primitives can resolve it.

        CLI-bootstrap capability — the server's managed-host flow never
        attaches to pre-existing sandboxes, so launchers that exist
        only for managed launches (e.g. a deployment-injected custom
        launcher) need not override the raising default.

        :param sandbox_id: The sandbox to attach to, e.g.
            ``"lovable-wattlebird-1530"``.
        :raises SandboxCapabilityError: When the provider does not
            support attaching.
        :raises click.ClickException: If the sandbox cannot be resolved.
        """
        raise self._capability_error("attach to an existing sandbox")

    def prepare_connect(self, sandbox_id: str) -> None:
        """
        Make an existing sandbox ready for ``connect``'s remote commands.

        ``connect`` calls this before it edits the host name or starts
        ``omnigent host``. Providers whose sandboxes stop on their own start
        them here; the default does nothing.

        :param sandbox_id: The sandbox ``connect`` targets.
        :raises click.ClickException: If the sandbox cannot be made ready.
        """
        del sandbox_id

    def keep_alive(self, sandbox_id: str) -> bool | None:
        """
        Keep the sandbox from being reclaimed while it is still in use,
        so long agent runs don't lose their host. Soft-fail:
        implementations should warn rather than raise when the provider
        rejects the setting. Return ``False`` when an extension was attempted
        but could not be confirmed (a soft failure the provider already logged),
        so the managed keepalive loop can skip its success line; ``None`` or
        ``True`` otherwise.

        Called BOTH once after a CLI bootstrap provision AND periodically
        by the managed path while the sandbox's runner does work, and for the
        runner idle timeout after (:mod:`omnigent.server.managed_host_keepalive`),
        so an implementation must be idempotent and cheap enough to repeat.
        Either shape
        satisfies it: "configure once to maximize lifetime" (disable idle
        autostop, restate a cap) or "push a deadline forward" (refresh an
        absolute expiry). Managed-only launchers that cannot extend a
        sandbox keep the raising default and are skipped.

        :param sandbox_id: The sandbox to configure.
        :raises SandboxCapabilityError: When the provider does not
            support keep-alive configuration.
        """
        raise self._capability_error("configure keep-alive")

    def forward_capability_error(self) -> SandboxCapabilityError:
        """
        Build the error explaining that this provider cannot forward a
        local port into the sandbox (and therefore cannot run flows
        that need a local port bridged in, such as the in-sandbox App
        OAuth flow or a browser preview of a sandbox-local service).

        Single source for the message: raised both by the default
        :meth:`forward_local_port` and by the bootstrap's fail-fast
        check on :attr:`supports_local_port_forward`.

        :returns: The capability error, naming the ``--no-auth`` escape
            hatch.
        """
        return SandboxCapabilityError(
            f"The '{self.provider}' provider cannot forward a local port into the "
            "sandbox, which the in-sandbox Databricks App auth flow requires — "
            "use this provider with servers that don't need App auth."
        )

    def forward_local_port(self, sandbox_id: str, port: int) -> AbstractContextManager[None]:
        """
        Forward ``localhost:<port>`` on the local machine into the
        sandbox (``ssh -L`` semantics), yielding once the local port is
        bound and tearing the forward down on exit.

        Not limited to the OAuth callback: any sandbox loopback port
        can be bridged, e.g. a dev server for browser preview.

        Optional capability: the default implementation raises
        :class:`SandboxCapabilityError`. Providers with an inbound
        forwarding path (Lakebox over SSH) override it AND set
        :attr:`supports_local_port_forward` to ``True``.

        :param sandbox_id: Target sandbox.
        :param port: Local + remote loopback port to bridge, e.g.
            ``8022``.
        :returns: Context manager holding the forward open.
        :raises SandboxCapabilityError: When the provider has no
            local-to-sandbox forwarding path.
        """
        raise self.forward_capability_error()

    def terminate(self, sandbox_id: str) -> None:
        """
        Terminate a sandbox, releasing its compute.

        Optional capability: the default implementation raises
        :class:`SandboxCapabilityError` — providers whose SDK exposes
        programmatic termination override it. Used by the server's
        managed-host cleanup when a managed session is deleted. Implementations
        must treat an already-absent sandbox as success so cleanup can retry
        safely after a crash or database failure.

        :param sandbox_id: The sandbox to terminate, e.g.
            ``"sb-a1b2c3"``.
        :raises SandboxCapabilityError: When the provider has no
            programmatic termination path — delete the sandbox with
            the provider's own tooling instead.
        """
        raise SandboxCapabilityError(
            f"The '{self.provider}' provider does not support programmatic "
            "sandbox termination — delete the sandbox with the provider's "
            "own tooling."
        )

    def stop(self, sandbox_id: str) -> None:
        """
        Stop a sandbox's compute without deleting it, so :meth:`resume` can
        restart the SAME sandbox with its filesystem intact.

        Optional capability: the default implementation raises
        :class:`SandboxCapabilityError`. Providers that implement
        :meth:`resume` may override it to park an idle sandbox at
        storage-only cost. Implementations must treat an already stopped
        or archived sandbox as success.

        :param sandbox_id: The sandbox to stop, e.g. ``"sb-a1b2c3"``.
        :raises SandboxCapabilityError: When the provider cannot stop a
            sandbox without deleting it.
        :raises SandboxGoneError: When the sandbox generation definitively no
            longer exists.
        :raises click.ClickException: If the stop fails.
        """
        raise self._capability_error("stop a sandbox without deleting it")

    def stop_when_archived(self, *, owner: str, configured: bool) -> bool:
        """
        Whether to :meth:`stop` a managed sandbox whose session was archived.

        Asked only for a sandbox this provider can resume. If this returns
        ``True``, the server then checks that no other session uses the sandbox
        before it stops it. The default follows the provider's
        ``stop_on_archive`` server setting. Override it to decide per owner at
        archive time, for example from a feature flag, so a rollout or rollback
        needs no server restart. Runs in a worker thread, after the archive
        request has returned. An exception leaves the sandbox running.

        :param owner: The host owner (the session creator), e.g.
            ``"alice@example.com"``.
        :param configured: The provider's ``stop_on_archive`` setting.
        :returns: ``True`` to stop the sandbox.
        """
        return configured

    def resume(self, sandbox_id: str) -> None:
        """
        Resume a stopped sandbox in place, reattaching its persistent
        volume, so a dormant managed host can be revived under the SAME
        sandbox id.

        Optional capability: the default implementation raises
        :class:`SandboxCapabilityError`. Providers whose backend has a
        stop/resume lifecycle with a persistent volume override it AND set
        :attr:`can_resume` to ``True``. Used by the server's managed-host
        wake path; the host process itself is restarted separately (resume
        only brings the compute + volume back).

        :param sandbox_id: The stopped sandbox to resume, e.g.
            ``"sb-a1b2c3"``.
        :raises SandboxCapabilityError: When the provider cannot resume a
            stopped sandbox (ephemeral sandboxes / no persistent volume).
        :raises SandboxGoneError: When the sandbox generation definitively no
            longer exists.
        :raises click.ClickException: If the resume fails.
        """
        raise self._capability_error("resume a stopped sandbox")

    def reports_status(self, sandbox_id: str) -> bool:
        """Whether this sandbox has a status hook; override for mixed handle types."""
        return type(self).is_running is not SandboxLifecycle.is_running

    def is_running(self, sandbox_id: str) -> bool | None:
        """
        Return whether the provider reports this sandbox as running.

        When :meth:`reports_status` is false for this sandbox, automatic host
        wakes retain their existing resume behavior.
        For resumes that restart the host process, coordination defers automatic
        recovery when a supported lookup returns ``None`` or raises. ``True``
        leaves the sandbox running, and ``False`` permits a restart. Automatic
        wakes therefore do not repair a dead host process inside a running sandbox. Explicit repair
        and host-preserving resumes retain their existing behavior.

        :param sandbox_id: The sandbox to inspect, e.g. ``"sb-a1b2c3"``.
        :returns: ``True`` when running, ``False`` when not running, or ``None``
            when the provider status is unknown.
        """
        del sandbox_id
        return None

    def _capability_error(self, action: str) -> SandboxCapabilityError:
        """
        Build the error for an optional primitive this provider lacks.

        :param action: Human phrase for the unsupported primitive,
            e.g. ``"ship files into the sandbox"``.
        :returns: The capability error to raise.
        """
        return SandboxCapabilityError(
            f"The '{self.provider}' provider does not support the ability to {action}."
        )


def supervise_host_command(command: str) -> str:
    """
    Wrap a host launch in a restart loop so a crash does not strand the sandbox.

    The sandbox container outlives the host process: PID 1 is a placeholder
    (``sleep infinity``) or the provider's own init, so a dead host leaves a
    healthy, still-billing sandbox with nothing running in it. The only recovery
    is the server re-provisioning a fresh sandbox on the next message, which
    discards the workspace — restarting in place keeps the clone and the
    installed dependencies.

    The loop stands down on a clean exit, on
    :data:`~omnigent.host.HOST_FATAL_EXIT_CODE` (a credential / version failure
    that can never succeed), and on SIGTERM (a deliberate stop). Anything else
    is a crash, retried with a doubling delay. A signal-kill of the host alone
    (SIGKILL → 137) counts as a crash on purpose: that is what an OOM kill looks
    like, and restarting is the wanted response.

    A path that means to STOP the host must therefore signal the supervisor too,
    not just the host — otherwise the loop faithfully restarts it. Both in-sandbox
    stop paths already do: ``foreground_kill_command`` signals the process the
    pidfile recorded (the supervisor, which is what ``exec``s under it), and
    islo's preserved-daemon stop matches ``"omnigent host"`` against full argv,
    which the supervisor's own ``sh -c <script>`` argv contains.

    The attempt counter in the restart log makes a persistently-crashing host
    observable — the loop never gives up, so a wedged box would otherwise be
    silent apart from indistinguishable repeats.

    :param command: The host launch, e.g. ``"OMNIGENT_HOST_TOKEN=… omnigent
        host --server https://…"``. Env prefixes are re-applied per attempt.
    :returns: A POSIX ``sh`` script ending in ``done``, so callers can append
        redirections to it directly.
    """
    stop_codes = f"0|{HOST_FATAL_EXIT_CODE}|{HOST_SIGTERM_EXIT_CODE}"
    return (
        "delay=1\n"
        "attempt=0\n"
        "while :; do\n"
        f"  {command}\n"
        "  rc=$?\n"
        f'  case "$rc" in {stop_codes}) exit "$rc";; esac\n'
        "  attempt=$((attempt + 1))\n"
        '  echo "omnigent host exited ($rc); attempt $attempt; '
        'restarting in ${delay}s" >&2\n'
        '  sleep "$delay"\n'
        f'  delay=$((delay * 2)); [ "$delay" -gt {_RESTART_MAX_DELAY_S} ] '
        f"&& delay={_RESTART_MAX_DELAY_S}\n"
        "done"
    )


class SandboxExecTransport(SandboxLifecycle):
    """
    Exec-transport primitives for providers that exec into a running sandbox.

    Providers whose sandbox is a bare box the server execs into (Modal,
    Daytona, E2B, …) inherit this via :class:`ExecModelHostLauncher`.
    Entrypoint-as-host providers (e.g. Kubernetes, whose Pod boots running the
    host) inherit :class:`SandboxHostLauncher` instead and need NOT implement
    any of these methods.
    """

    @abstractmethod
    def run(self, sandbox_id: str, command: str, *, check: bool = True) -> RemoteCommandResult:
        """
        Run a shell command inside the sandbox and capture its output.

        :param sandbox_id: Target sandbox.
        :param command: Shell command to execute remotely, e.g.
            ``"pip install --user /tmp/pkg.whl"``. Quote paths yourself
            if they must survive the remote shell.
        :param check: When ``True``, raise on non-zero exit.
        :returns: The completed command's exit code and output.
        :raises click.ClickException: If *check* is ``True`` and the
            command exits non-zero.
        """

    def run_background(
        self, sandbox_id: str, command: str, *, log_path: str = HOST_STDOUT_LOG_PATH
    ) -> RemoteCommandResult:
        """
        Start *command* under a supervisor as a detached background process.

        The command is wrapped in :func:`supervise_host_command` (restart on
        crash) and then in ``setsid nohup sh -c '…' & echo launched`` so it
        survives the exec session ending. The ``sh -c`` wrapper is load-bearing:
        callers pass env-prefixed commands (e.g. ``"ENV=val omnigent host …"``),
        and ``nohup`` does NOT honor shell ``VAR=val`` assignment syntax —
        ``nohup ENV=val cmd`` makes nohup try to exec a program literally named
        ``ENV=val`` ("No such file or directory"). Re-parsing the command under
        ``sh -c`` lets the inner shell apply the assignments before running the
        program. Providers where backgrounded processes are reaped on exec
        return (e.g. OpenShell) override this to hold the exec stream open
        instead — they supervise too, just without the detach.

        :param sandbox_id: Target sandbox.
        :param command: Shell command to background, e.g.
            ``"ENV=val omnigent host --server https://…"``.
        :param log_path: Where stdout/stderr of the supervisor and every host
            attempt are redirected inside the sandbox.
        :returns: A synthetic result with ``stdout="launched\\n"`` on success.
        :raises click.ClickException: If the launch command fails.
        """
        return self.run(
            sandbox_id,
            f"setsid nohup sh -c {shlex.quote(supervise_host_command(command))} "
            f">> {log_path} 2>&1 < /dev/null & echo launched",
        )

    def put(self, sandbox_id: str, local_path: Path, remote_path: str) -> None:
        """
        Copy a local file into the sandbox.

        CLI-bootstrap capability (wheel shipping) — managed-only
        launchers need not override the raising default.

        :param sandbox_id: Target sandbox.
        :param local_path: Path on the local machine to read from.
        :param remote_path: Destination path on the sandbox, e.g.
            ``"/tmp/oa-wheels.tgz"``.
        :raises SandboxCapabilityError: When the provider does not
            support file shipping.
        :raises click.ClickException: If the transfer fails.
        """
        raise self._capability_error("ship files into the sandbox")

    def stream_exec(self, sandbox_id: str, command: str, *, pty: bool = False) -> RemoteProcess:
        """
        Spawn a command in the sandbox and stream its output line by
        line.

        CLI-bootstrap capability (the in-sandbox OAuth login) —
        managed-only launchers need not override the raising default.

        :param sandbox_id: Target sandbox.
        :param command: Shell command to execute remotely, e.g.
            ``"databricks auth login --host https://… --profile oss"``.
        :param pty: When ``True``, allocate a remote PTY. Required for
            CLIs that suppress output when not attached to a terminal.
        :returns: A handle streaming the process's combined output.
        :raises SandboxCapabilityError: When the provider does not
            support streaming execs.
        """
        raise self._capability_error("stream a remote process")

    def exec_foreground(self, sandbox_id: str, command: str) -> int:
        """
        Run a command in the sandbox with stdio inherited from the
        current terminal, blocking until it exits (Ctrl-C detaches and
        tears the remote process down).

        Used to hold ``omnigent host`` open while the sandbox is
        registered with the App. CLI-bootstrap capability —
        managed-only launchers need not override the raising default.

        :param sandbox_id: Target sandbox.
        :param command: Shell command to execute remotely, e.g.
            ``"omnigent host --server https://… --profile oss"``.
        :returns: The remote command's exit code.
        :raises SandboxCapabilityError: When the provider does not
            support foreground execs.
        """
        raise self._capability_error("run a foreground process")

    def wheel_install_command(self, remote_tgz_path: str) -> str:
        """
        Build the remote shell command that unpacks the shipped wheel
        tarball and pip-installs the wheels.

        Provider-specific because the right pip flags depend on the
        sandbox image (e.g. the Lakebox image bakes omnigent and its
        deps, requiring ``--force-reinstall --no-deps``).
        CLI-bootstrap capability — managed-only launchers run from
        pre-baked images and need not override the raising default.

        :param remote_tgz_path: Where :func:`~omnigent.onboarding.
            sandboxes.bootstrap.ship_wheels` placed the tarball, e.g.
            ``"/tmp/oa-wheels.tgz"``.
        :returns: A shell command string for :meth:`run`.
        :raises SandboxCapabilityError: When the provider does not
            support wheel installs.
        """
        raise self._capability_error("install shipped wheels")


class SandboxHostLauncher(SandboxLifecycle):
    """
    Lifecycle + host-launch contract for a sandbox provider.

    Every managed-host provider — exec-model or entrypoint-as-host — implements
    this. :meth:`start_host` is abstract here; the exec-model default lives on
    :class:`ExecModelHostLauncher`. Entrypoint-as-host providers (e.g.
    Kubernetes) and provider-native host launchers (e.g. Gensee) inherit this
    class directly and override :meth:`start_host` without needing any exec
    transport.
    """

    manages_profiles: ClassVar[bool] = False
    """Own profile discovery, permissions, and configuration; mirror in registry metadata."""

    supports_sandbox_profile_lookup: ClassVar[bool] = False
    """Whether sandbox-scoped discovery returns the durable assigned revision."""

    automation_notice: ClassVar[str | None] = None
    """User-safe note on what this provider's unattended runs need from their owner.

    ``/v1/info`` reports it in ``sandbox_provider_automation_notices``, and the
    automation form shows it while a new sandbox is the run target, e.g. for a
    credential that must stay fresh on the owner's machine. ``None`` shows nothing.
    """

    def list_profiles(self, context: SandboxProfileContext) -> list[ProviderSandboxProfile] | None:
        """Return only profiles currently authorized for the trusted caller context.

        Use bounded provider I/O, including explicit network timeouts. This
        synchronous hook must not provision resources or perform launch preflight.
        Return public metadata only; keep configuration and access rules private.
        For sandbox-scoped lookup only, None confirms an authorized legacy sandbox
        has no profile. Denied access must raise SandboxProfileAccessDenied.
        """
        raise self._capability_error("list provider-managed sandbox profiles")

    def select_profile(
        self, context: SandboxProfileContext, profile: ProviderSandboxProfile
    ) -> None:
        """Re-authorize an exact revision and configure this launcher for its use.

        Re-read current access and settings using bounded provider I/O. Raise
        SandboxProfileAccessDenied for revoked access or SandboxProfileChanged
        if the requested revision is unavailable; never silently use a newer one.
        Configure this instance before prepare_for_launch, prepare, provision,
        or resume. Do not provision resources or perform launch preflight here.
        A previous list_profiles result is not proof of current authorization.
        """
        raise self._capability_error("select provider-managed sandbox profiles")

    def prepare_for_launch(self, *, agent_name: str | None = None) -> None:
        """Set request context before provider preparation, allocation, or resume.

        Providers with pre-created resources can use the resolved agent name
        to select and validate compatible infrastructure before allocation.
        """

    def reaper_identity(self, workspace_id: int) -> AbstractContextManager[None]:
        """Bind credentials needed for background cleanup in one workspace."""
        return nullcontext()

    @property
    def owner_credential_provider(self) -> str | None:
        """
        Per-user connection provider this launcher acts as, or ``None``.

        ``None`` (the default) means the launcher uses one deployment-wide
        identity. A name such as ``"databricks"`` means every provider call is
        made *as the host's owner* with the credential that user connected
        under that provider; the server then binds a resolver with
        :meth:`bind_owner_credential` before using the launcher.
        """
        return None

    def bind_owner_credential(self, resolve: Callable[[], Mapping[str, object] | None]) -> None:
        """
        Bind the resolver for the host owner's credential.

        Called once per launcher, right after the factory builds it, only when
        :attr:`owner_credential_provider` is set. *resolve* returns the
        owner's current credential payload (``{"token": ..., ...}``), refreshed
        server-side, or ``None`` when the owner has not connected; it may block
        (store read, token refresh) and is only called from worker threads.

        :param resolve: Zero-argument resolver for this host's owner.
        """
        del resolve

    def host_online_failure_hint(self, sandbox_id: str) -> str | None:
        """Suggest recovery when a provisioned sandbox's host has not registered in time.

        Called off the event loop when a scheduled launch times out, before its
        cancellation and teardown, and again each time a message waiting on a
        launch or wake times out while the launch continues. Prefer cached
        observations; bound any I/O because a caller timeout cannot stop a
        worker thread. Return user-safe guidance, never credentials, and keep
        unconfirmed causes conditional. ``None`` preserves the generic error.

        :param sandbox_id: The provisioned sandbox that has not registered.
        :returns: Recovery instructions, or ``None`` when none are available.
        """
        del sandbox_id
        return None

    def capture_logs(self, sandbox_id: str) -> str | None:
        """
        Read the tails of the in-sandbox host and runner logs.

        Called just before the server terminates a sandbox whose teardown
        asked for diagnostics, since termination destroys those logs.
        Implementations should bound the read and may raise; the caller
        treats any failure as "no logs".

        :param sandbox_id: The sandbox about to be terminated.
        :returns: The captured text, or ``None`` when the provider cannot
            read files inside its sandboxes (the default).
        """
        del sandbox_id
        return None

    def bind_owner(self, owner: str) -> None:
        """
        Bind the session owner this launcher instance acts for.

        Called by the server right after it builds a launcher for a host's
        owner, before any other method. Providers that act on the owner's
        behalf (for example, passing it to an external API for authorization
        or attribution) override it; the default ignores the owner.

        :param owner: The host's user id, e.g. ``alice@example.com``.
        """
        del owner

    @abstractmethod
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
        Start ``omnigent host`` in the sandbox and return the workspace path.

        :param sandbox_id: The sandbox from :meth:`provision`.
        :param token: The raw launch token the host authenticates with.
        :param host_id: Host identity, e.g. ``"host_a1b2c3d4..."``, minted by the
            server or chosen by a managed create's ``host_id``. The host must
            register under exactly this id: *token* resolves only for it, and the
            session's caller may already route by it.
        :param host_name: Server-chosen host display name, e.g.
            ``"managed-a1b2c3d4"``.
        :param server_url: URL of this server the host dials back to.
        :param repos: Repositories to clone into ``<workspace>/<repo_name>``
            (empty for an empty workspace). The returned path is the single
            clone directory when exactly one repo is cloned, else the
            workspace root that parents them all.
        :param host_config: Deployment-supplied ``~/.omnigent/config.yaml``
            content installed into the sandbox's config BEFORE the host starts.
        :param on_stage: Progress observer invoked with ``"cloning"`` and
            ``"starting"``.
        :returns: The absolute in-sandbox workspace path — the working
            directory the host starts the agent in.
        """


_PREPARE_WORKSPACE_COMMAND: str = (
    '[ -z "$HOME" ] || mkdir -p "$HOME/workspace" && printf %s "$HOME"'
)


class ExecModelHostLauncher(SandboxHostLauncher, SandboxExecTransport):
    """
    Default exec-model host launcher for providers that exec into a running
    sandbox (Modal, Daytona, E2B, Islo, OpenShell, Boxlite, …).

    Provides the default :meth:`start_host`, :meth:`run_background`, and
    :meth:`materialize_workspace` that compose :meth:`run` into the full
    managed-host bootstrap. A provider that only needs to change how the
    repository is obtained overrides :meth:`materialize_workspace` alone.

    Entrypoint-as-host and provider-native host launchers inherit
    :class:`SandboxHostLauncher` directly and do NOT need ``run()`` or any
    exec transport.
    """

    def capture_logs(self, sandbox_id: str) -> str | None:
        """
        Tail the host stdout log and the newest host and runner process logs.

        Each log is cut to its last :data:`_LOG_TAIL_LINES` lines, then to its
        last :data:`_LOG_TAIL_MAX_BYTES` bytes, keeping the end where the
        final error usually is.

        :param sandbox_id: The sandbox about to be terminated.
        :returns: One section per log, each headed ``## <path>``, or
            ``None`` when no log exists.
        """
        tail = f'tail -n {_LOG_TAIL_LINES} "$f" | tail -c {_LOG_TAIL_MAX_BYTES}'
        logs_root = '"${OMNIGENT_DATA_DIR:-$HOME/.omnigent}/logs"'
        sections = [f"f={shlex.quote(HOST_STDOUT_LOG_PATH)}"] + [
            f"f=$(ls -t {logs_root}/{destination}/*.log 2>/dev/null | head -n 1)"
            for destination in _CAPTURED_PROCESS_LOG_DESTINATIONS
        ]
        command = "; ".join(
            f'{section}; [ -f "$f" ] && {{ printf "\\n## %s\\n" "$f"; {tail}; }}'
            for section in sections
        )
        output = self.run(sandbox_id, command, check=False).stdout.strip()
        return output or None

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
        Start ``omnigent host`` in the sandbox and return the workspace path.

        The default is the EXEC model: resolve ``$HOME`` and create
        ``<HOME>/workspace`` (one command), clone each requested repo into it (via
        :meth:`materialize_workspace`), merge any *host_config* into
        ``~/.omnigent/config.yaml``, and start the host detached
        (``setsid``-backgrounded, identity + token in the process
        environment) — all driven through :meth:`run` / :meth:`run_background`.

        The working directory is the single clone directory when exactly one
        repo is cloned, else the workspace root parenting them all (or an empty
        workspace when none are requested). Clones run sequentially here; the
        entrypoint-as-host launchers (Kubernetes) clone in parallel.

        :returns: The absolute in-sandbox workspace path.
        """
        workspace = self.prepare_workspace(
            sandbox_id,
            repos=repos,
            on_stage=on_stage,
            clone_credentials=CloneCredentials(server_url, host_id, token) if repos else None,
        )
        if on_stage is not None:
            on_stage("starting")
        if host_config is not None or self.capabilities.resume_stopped:
            self.run(sandbox_id, render_host_config_write_command(host_config or {}))
        env_prefix = " ".join(
            f"{key}={shlex.quote(value)}"
            for key, value in (
                (HOST_TOKEN_ENV_VAR, token),
                (HOST_ID_ENV_VAR, host_id),
                (HOST_NAME_ENV_VAR, host_name),
            )
        )
        try:
            self.run_background(
                sandbox_id,
                f"{env_prefix} omnigent host --server {shlex.quote(server_url)}",
            )
        except click.ClickException as exc:
            # Provider errors echo the failed command, and this one carries the token.
            # Redact in place so subclasses such as SandboxGoneError keep their type.
            exc.message = exc.message.replace(token, "[redacted]")  # type: ignore[read-only]
            exc.args = (exc.message,)
            raise exc from None
        return workspace

    def prepare_workspace(
        self,
        sandbox_id: str,
        *,
        repos: Sequence[RepoWorkspace] = (),
        on_stage: Callable[[str], None] | None = None,
        clone_credentials: CloneCredentials | None = None,
    ) -> str:
        """
        Create ``<HOME>/workspace``, clone *repos* into it, and return the agent cwd.

        The cwd is the single clone directory when exactly one repo is cloned,
        else the workspace root parenting them all.

        The clones run before ``omnigent host`` starts, so the host has not yet
        installed git's per-user GitHub broker. With *clone_credentials*, the
        broker is wired first (see :meth:`_wire_clone_credentials`) so a linked
        owner's private repo clones as them. Without repos there is nothing to
        authenticate, and the step is skipped.
        """
        if any(repo.git_clone != _sandbox_types.GitCloneOptions() for repo in repos):
            if not self.capabilities.git_clone_options:
                raise click.ClickException(
                    f"sandbox provider '{self.provider}' does not support "
                    "sandbox.git_clone options"
                )
        # One round trip resolves $HOME and creates the workspace; an empty
        # $HOME creates nothing and is reported below.
        home = self.run(sandbox_id, _PREPARE_WORKSPACE_COMMAND).stdout.strip()
        if not home:
            raise click.ClickException(
                f"could not resolve $HOME inside sandbox '{sandbox_id}' — "
                "the configured image must provide a usable shell environment"
            )
        workspace = f"{home}/workspace"
        if repos:
            if on_stage is not None:
                on_stage("cloning")
            if clone_credentials is not None:
                self._wire_clone_credentials(sandbox_id, clone_credentials)
            # Distinct URLs can derive the same repo_name (e.g. two orgs' "api");
            # disambiguate so they don't clone into one colliding directory.
            clone_dirs = []
            for repo, dirname in zip(repos, _sandbox_types.clone_dir_names(repos), strict=True):
                materialize = self.materialize_workspace
                # Preserve the old override signature when no policy was configured.
                if repo.git_clone != _sandbox_types.GitCloneOptions():
                    materialize = partial(materialize, git_clone=repo.git_clone)
                clone_dirs.append(
                    materialize(
                        sandbox_id,
                        workspace=workspace,
                        repo_url=repo.url,
                        repo_branch=repo.branch,
                        repo_name=dirname,
                    )
                )
            # One repo → drop the agent straight into it; several → the
            # workspace root that parents them all.
            workspace = clone_dirs[0] if len(clone_dirs) == 1 else workspace
        return workspace

    def _wire_clone_credentials(self, sandbox_id: str, credentials: CloneCredentials) -> None:
        """
        Install the owner's GitHub broker as git's github.com helper before cloning.

        Runs :func:`render_clone_credentials_command` in the sandbox. An owner
        the server confirms is not linked keeps the image's own helper (e.g. a
        shared ``$GIT_TOKEN``). A linked owner, or an inconclusive probe, gets
        the broker, written to ``~/.gitconfig`` with the launch token, as the
        host's own git setup writes it. In a managed sandbox (``IS_SANDBOX=1``)
        the host replaces or removes that helper when it starts.

        Any other failure aborts the launch, as it does in Kubernetes workspace
        prep: cloning anyway could clone a linked owner's private repo under the
        shared identity. The launch token is redacted from errors.

        :param sandbox_id: The sandbox about to clone.
        :param credentials: Server URL, host id and launch token.
        :raises click.ClickException: When the step fails for any reason other
            than the owner not having linked GitHub.
        """
        token = credentials.token
        try:
            result = self.run_clone_credentials_command(sandbox_id, credentials)
        except click.ClickException as exc:
            # Provider errors echo the failed command, and this one carries the token.
            exc.message = exc.message.replace(token, "[redacted]")  # type: ignore[read-only]
            exc.args = (exc.message,)
            raise exc from None
        if result.returncode == _CLONE_CREDENTIALS_NOT_LINKED_EXIT:
            _logger.info(
                "GitHub is not linked for the owner of sandbox %s; cloning with the "
                "image's git credentials",
                sandbox_id,
            )
            return
        if result.returncode != 0:
            output = (result.stderr or result.stdout).strip().replace(token, "[redacted]")
            message = (
                "could not set up GitHub credentials for the workspace clone "
                f"(exit {result.returncode})"
            )
            if output:
                message += f": {output.splitlines()[-1]}"
            raise click.ClickException(message)

    def run_clone_credentials_command(
        self, sandbox_id: str, credentials: CloneCredentials
    ) -> RemoteCommandResult:
        """
        Run :func:`render_clone_credentials_command` with the launch token in its env.

        The default prefixes the token as a shell assignment, as the host
        launch in :meth:`start_host` does. A provider whose exec API takes env
        vars out of band overrides this to keep the token out of argv.

        :param sandbox_id: The sandbox about to clone.
        :param credentials: Server URL, host id and launch token.
        :returns: The command's result; a non-zero exit does not raise.
        """
        command = render_clone_credentials_command(credentials.server_url, credentials.host_id)
        return self.run(
            sandbox_id,
            f"{HOST_TOKEN_ENV_VAR}={shlex.quote(credentials.token)} {command}",
            check=False,
        )

    def materialize_workspace(
        self,
        sandbox_id: str,
        *,
        workspace: str,
        repo_url: str,
        repo_branch: str | None,
        repo_name: str | None,
        on_stage: Callable[[str], None] | None = None,
        git_clone: _sandbox_types.GitCloneOptions = _sandbox_types.GitCloneOptions(),
    ) -> str:
        """
        Materialize the requested repository into the sandbox and return the
        working directory the host should start in.

        The default is ``git clone`` into ``<workspace>/<repo_name>``. Override
        to resolve a local checkout instead of cloning.
        """
        if on_stage is not None:
            on_stage("cloning")
        clone_dir = f"{workspace}/{repo_name}"
        command = shlex.join(
            ["git", "clone", *git_clone.clone_args(repo_branch), "--", repo_url, clone_dir]
        )
        try:
            self.run(
                sandbox_id,
                command,
            )
        except click.ClickException as exc:
            raise click.ClickException(
                f"failed to clone repository '{repo_url}'"
                f"{f' (branch {repo_branch!r})' if repo_branch else ''}: {exc.message}"
            ) from exc
        return clone_dir


# Backward-compat alias: existing providers inherit ``SandboxLauncher``, which
# is now ``ExecModelHostLauncher``. Kubernetes and future entrypoint-as-host
# providers inherit ``SandboxHostLauncher`` directly.
SandboxLauncher = ExecModelHostLauncher
