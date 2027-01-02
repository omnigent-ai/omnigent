"""OS environment abstraction and helper process transport."""

from __future__ import annotations

import asyncio
import atexit
import base64
import codecs
import contextlib
import errno
import functools
import json
import locale
import logging
import os
import select
import shutil
import stat
import subprocess
import sys
import tempfile
import threading
import time
from abc import ABC, abstractmethod
from collections.abc import Callable, Mapping, MutableMapping, Sequence
from concurrent.futures import ThreadPoolExecutor
from dataclasses import dataclass, replace
from pathlib import Path
from typing import TYPE_CHECKING, Any, TextIO, TypeAlias, TypedDict, cast
from urllib.parse import urlparse, urlunparse

from omnigent._platform import IS_WINDOWS, WINDOWS_ENV_PASSTHROUGH
from omnigent.runner.identity import (
    EXECUTION_SOURCE_ENV_VAR,
    OMNIGENT_SESSION_ENV_VAR,
    strip_runner_auth_secrets,
)
from omnigent.sandbox.copy_on_write import SHARED_ENVIRONMENT_VAR, CopyOnWriteEnvironment
from omnigent.util.json_types import JsonValue

from ._bounded_output import DEFAULT_OUTPUT_CHARS, CapturedOutput
from ._proc import run_isolated
from ._shell_request import ShellRequestResult, run_shell_worker
from .agent_env import strip_desktop_session_env
from .async_utils import run_sync_on_thread
from .credential_proxy import (
    CredentialProxyRuntime,
    CredentialRewriteRule,
    MaterializedFile,
    MtlsIdentityRule,
    prepare_credential_proxy_runtime,
)
from .datamodel import CredentialProxySpec, EgressRuleEntry, OSEnvSpec
from .git_ssh import GitSshBroker, apply_git_ssh_env, start_git_ssh_broker
from .sandbox import (
    HOST_SANDBOX_BACKEND_ENV,
    ContainmentHandle,
    SandboxPolicy,
    activate_sandbox,
    cleanup_private_tmpdir,
    create_private_tmpdir,
    get_backend,
    has_unresolved_symlink,
    reachable_roots,
    resolve_sandbox,
    set_sandbox_env,
    with_additional_read_roots,
    with_additional_write_roots,
)
from .tcp_egress import (
    TcpEgressBroker,
    apply_tcp_egress_env,
    attach_tcp_egress_to_policy,
    start_tcp_egress_broker,
)

if TYPE_CHECKING:
    from ._bwrap_shell_request import BwrapShellRequest
    from ._posix_shell_request import StandaloneShellRequest
    from .claude_model_access import ClaudeModelAccess
    from .egress import EgressProxyHandle
    from .egress.proxy import EgressProxy
from .sandbox import (
    run_launcher as _run_launcher,
)

# Result dict returned by ``read`` / ``write`` / ``edit`` / ``shell`` / ``delete``
# and the corresponding ``_*_impl`` helpers. Keys vary by op (content/offset/
# total_lines for read; bytes_written/created for write; stdout/stderr/exit_code
# for shell; deleted/type for delete; error/ok markers for all of them) and
# values mix str/int/bool, so we expose an opaque JSON-shaped dict at this
# boundary rather than enumerating every shape as a TypedDict tree.
OpResult: TypeAlias = dict[str, Any]  # type: ignore[explicit-any]

# JSON-RPC payload exchanged between the parent ``_HelperProcessClient`` and
# the sandboxed helper subprocess. Carries an ``op`` discriminator plus
# op-specific fields (path/content/command/timeout/edits); treated as an
# opaque JSON object at this boundary with runtime validation in
# ``_handle_helper_request``.
OpRequest: TypeAlias = dict[str, Any]  # type: ignore[explicit-any]

# Ops without side effects: safe to send again if the helper died before replying.
_REPLAY_SAFE_OPS = frozenset({"read", "shell_encoding"})
_SHELL_METADATA_TIMEOUT_S = 10.0
_MAX_SHELL_METADATA_BYTES = 64 * 1024

logger = logging.getLogger(__name__)

# A single ``edit`` list entry — an {oldText, newText} pair of strings.
EditEntry: TypeAlias = dict[str, str]


def validate_shell_arguments(command: object, timeout: int | None) -> OpResult | None:
    """Return the caller-process shell error before acquiring helper ownership."""
    if not isinstance(command, str) or not command.strip():
        return {"error": "command must be a non-empty string"}
    if (120 if timeout is None else timeout) < 1:
        return {"error": "timeout must be >= 1"}
    return None


class _PopenKwargs(TypedDict, total=False):
    pass_fds: tuple[int, ...]


# Environment variables every helper subprocess inherits unconditionally.
# Names that any reasonable Python program or POSIX shell expects to find
# in its environment regardless of who is running it. Adding to this list
# is permissible; removing requires justification because removal can
# break tools the agent runs via ``sys_os_shell``.
#
# Deliberately EXCLUDED from this default and from the prefix list below
# (the omissions are the security work this list is doing — see also
# :data:`_DEFAULT_ENV_PASSTHROUGH_PREFIXES`):
#
# - ``LD_PRELOAD`` / ``LD_LIBRARY_PATH``: arbitrary library injection
#   into every binary the helper execs.
# - ``PYTHONSTARTUP``: arbitrary Python file evaluated at interpreter
#   startup — a code-execution vector for any sandboxed Python helper.
# - ``BASH_ENV`` / ``ENV``: arbitrary file sourced by bash / sh on
#   non-interactive startup.
# - ``PROMPT_COMMAND``: arbitrary command run by bash before each prompt.
# - ``CDPATH``: changes the resolution of relative paths in shell ``cd``.
# - ``SSH_AUTH_SOCK``: the user's ssh-agent socket. Allowed through the
#   weaker host→runner and harness-CLI boundaries (a socket path, like
#   ``KUBECONFIG``), but an ACTIVE sandbox is where the agent is being
#   deliberately confined, and signing with the user's keys is exactly
#   what that confinement is for. Opt in per-spec, and grant the socket
#   path too: under seatbelt / bwrap the name alone points at something
#   unreachable.
# - ``DBUS_SESSION_BUS_ADDRESS``: lets the helper talk to the user's
#   D-Bus session.
# - ``XDG_RUNTIME_DIR``: per-session socket directory (Wayland, ssh-
#   agent, gpg-agent, etc.).
# - ``PYTHONPATH``: deliberately set by :func:`build_helper_env` to
#   include the project root; passing through the parent's value would
#   let any ambient ``PYTHONPATH`` shadow our setting.
# - ``TMPDIR`` / ``TMP`` / ``TEMP`` / ``TEMPDIR``: set explicitly by
#   :func:`set_sandbox_env` to point at the per-helper scratch tmpdir.
# - All credential families: ``AWS_*``, ``GITHUB_TOKEN``,
#   ``OPENAI_API_KEY``, ``ANTHROPIC_API_KEY``, ``DATABRICKS_TOKEN``,
#   ``GOOGLE_APPLICATION_CREDENTIALS``, ``VAULT_TOKEN``, ``KUBECONFIG``,
#   ``OP_SERVICE_ACCOUNT_TOKEN``, … User opts in per-spec via
#   ``OSEnvSandboxSpec.env_passthrough``.
_DEFAULT_ENV_PASSTHROUGH: tuple[str, ...] = (
    # Shell + binary discovery.
    "PATH",
    "HOME",
    "USER",
    "LOGNAME",
    "SHELL",
    "PWD",
    # Terminal capabilities and timezone.
    "TERM",
    "TZ",
    # POSIX locale (the LC_* family is matched via prefix below, this
    # is just the catch-all base name).
    "LANG",
    "LANGUAGE",
    # Python interpreter knobs that don't change security posture.
    "PYTHONHASHSEED",
    "PYTHONIOENCODING",
    "PYTHONUNBUFFERED",
    "PYTHONDONTWRITEBYTECODE",
    "PYTHONFAULTHANDLER",
    # Kill switch for the uncontained Git read hardening: helpers on every
    # sandbox type, windows_jobobject included, must see the runner's setting.
    "OMNIGENT_UNCONTAINED_GIT_READ_HARDENING",
    # The operator's fetch opt-in must reach every helper, windows_jobobject included.
    "OMNIGENT_GIT_READS_ALLOW_FETCH",
    # Omnigent session marker: always pass the "inside Omnigent" marker
    # through so an agent's sandboxed shell can detect the session, the
    # way CLAUDE_CODE / CODEX are visible in their agents' shells. Set on
    # the runner via runner.identity.OMNIGENT_SESSION_ENV_VAR.
    OMNIGENT_SESSION_ENV_VAR,
    EXECUTION_SOURCE_ENV_VAR,  # server-derived provenance, set per launch
    # Windows system / profile constants (SYSTEMROOT is mandatory for Winsock,
    # USERPROFILE for Path.home(), etc.); a no-op on POSIX. See _platform.
    *WINDOWS_ENV_PASSTHROUGH,
)


# Prefix-matched names that join the default passthrough. ``LC_*`` is
# open-ended (LC_ALL, LC_MESSAGES, LC_TIME, LC_NUMERIC, LC_COLLATE, …)
# and locale categories are routinely set per-distribution, so we accept
# the whole family rather than enumerating every variant.
_DEFAULT_ENV_PASSTHROUGH_PREFIXES: tuple[str, ...] = ("LC_",)

# Maximum characters returned per field in a single tool output. Large outputs
# (e.g. ``cat`` on a multi-MB log file) saturate the context window and cause
# the LLM to fail with a context-length-exceeded error. The limit applies
# independently to stdout and stderr — each may be up to this size.
_MAX_TOOL_OUTPUT_CHARS = DEFAULT_OUTPUT_CHARS

# Default line limit for sys_os_read when the caller does not specify one.
# Without a cap an agent can ask to read an unbounded file and saturate the
# context window, causing the next LLM call to fail with a context-length
# error. 2 000 lines matches the convention used by most coding tools.
_DEFAULT_READ_LIMIT = 2_000

# Default cap on the UTF-8 bytes of text one sys_os_read call returns. Line
# paging alone lets a minified or newline-free file return megabytes; 50 KB of
# typical dense text, JSON-escaped, fits Claude Code's 25k-token MCP result limit.
_DEFAULT_READ_MAX_TEXT_BYTES = 50_000


def build_helper_env(
    parent_env: Mapping[str, str],
    sandbox: SandboxPolicy,
) -> dict[str, str]:
    """
    Build the environment dict for the OS-env helper subprocess.

    The parent process inherits the user's full shell environment, which
    typically carries credentials in well-known names (``AWS_*``,
    ``GITHUB_TOKEN``, ``OPENAI_API_KEY``, ``ANTHROPIC_API_KEY``,
    ``DATABRICKS_TOKEN``, ``KUBECONFIG``, ``GOOGLE_APPLICATION_CREDENTIALS``,
    ``VAULT_TOKEN``, ``SSH_AUTH_SOCK``, …). Passing all of that to a
    sandboxed helper undoes the filesystem masking that hides
    ``~/.aws/credentials`` and friends — the helper would just call
    ``sys_os_shell("env")`` to enumerate every secret and ``curl`` it
    out over the (default-shared) network namespace.

    The strategy is deny-by-default with two narrow allowances:

    1. :data:`_DEFAULT_ENV_PASSTHROUGH` — names every Python helper or
       POSIX shell reasonably expects (``PATH``, ``HOME``, locale,
       ``TERM``, etc.). These pass through always.
    2. ``sandbox.env_passthrough`` — names the spec author explicitly
       declared the helper needs. Use this to grant specific secrets
       the agent legitimately uses, e.g. ``["AWS_PROFILE",
       "GITHUB_TOKEN"]``.

    All other names from *parent_env* are dropped before the helper
    sees them. Spec authors who want the previous "inherit everything"
    behavior can pass ``sandbox.type: none`` (which opts out of every
    sandboxing protection, env filtering included).

    Active sandboxes also exclude host desktop-session variables, even when
    declared in passthrough; launch supplies a private ``XDG_RUNTIME_DIR``.
    Both branches always strip the runner-auth secret
    (:data:`~omnigent.runner.identity.RUNNER_AUTH_SECRET_ENV_VARS`): the
    helper runs the agent's tool payload, which must never see the tunnel
    binding token.

    :param parent_env: The parent process's environment (typically
        ``os.environ``). Read-only — the function does not mutate it.
    :param sandbox: The resolved :class:`SandboxPolicy` for this helper.
        ``policy.env_passthrough`` is the per-spec extra allowlist on top
        of the default. When ``policy.active`` is ``False`` (e.g.
        ``sandbox.type: none``), the parent env passes through unchanged
        except the always-removed runner-auth secrets.
    :returns: A fresh dict containing only the allowed env vars (minus
        runner-auth secrets), ready to hand to ``subprocess.Popen``'s
        ``env=`` argument. Callers typically follow up with
        ``set_sandbox_env`` and an explicit ``PYTHONPATH`` write so those
        values take precedence over anything the parent might have set.
    """
    if not sandbox.active:
        # Opted out of sandboxing (incl. env filtering): mirror parent
        # env, but still drop the runner-auth secret — opting out of the
        # sandbox must not also hand the agent the binding token.
        env = strip_runner_auth_secrets(parent_env)
        env.pop(SHARED_ENVIRONMENT_VAR, None)
        return env

    allowed = set(_DEFAULT_ENV_PASSTHROUGH)
    if sandbox.env_passthrough is not None:
        allowed.update(sandbox.env_passthrough)
    prefixes = _DEFAULT_ENV_PASSTHROUGH_PREFIXES

    env: dict[str, str] = {}
    for name, value in strip_desktop_session_env(parent_env).items():
        if name in allowed or any(name.startswith(prefix) for prefix in prefixes):
            env[name] = value
    # The default allowlist already excludes the runner-auth secrets,
    # but strip again so a spec author can't re-admit one by naming it
    # in ``sandbox.env_passthrough``.
    env.pop(SHARED_ENVIRONMENT_VAR, None)
    env.pop(HOST_SANDBOX_BACKEND_ENV, None)
    return strip_runner_auth_secrets(env)


def _build_credential_proxy_parent_env(
    *,
    helper_env: Mapping[str, str],
    parent_env: Mapping[str, str],
    spec: CredentialProxySpec,
) -> dict[str, str]:
    """
    Build the parent-side env used to resolve credential-proxy sources.

    ``file:`` / ``command:`` sources run against the same filtered
    baseline the sandbox helper gets (so a ``command`` source can't
    enumerate the parent's full secret-bearing environment), with the
    one narrow addition that ``env:`` sources need: their referenced
    variable, lifted from the real parent environment.

    :param helper_env: The filtered helper environment from
        :func:`build_helper_env`.
    :param parent_env: The real parent process environment (typically
        ``os.environ``).
    :param spec: The credential-proxy policy whose ``env:`` source names
        are lifted from *parent_env*.
    :returns: An env map suitable for source resolution.
    """
    resolved = dict(helper_env)
    for entry in spec.entries:
        if entry.source.kind == "env" and entry.source.env:
            value = parent_env.get(entry.source.env)
            if value is not None:
                resolved[entry.source.env] = value
    return resolved


def _write_credential_proxy_files(
    env: dict[str, str],
    files: Sequence[MaterializedFile],
    tmpdir: Path,
) -> None:
    """
    Write placeholder-only credential-proxy files into the sandbox scratch dir.

    Each file carries only synthetic ``oa_cred_*`` placeholders (never a
    real secret), so writing it into the sandbox-visible scratch dir is
    safe. When a file declares an ``env_var``, that variable is pointed at
    the written file's absolute path so the tool discovers it (e.g.
    ``DATABRICKS_CONFIG_FILE``).

    :param env: The helper spawn env; pointer vars are set in place.
    :param files: The files to materialize.
    :param tmpdir: The sandbox scratch directory (a write root bound into
        the sandbox).
    """
    for spec in files:
        path = tmpdir / spec.name
        path.write_text(spec.content, encoding="utf-8")
        os.chmod(path, spec.mode)
        if spec.env_var is not None:
            env[spec.env_var] = str(path)


@dataclass
class OSEnvironment(ABC):
    """Base OS environment interface."""

    spec: OSEnvSpec
    cwd: Path

    @abstractmethod
    async def read(
        self,
        path: str,
        offset: int = 1,
        limit: int | None = None,
        max_bytes: int | None = None,
        *,
        regular_only: bool = False,
        byte_offset: int | None = None,
        max_text_bytes: int | None = None,
    ) -> OpResult:
        raise NotImplementedError

    @abstractmethod
    async def write(self, path: str, content: str) -> OpResult:
        raise NotImplementedError

    @abstractmethod
    async def edit(
        self,
        path: str,
        *,
        old_text: str | None = None,
        new_text: str | None = None,
        edits: Sequence[EditEntry] | None = None,
    ) -> OpResult:
        raise NotImplementedError

    @abstractmethod
    async def shell(
        self,
        command: str,
        timeout: int | None = None,
        max_output: int | None = None,
    ) -> OpResult:
        raise NotImplementedError

    async def isolated_shell(
        self,
        command: str,
        timeout: int | None = None,
        max_output: int | None = None,
        *,
        launcher: str | None = None,
    ) -> OpResult:
        """Retire a shell's complete lifetime before its environment can be reused."""
        del command, timeout, max_output, launcher
        return {"error": "This environment does not support reusable shell requests"}

    def run_git(
        self, argv: list[str], cwd: Path, timeout: float
    ) -> subprocess.CompletedProcess[bytes]:
        """Run Git read arguments from a worker thread in this environment."""
        del argv, cwd, timeout
        raise OSError("This environment does not support Git reads")

    async def delete(self, path: str, *, recursive: bool = False) -> OpResult:
        """Remove the entry *path* names, confined like ``write``.

        :param path: Path relative to the environment root.
        :param recursive: Also remove a directory's contents.
        :returns: The helper's result; environments without a helper refuse.
        """
        del path, recursive
        return {"error": "This environment does not support delete", "code": "unsupported"}

    def prepare_sandbox(self, policy: SandboxPolicy) -> None:
        """Attach environment-owned resources before launching a consumer."""
        if policy.copy_on_write_roots:
            raise RuntimeError("This environment cannot own copy-on-write mounts")

    def isolate_model_credentials(self, access: ClaudeModelAccess) -> None:
        """Apply the owning session's credential boundary before executing tools."""
        del access
        raise NotImplementedError("This OS environment cannot isolate model credentials")

    @property
    def copy_on_write_environment(self) -> CopyOnWriteEnvironment | None:
        return None

    def close(self) -> None:  # noqa: B027 — optional override hook; default is a no-op
        """Release any process or file resources held by the environment.

        Subclasses override this when they hold state (subprocesses, file
        handles, etc.). The default is a no-op so stateless environments
        don't need to implement it.
        """


@dataclass(frozen=True)
class _PreparedHelper:
    sandbox: SandboxPolicy
    cwd: Path
    env: dict[str, str]


def _wait_shell_metadata_pipe(
    descriptor: int, event: int, deadline: float, request: BwrapShellRequest
) -> None:
    from ._bwrap_request_control import RequestCancelled

    poller = select.poll()
    poller.register(descriptor, event)
    while not request.cancelled.is_set():
        remaining = deadline - time.monotonic()
        if remaining <= 0:
            raise TimeoutError("OS helper shell metadata preparation timed out")
        if poller.poll(max(1, round(min(remaining, 0.05) * 1000))):
            return
    raise RequestCancelled("Shell request was cancelled during metadata preparation")


class _HelperProcessClient:
    """JSON-line RPC client for the sandboxed OS helper process."""

    def __init__(
        self,
        *,
        cwd: Path,
        shell_path: str,
        sandbox: SandboxPolicy,
        start_in_scratch: bool = False,
        egress_rules: list[EgressRuleEntry] | None = None,
        egress_allow_private_destinations: bool = False,
        copy_on_write_environment: CopyOnWriteEnvironment | None = None,
        relaunch_when_stale: bool = False,
    ) -> None:
        self._copy_on_write_environment = copy_on_write_environment
        self._relaunch_when_stale = relaunch_when_stale
        self.cwd = cwd
        self.shell_path = shell_path
        self.sandbox = sandbox
        self.start_in_scratch = start_in_scratch
        self._egress_rules = egress_rules
        self._egress_allow_private_destinations = egress_allow_private_destinations
        # S4 (security): per-helper Proxy-Authorization token,
        # generated in :meth:`_start_egress_proxy_locked` and read by
        # the config-FD writer in :meth:`_start_locked`. ``None``
        # before the proxy is started (and when ``egress_rules`` is
        # empty — there's no proxy to authenticate against). Never
        # exposed on the policy, never put on ``Popen(env=...)``.
        self._egress_auth_token: str | None = None
        # S4 (security): introspection hook — the random relay port
        # this client gave its helper. Stored ONLY for in-process
        # callers (tests, debug tools) that need to assert against
        # the live listener; the policy already carries it for the
        # helper itself. Cleared in :meth:`_stop_egress_proxy_locked`.
        self._egress_relay_port: int | None = None
        self._proc: subprocess.Popen[str] | None = None
        # Recompute callable and value of the running helper's launch fingerprint.
        self._launch: tuple[Callable[[], object], object] | None = None
        self._launch_env: dict[str, str] | None = None
        self._prepared: _PreparedHelper | None = None
        self._shell_metadata: tuple[str, dict[str, str]] | None = None
        # Parent-held containment handle from the sandbox backend's
        # post_spawn hook (e.g. a Windows Job Object). Closed in
        # ``_stop_locked`` to tear down the helper's process tree.
        self._sandbox_handle: ContainmentHandle | None = None
        self._tmpdir: Path | None = None
        self._egress_proxy: EgressProxy | None = None
        self._egress_loop: asyncio.AbstractEventLoop | None = None
        self._egress_thread: threading.Thread | None = None
        # Controller handle for unified start/stop. The legacy
        # ``_egress_proxy`` / ``_egress_loop`` / ``_egress_thread``
        # mirrors are kept for back-compat with any tooling that
        # introspects them, but the lifecycle is driven through
        # the handle when present.
        self._egress_handle: EgressProxyHandle | None = None
        self._git_ssh_broker: GitSshBroker | None = None
        self._tcp_egress_broker: TcpEgressBroker | None = None
        self._lock = threading.Lock()
        self._shell_request_lock = threading.Lock()
        self._active_shell_request: BwrapShellRequest | StandaloneShellRequest | None = None
        self._closing = False
        # bwrap --die-with-parent kills the helper when the thread that spawned it
        # exits, and each request runs on its own short-lived thread.
        self._spawner = ThreadPoolExecutor(max_workers=1, thread_name_prefix="os-env-helper")
        self._closed = False
        self._model_access: ClaudeModelAccess | None = None
        atexit.register(self.close)

    def isolate_model_credentials(self, access: ClaudeModelAccess) -> SandboxPolicy:
        with self._lock:
            protected = access.protect_sources(self.sandbox, self.cwd)
            # Callbacks re-derive equal access; keep the running relay's placeholder.
            if self._model_access != access:
                self._stop_locked()
                self._model_access = access
            elif self._model_access is not None:
                self._model_access._adopt_credential(access)
            self.sandbox = protected
            return protected

    def request(self, payload: OpRequest) -> OpResult:
        if payload.get("op") == "git":
            timeout = max(0.0, float(payload["timeout"]))
            payload = {**payload, "deadline": time.monotonic() + timeout}
            if not self._lock.acquire(timeout=timeout):
                return {"timed_out": True}
            try:
                return self._request_locked(payload, allow_retry=True)
            finally:
                self._lock.release()
        with self._lock:
            return self._request_locked(payload, allow_retry=True)

    def close(self) -> None:
        with self._shell_request_lock:
            self._closing = True
            if self._active_shell_request is not None:
                self._active_shell_request.cancel()
        with self._lock:
            self._closed = True
            self._stop_locked()
        self._spawner.shutdown(wait=False)
        atexit.unregister(self.close)

    def shell_request(
        self,
        command: str,
        timeout: int,
        max_output: int,
        request: BwrapShellRequest,
    ) -> OpResult:
        # The helper lock retains its brokers and credential policy until retirement.
        with self._lock:
            with self._shell_request_lock:
                if self._closed or self._closing:
                    return {"error": "OS environment helper is closed"}
                self._active_shell_request = request
            try:
                return self._shell_request_locked(command, timeout, max_output, request)
            finally:
                with self._shell_request_lock:
                    self._active_shell_request = None

    def _shell_request_locked(
        self, command: str, timeout: int, max_output: int, request: BwrapShellRequest
    ) -> OpResult:
        if request.cancelled.is_set():
            from ._bwrap_request_control import RequestCancelled

            raise RequestCancelled("Shell request was cancelled before preparation")
        self._ensure_started_locked()
        metadata = self._shell_metadata
        if metadata is None:
            try:
                response = self._read_shell_metadata_locked(request, timeout)
            except BaseException:
                self._stop_locked()
                raise
            encoding, locale_env = response.get("encoding"), response.get("locale")
            if (
                not isinstance(encoding, str)
                or not isinstance(locale_env, dict)
                or not all(
                    isinstance(name, str) and isinstance(value, str)
                    for name, value in locale_env.items()
                )
                or _shell_locale_env(locale_env) != locale_env
            ):
                self._stop_locked()
                return {"error": "Failed to read the OS helper's shell locale and encoding"}
            metadata = (encoding, locale_env)
            self._shell_metadata = metadata
        encoding, locale_env = metadata
        assert self._prepared is not None
        prepared = self._prepared
        env = _child_shell_env(prepared.env)
        for name in _shell_locale_env(env):
            env.pop(name)
        env.update(locale_env)
        _authorize_proxy_env(env, self._egress_auth_token)
        try:
            completed = request.run(
                argv=_shell_argv(self.shell_path, command),
                cwd=prepared.cwd,
                policy=prepared.sandbox,
                command_env=env,
                timeout=timeout,
                max_output=max_output,
                output_encoding=encoding,
                spawn=self._spawn_shell_request,
            )
            return _shell_request_result(
                completed,
                timeout=timeout,
                max_output=max_output,
                shell_path=self.shell_path,
                cwd=prepared.cwd,
            )
        except OSError as exc:
            if not request.admitted:
                return {"error": f"Failed to start isolated shell request: {exc}"}
            return {
                "error": (
                    "Lost the isolated shell request; it may already have run, "
                    f"so it was not sent again: {exc}"
                )
            }

    def standalone_shell(
        self, command: str, timeout: int, max_output: int, request: StandaloneShellRequest
    ) -> OpResult:
        """Prepare disposable shell resources without starting another file helper."""
        with self._lock:
            with self._shell_request_lock:
                if self._closed or self._closing:
                    return {"error": "OS environment helper is closed"}
                self._active_shell_request = request
            try:
                owner = _HelperProcessClient(
                    cwd=self.cwd,
                    shell_path=self.shell_path,
                    sandbox=self.sandbox,
                    egress_rules=self._egress_rules,
                    egress_allow_private_destinations=self._egress_allow_private_destinations,
                )
                owner._model_access = self._model_access
                try:
                    prepared = owner._prepare_locked()
                    env = _child_shell_env(prepared.env)
                    _authorize_proxy_env(env, owner._egress_auth_token)
                    completed = request.run(
                        argv=_shell_argv(self.shell_path, command),
                        cwd=prepared.cwd,
                        policy=prepared.sandbox,
                        launcher_env=prepared.env,
                        command_env=env,
                        timeout=timeout,
                        max_output=max_output,
                        spawn=owner._spawn_standalone_shell,
                    )
                    return _shell_request_result(
                        completed,
                        timeout=timeout,
                        max_output=max_output,
                        shell_path=self.shell_path,
                        cwd=prepared.cwd,
                    )
                except (OSError, subprocess.SubprocessError) as exc:
                    if not request.admitted:
                        return {"error": f"Failed to start shell request: {exc}"}
                    return {
                        "error": (
                            "Lost the shell request; it may already have run, "
                            f"so it was not sent again: {exc}"
                        )
                    }
                finally:
                    owner.close()
            finally:
                with self._shell_request_lock:
                    self._active_shell_request = None

    def _spawn_standalone_shell(
        self, argv: list[str], env: dict[str, str], descriptors: tuple[int, ...]
    ) -> subprocess.Popen[bytes]:
        return self._spawner.submit(
            lambda: subprocess.Popen(
                argv,
                stdin=subprocess.DEVNULL,
                stdout=subprocess.PIPE,
                stderr=subprocess.PIPE,
                cwd=str(self.cwd),
                env=env,
                pass_fds=descriptors,
                start_new_session=True,
            )
        ).result()

    def _read_shell_metadata_locked(self, request: BwrapShellRequest, timeout: int) -> OpResult:
        assert self._proc is not None
        assert self._proc.stdin is not None and self._proc.stdout is not None
        outgoing = memoryview(b'{"op":"shell_encoding"}\n')
        incoming = bytearray()
        deadline = time.monotonic() + min(timeout, _SHELL_METADATA_TIMEOUT_S)
        input_fd, output_fd = self._proc.stdin.fileno(), self._proc.stdout.fileno()
        with contextlib.ExitStack() as restore:
            for descriptor in (input_fd, output_fd):
                blocking = os.get_blocking(descriptor)
                os.set_blocking(descriptor, False)
                restore.callback(os.set_blocking, descriptor, blocking)
            while outgoing:
                _wait_shell_metadata_pipe(input_fd, select.POLLOUT, deadline, request)
                try:
                    written = os.write(input_fd, outgoing)
                except BlockingIOError:
                    continue
                if written <= 0:
                    raise OSError("OS helper closed before shell metadata preparation")
                outgoing = outgoing[written:]
            while b"\n" not in incoming:
                _wait_shell_metadata_pipe(output_fd, select.POLLIN, deadline, request)
                try:
                    chunk = os.read(output_fd, _MAX_SHELL_METADATA_BYTES + 1 - len(incoming))
                except BlockingIOError:
                    continue
                if not chunk:
                    raise OSError("OS helper closed during shell metadata preparation")
                incoming.extend(chunk)
                if len(incoming) > _MAX_SHELL_METADATA_BYTES:
                    raise OSError("OS helper returned oversized shell metadata")
        if not incoming.endswith(b"\n") or b"\n" in incoming[:-1]:
            raise OSError("OS helper returned an invalid shell metadata frame")
        response = json.loads(incoming)
        if not isinstance(response, dict):
            raise OSError("OS helper returned invalid shell metadata")
        return response

    def _spawn_shell_request(
        self, argv: list[str], env: dict[str, str], descriptors: tuple[int, ...]
    ) -> subprocess.Popen[bytes]:
        return self._spawner.submit(
            lambda: subprocess.Popen(
                argv,
                stdin=subprocess.DEVNULL,
                stdout=subprocess.PIPE,
                stderr=subprocess.PIPE,
                cwd=str(self.cwd),
                env=env,
                pass_fds=descriptors,
            )
        ).result()

    def _request_locked(
        self,
        payload: OpRequest,
        *,
        allow_retry: bool,
    ) -> OpResult:
        if self._closed:
            return {"error": "OS environment helper is closed"}

        self._ensure_started_locked()
        if payload.get("op") == "git":
            remaining = payload["deadline"] - time.monotonic()
            if remaining <= 0:
                return {"timed_out": True}
            payload = {**payload, "timeout": remaining}
        assert self._proc is not None
        assert self._proc.stdin is not None
        assert self._proc.stdout is not None

        encoded_request = json.dumps(payload) + "\n"
        try:
            self._proc.stdin.write(encoded_request)
            self._proc.stdin.flush()
            line = self._proc.stdout.readline()
            if not line:
                raise RuntimeError(self._helper_exit_detail_locked())
            result = json.loads(line)
        except Exception as exc:  # noqa: BLE001 — helper IO failures are retried or surfaced via error dict
            op = payload.get("op")
            resend = op in _REPLAY_SAFE_OPS
            # A resent op returns only the retry's error; the runner log keeps
            # each attempt's exit detail.
            logger.warning(
                "os_env helper pid %s (backend %s, active %s) failed on op %r: %s%s",
                self._proc.pid,
                self.sandbox.backend_type,
                self.sandbox.active,
                op,
                exc,
                "; restarting it and retrying once"
                if resend and allow_retry and not self._closed
                else "",
            )
            if resend:
                return self._resend_on_new_helper_locked(payload, allow_retry=allow_retry, exc=exc)
            self._stop_locked()
            return {
                "error": (
                    f"Lost the os_env helper during {op!r}; it may already have run, "
                    f"so it was not sent again: {exc}"
                )
            }
        if isinstance(result, dict):
            return result
        return {"error": f"Helper returned non-object response: {result!r}"}

    def _resend_on_new_helper_locked(
        self,
        payload: OpRequest,
        *,
        allow_retry: bool,
        exc: Exception,
    ) -> OpResult:
        self._stop_locked()
        if allow_retry and not self._closed:
            return self._request_locked(payload, allow_retry=False)
        return {"error": f"os_env helper failed: {exc}"}

    def _ensure_started_locked(self) -> None:
        if (
            self._proc is not None
            and self._proc.poll() is None
            and not self._launch_is_stale_locked()
        ):
            return
        if self._proc is not None:
            self._stop_locked()
        self._start_locked()

    def _launch_is_stale_locked(self) -> bool:
        """Whether a fresh launch would have different mounts or inherited values."""
        # Proxy sources resolve at startup, including values filtered from the helper.
        if self._relaunch_when_stale and self.sandbox.credential_proxy is not None:
            return True
        if self._launch_env is not None and (
            build_helper_env(os.environ, self.sandbox) != self._launch_env
        ):
            return True
        if self._launch is None:
            return False
        recompute, fingerprint = self._launch
        return fingerprint is None or recompute() != fingerprint

    def _start_locked(self) -> None:
        try:
            self._start_unchecked_locked()
        except BaseException:
            self._stop_locked()
            raise

    def _prepare_locked(self) -> _PreparedHelper:
        sandbox = self.sandbox
        if sandbox.active:
            # Editable installs need the framework inside the helper's mount namespace.
            sandbox = with_additional_read_roots(sandbox, [Path(__file__).resolve().parents[1]])
            if self._model_access is not None:
                sandbox = self._model_access.protect_sources(sandbox, self.cwd)
        if self._copy_on_write_environment is not None:
            self._copy_on_write_environment.prepare(sandbox)
        env = build_helper_env(os.environ, sandbox)
        self._launch_env = env.copy() if self._relaunch_when_stale else None
        project_root = str(_project_root())
        existing_pythonpath = env.get("PYTHONPATH")
        env["PYTHONPATH"] = (
            f"{project_root}{os.pathsep}{existing_pythonpath}"
            if existing_pythonpath
            else project_root
        )

        helper_cwd = self.cwd
        credential_runtime: CredentialProxyRuntime | None = None
        if sandbox.active:
            self._tmpdir = create_private_tmpdir()
            sandbox = with_additional_write_roots(sandbox, [self._tmpdir])
            set_sandbox_env(env, self._tmpdir)
            if self.start_in_scratch:
                helper_cwd = self._tmpdir
                env["PWD"] = str(self._tmpdir)
            if sandbox.credential_proxy is not None:
                # Resolve real secrets in the parent. Real secrets stay
                # here and are attached to outbound requests by the egress
                # proxy (swap-on-access). Only entries that opted into
                # ``inject_env`` contribute a synthetic placeholder, merged
                # into the helper env below; nothing else crosses into the
                # sandbox.
                credential_parent_env = _build_credential_proxy_parent_env(
                    helper_env=env,
                    parent_env=os.environ,
                    spec=sandbox.credential_proxy,
                )
                credential_runtime = prepare_credential_proxy_runtime(
                    sandbox.credential_proxy,
                    parent_env=credential_parent_env,
                    sandbox=sandbox,
                    cwd=self.cwd,
                )
            if self._model_access is not None:
                home = self._tmpdir / "home"
                (home / ".claude").mkdir(parents=True)
                self._model_access.worker_environment(env, home)
            if credential_runtime is not None:
                # Restore only the validated placeholders and config after scrubbing.
                env.update(credential_runtime.helper_env_updates)
                # Materialize placeholder-only config files (e.g. a
                # ``.databrickscfg`` listing proxied profiles with
                # ``oa_cred_*`` tokens) into the scratch dir and point the
                # tool at them. No real secret is written to the sandbox.
                _write_credential_proxy_files(env, credential_runtime.sandbox_files, self._tmpdir)

        # Model inference always uses the relay; ordinary HTTP access needs rules.
        # The helper bridges private loopback to the parent's Unix socket.
        if (self._egress_rules or self._model_access is not None) and self._tmpdir is not None:
            sandbox = self._start_egress_proxy_locked(
                sandbox,
                env,
                credential_rewrites=(
                    credential_runtime.rewrites if credential_runtime is not None else None
                ),
                mtls_identities=(
                    credential_runtime.mtls_identities if credential_runtime is not None else None
                ),
            )

        if sandbox.git_ssh and self._tmpdir is not None:
            self._git_ssh_broker = start_git_ssh_broker(sandbox.git_ssh, self._tmpdir)
            apply_git_ssh_env(env, self._git_ssh_broker)
            sandbox = replace(sandbox, git_ssh_socket_path=str(self._git_ssh_broker.socket_path))
        if sandbox.tcp_egress and self._tmpdir is not None:
            self._tcp_egress_broker = start_tcp_egress_broker(sandbox.tcp_egress, self._tmpdir)
            apply_tcp_egress_env(env, self._tcp_egress_broker)
            sandbox = attach_tcp_egress_to_policy(sandbox, self._tcp_egress_broker)

        if sandbox.active and self._tmpdir is not None:
            set_sandbox_env(env, self._tmpdir)

        return _PreparedHelper(sandbox, helper_cwd, env)

    def _start_unchecked_locked(self) -> None:
        prepared = self._prepare_locked()
        sandbox, helper_cwd, env = prepared.sandbox, prepared.cwd, prepared.env

        config: dict[str, JsonValue] = {
            "cwd": str(helper_cwd),
            "shell_path": self.shell_path,
            "sandbox": sandbox.to_jsonable(),
        }
        # S4 (security): include the per-helper Proxy-Authorization
        # token IF egress is active. Delivered ONLY via the pipe FD,
        # not via the policy (which serialises to logs/dumps) and not
        # via env (visible to ``ps -E``). The helper picks it up in
        # :func:`_run_helper` and injects it into its own
        # ``HTTP_PROXY`` / ``HTTPS_PROXY`` via in-process
        # ``os.environ`` mutation — that mutation is invisible to
        # ``ps -E`` because the kernel only snapshots envp at
        # execve time, not on later libc mutations.
        if self._egress_auth_token is not None:
            config["egress_auth_token"] = self._egress_auth_token
        # S3 (security): deliver the config via an inherited pipe fd
        # instead of base64-encoding it onto argv. The legacy argv
        # form put the policy bytes on the helper's command line,
        # which any same-UID process could read via
        # ``/proc/<pid>/cmdline`` or ``ps -ww``. That's irrelevant
        # for current fields (paths/booleans), but it would have
        # leaked the per-helper egress auth token while it existed
        # — and it's a footgun for any future field that carries a
        # secret. Argv is a global side-channel; an inherited fd
        # is private to the parent/child pair.
        config_bytes = json.dumps(config, separators=(",", ":"), sort_keys=True).encode("utf-8")
        # Deliver the config off-band — not on argv (readable via
        # ``/proc/<pid>/cmdline`` / ``ps -ww``) and not in env (readable via
        # ``ps -E``) — because it may carry the per-helper egress auth token.
        #
        # POSIX uses an inherited pipe fd (never touches disk). Windows has no
        # ``pass_fds`` / fd inheritance in ``subprocess`` (CPython rejects
        # ``pass_fds`` outright there), so fall back to a short-lived file in the
        # helper's own private tmpdir, which the helper reads and unlinks
        # immediately. Egress is POSIX-only (its proxy binds a Unix socket), so
        # the Windows config carries no secret — only non-sensitive
        # paths/booleans — but we still keep the file private and ephemeral.
        r_fd: int | None = None
        if IS_WINDOWS:
            if self._tmpdir is None:
                self._tmpdir = create_private_tmpdir()
            config_file = self._tmpdir / "helper-config.json"
            config_file.write_bytes(config_bytes)
            config_arg = ["--config-file", str(config_file)]
        else:
            r_fd, w_fd = os.pipe()
            # We write the entire config synchronously before spawning.
            # The pipe buffer is typically 64 KiB on macOS/Linux; the
            # config is well under that (paths + booleans). If a future
            # change inflates the config past one pipe buffer we'd
            # deadlock here — replace with a writer thread at that point.
            try:
                os.write(w_fd, config_bytes)
            finally:
                os.close(w_fd)
            config_arg = ["--config-fd", str(r_fd)]
        helper_argv = [
            sys.executable,
            # Load tools from the runtime even when the checkout's package is broken.
            # Unlike PYTHONSAFEPATH, -P does not change the agent's shell commands.
            "-P",
            "-m",
            "omnigent.inner.os_env",
            "helper",
            *config_arg,
        ]
        # Spawn-time backends (e.g. linux_bwrap) wrap helper_argv with
        # their launcher; the no-op ``none`` backend leaves it
        # unchanged. The wrap runs only when the policy is
        # active because non-active policies don't have a registered
        # backend to look up (the "none" sandbox is short-circuited
        # in resolve_sandbox without going through the registry).
        if sandbox.active:
            backend = get_backend(sandbox.backend_type)
            chdir = helper_cwd if helper_cwd != self.cwd else None
            if self._relaunch_when_stale:
                backend.prepare_launcher_filesystem(sandbox, self.cwd)
                fingerprint = functools.partial(
                    backend.launch_fingerprint, helper_argv, sandbox, self.cwd, chdir=chdir
                )
                # Taken before the wrap so a racing change errs toward a relaunch.
                launched = fingerprint()
                self._launch = (fingerprint, launched)
            spawn_argv = backend.wrap_launcher_argv(helper_argv, sandbox, self.cwd, chdir=chdir)
        else:
            spawn_argv = helper_argv
        # ``pass_fds`` (POSIX only) unsets ``FD_CLOEXEC`` on ``r_fd`` so the
        # child (and any launcher wrapping it, e.g. bwrap or sandbox-exec)
        # inherits it across the exec chain. The numeric fd value is preserved
        # in the child, which is why we can pass it as a plain ``--config-fd``
        # argv arg. On Windows the config came via ``--config-file`` instead,
        # so there is no fd to inherit.
        popen_kwargs: _PopenKwargs = {}
        if r_fd is not None:
            popen_kwargs["pass_fds"] = (r_fd,)
        try:
            self._proc = self._spawner.submit(
                lambda: subprocess.Popen(
                    spawn_argv,
                    stdin=subprocess.PIPE,
                    stdout=subprocess.PIPE,
                    stderr=subprocess.PIPE,
                    text=True,
                    bufsize=1,
                    cwd="/" if sandbox.copy_on_write_namespace else str(self.cwd),
                    env=env,
                    **popen_kwargs,
                )
            ).result()
        except Exception:
            self._stop_locked()
            raise
        finally:
            # Close the parent's copy of the read end either way —
            # the child has its own copy (via pass_fds) and the data
            # has already been written. Leaving the parent's copy
            # open would prevent the child from seeing EOF on the
            # pipe after reading the config.
            if r_fd is not None:
                with contextlib.suppress(OSError):
                    os.close(r_fd)

        # Post-spawn containment (parent side). A no-op for the POSIX
        # launcher backends (they isolate via wrap_launcher_argv before
        # exec); on Windows this assigns the helper to a kill-on-close
        # Job Object so the whole tree is torn down in ``_stop_locked``.
        try:
            if sandbox.active and self._proc.pid is not None:
                self._sandbox_handle = get_backend(sandbox.backend_type).post_spawn(
                    sandbox, self._proc.pid
                )
        except Exception:
            self._stop_locked()
            raise
        self._prepared = _PreparedHelper(sandbox, helper_cwd, env.copy())

    def _helper_exit_detail_locked(self) -> str:
        if self._proc is None:
            return "OS environment helper exited unexpectedly"
        stderr = ""
        if self._proc.stderr is not None:
            try:
                # Descendants can keep stderr open after the launcher exits.
                with contextlib.suppress(subprocess.TimeoutExpired):
                    self._proc.wait(timeout=1)
                stderr_fd = self._proc.stderr.fileno()
                os.set_blocking(stderr_fd, False)
                stderr = (
                    os.read(stderr_fd, 64 * 1024)
                    .decode(cast(TextIO, self._proc.stderr).encoding, errors="replace")
                    .strip()
                )
            except Exception:  # noqa: BLE001 — stderr read is best-effort for error detail
                stderr = ""
        returncode = self._proc.poll()
        if returncode is None:
            detail = "OS environment helper stopped replying but is still running"
        else:
            detail = f"OS environment helper exited with code {returncode}"
        return f"{detail}: {stderr}" if stderr else detail

    def _stop_locked(self) -> None:
        proc = self._proc
        self._proc = None
        self._launch = None
        self._launch_env = None
        self._prepared = None
        self._shell_metadata = None
        try:
            if proc is None:
                return
            try:
                if proc.stdin is not None:
                    proc.stdin.close()
            except Exception:  # noqa: BLE001 — best-effort cleanup of helper subprocess pipes
                pass
            try:
                if proc.stdout is not None:
                    proc.stdout.close()
            except Exception:  # noqa: BLE001 — best-effort cleanup of helper subprocess pipes
                pass
            try:
                if proc.stderr is not None:
                    proc.stderr.close()
            except Exception:  # noqa: BLE001 — best-effort cleanup of helper subprocess pipes
                pass
            if proc.poll() is None:
                try:
                    proc.terminate()
                    proc.wait(timeout=1)
                except Exception:  # noqa: BLE001 — terminate may fail on already-exited process; escalate to kill
                    with contextlib.suppress(Exception):
                        proc.kill()
                        proc.wait()
        finally:
            # Release the containment handle (Windows Job Object): with
            # kill-on-close this also reaps any helper descendants that
            # outlived ``proc.terminate()`` above.
            if self._sandbox_handle is not None:
                with contextlib.suppress(Exception):
                    self._sandbox_handle.close()
                self._sandbox_handle = None
            self._stop_egress_proxy_locked()
            if self._git_ssh_broker is not None:
                try:
                    self._git_ssh_broker.stop()
                except Exception:
                    logger.exception("Git SSH broker stop failed")
                self._git_ssh_broker = None
            if self._tcp_egress_broker is not None:
                try:
                    self._tcp_egress_broker.stop()
                except Exception:
                    logger.exception("TCP egress broker stop failed")
                self._tcp_egress_broker = None
            cleanup_private_tmpdir(self._tmpdir)
            self._tmpdir = None

    # ------------------------------------------------------------------
    # Egress proxy lifecycle
    # ------------------------------------------------------------------

    def _start_egress_proxy_locked(
        self,
        sandbox: SandboxPolicy,
        env: dict[str, str],
        *,
        credential_rewrites: list[CredentialRewriteRule] | None = None,
        mtls_identities: list[MtlsIdentityRule] | None = None,
    ) -> SandboxPolicy:
        """Start the egress MITM proxy and inject env vars.

        Security:

        - **Random ephemeral port per helper** (vs the legacy
          hardcoded ``18080``). A port-squat attacker has to race
          every helper start instead of pre-binding a single
          well-known number.
        - **Fail-loud relay bind**: :func:`start_relay` aborts the
          helper if the port is already taken (race lost), so the
          helper's HTTP traffic never silently flows to whatever
          else might be bound on the port.
        - **Block private destinations by default**: when
          :attr:`_egress_allow_private_destinations` is ``False``
          (the default), the proxy refuses to open upstream
          connections to RFC1918 / loopback / link-local / multicast
          / reserved addresses. This is the load-bearing defense
          against DNS-rebinding attacks where the agent uses a
          permissive wildcard rule with a domain the attacker
          controls that resolves to ``127.0.0.1`` (parent localhost
          services) or ``10.x`` (VPC internals).
        - **Per-helper Proxy-Authorization token (S4)**: each helper
          gets a 256-bit random token. The proxy refuses any inbound
          request whose ``Proxy-Authorization`` header doesn't match
          (``407 Proxy Authentication Required``). Closes the
          cross-helper hole on macOS where the relay's loopback TCP
          port is reachable by any same-UID process. The token is
          shipped to the helper through the same inherited pipe FD
          we already use for the rest of the sandbox config, then
          injected into ``HTTP_PROXY`` / ``HTTPS_PROXY`` IN-PROCESS
          (after exec) so it never appears in the execve-time
          ``KERN_PROCARGS2`` / ``/proc/<pid>/environ`` snapshot
          that any same-UID process can read.

        Important env-leak rationale: ``env`` here becomes the
        ``Popen(env=...)`` for the helper. Whatever we put on it is
        visible to every same-UID process via ``ps -E`` / ``sysctl
        KERN_PROCARGS2`` on macOS. So ``HTTP_PROXY`` / ``HTTPS_PROXY``
        deliberately go through TOKEN-LESS here (just
        ``http://127.0.0.1:{port}``), and the helper does the
        token injection in :func:`_run_helper` after reading the
        config FD. A prior revision that ran the token through
        argv (and an even earlier draft that put it on this env
        dict) leaked exactly that way.

        :param sandbox: The current sandbox policy (may be mutated via
            replacement for egress fields).
        :param env: The helper environment dict — proxy/CA env vars
            are added in-place.
        :param credential_rewrites: Optional synthetic-to-real credential
            rewrites the proxy applies (secretless ``credential_proxy``).
        :returns: Updated :class:`SandboxPolicy` with egress relay
            port and socket path set. The egress auth token is NOT
            stored on the policy (which serialises to JSON and
            would land in any debugging dump) — it's plumbed out
            of band via :attr:`_egress_auth_token` for the helper
            config FD to pick up.
        """

        from .claude_gateway_shim import gateway_body_transform
        from .egress import apply_egress_env, start_egress_proxy

        assert self._tmpdir is not None

        # Delegate the proxy lifecycle / socket bridge / auth token
        # bootstrap to the shared controller. The helper path uses
        # ``require_auth=True`` because we have an inherited config
        # FD to deliver the token out of band — see the in-process
        # token injection in :func:`_run_helper`.
        rules = list(self._egress_rules or [])
        handle = start_egress_proxy(
            rules=rules,
            tmpdir=self._tmpdir,
            allow_private_destinations=self._egress_allow_private_destinations,
            require_auth=True,
            credential_rewrites=credential_rewrites,
            mtls_identities=mtls_identities,
            model_access=self._model_access,
            request_body_transform=gateway_body_transform(self._model_access.base_url)
            if self._model_access is not None
            else None,
        )

        # S4 (security): hold the controller refs on the client so
        # ``_stop_egress_proxy_locked`` can drive the lifecycle and
        # the auth token can be picked up by the config-FD writer
        # in :meth:`_start_locked`. The token is NEVER put on
        # ``env`` here — `apply_egress_env` below is called with
        # ``auth_token=None`` so the helper picks it up via the
        # FD and injects it into HTTP_PROXY in-process after exec.
        self._egress_proxy = handle._proxy
        self._egress_loop = handle._loop
        self._egress_thread = handle._thread
        self._egress_handle = handle
        self._egress_auth_token = handle.auth_token
        self._egress_relay_port = handle.relay_port

        # Set HTTP_PROXY / CA env vars on the spawn env with NO
        # token. The helper reads the token off the inherited FD
        # in :func:`_run_helper` and overwrites HTTP_PROXY in
        # ``os.environ`` post-exec — the no-token version is what
        # appears in the execve ``/proc/<pid>/environ`` snapshot
        # any same-UID process can read.
        apply_egress_env(
            env,
            relay_port=handle.relay_port,
            ca_bundle_path=handle.ca_bundle_path,
            auth_token=None,
        )

        return replace(
            sandbox,
            allow_network=False if self._model_access is not None else sandbox.allow_network,
            egress_relay_port=handle.relay_port,
            egress_socket_path=str(handle.socket_path),
        )

    def _stop_egress_proxy_locked(self) -> None:
        """Stop the egress proxy and its event loop."""
        handle = self._egress_handle
        if handle is None:
            return

        self._egress_proxy = None
        self._egress_loop = None
        self._egress_thread = None
        self._egress_handle = None
        # S4 (security): drop the in-memory token reference once the
        # proxy is gone so a heap dump of a long-lived parent
        # doesn't carry a parade of expired tokens.
        self._egress_auth_token = None
        self._egress_relay_port = None

        handle.stop()

    def __del__(self) -> None:
        self.close()


@dataclass
class CallerProcessOSEnvironment(OSEnvironment):
    """OS environment backed by a sandboxed helper subprocess."""

    sandbox: SandboxPolicy
    shell_path: str
    _fork_dir: Path | None = None
    _start_in_scratch: bool = False
    _egress_rules: list[EgressRuleEntry] | None = None
    _egress_allow_private_destinations: bool = False

    _copy_on_write_environment: CopyOnWriteEnvironment | None = None
    _owns_copy_on_write: bool = False
    _relaunch_when_stale: bool = False
    _disposable_shell: bool = False

    def isolate_model_credentials(self, access: ClaudeModelAccess) -> None:
        self.sandbox = self._helper.isolate_model_credentials(access)

    @property
    def copy_on_write_environment(self) -> CopyOnWriteEnvironment | None:
        return self._copy_on_write_environment

    def prepare_sandbox(self, policy: SandboxPolicy) -> None:
        if self._copy_on_write_environment is not None:
            self._copy_on_write_environment.prepare(policy)
        elif policy.copy_on_write_roots:
            if policy.copy_on_write_roots != self.sandbox.copy_on_write_roots:
                raise ValueError("Inherited copy-on-write paths must match their environment")
            policy.copy_on_write_namespace = self.sandbox.copy_on_write_namespace
            if policy.copy_on_write_namespace is None:
                raise RuntimeError("Missing copy-on-write environment")

    def __post_init__(self) -> None:
        if (
            self.sandbox.copy_on_write_roots
            and self._copy_on_write_environment is None
            and self.sandbox.copy_on_write_namespace is None
        ):
            self._copy_on_write_environment = CopyOnWriteEnvironment(
                self.sandbox.copy_on_write_roots
            )
            self._owns_copy_on_write = True
        self._helper = _HelperProcessClient(
            cwd=self.cwd,
            shell_path=self.shell_path,
            sandbox=self.sandbox,
            start_in_scratch=self._start_in_scratch,
            egress_rules=self._egress_rules,
            egress_allow_private_destinations=self._egress_allow_private_destinations,
            copy_on_write_environment=self._copy_on_write_environment,
            relaunch_when_stale=self._relaunch_when_stale,
        )

    async def read(
        self,
        path: str,
        offset: int = 1,
        limit: int | None = None,
        max_bytes: int | None = None,
        *,
        regular_only: bool = False,
        byte_offset: int | None = None,
        max_text_bytes: int | None = None,
    ) -> OpResult:
        if offset < 1:
            return {"error": "offset must be >= 1"}
        if limit is not None and limit < 1:
            return {"error": "limit must be >= 1"}
        result = await run_sync_on_thread(
            self._helper.request,
            {
                "op": "read",
                "path": path,
                "offset": offset,
                "limit": limit,
                "max_bytes": max_bytes,
                "regular_only": regular_only,
                "byte_offset": byte_offset,
                "max_text_bytes": max_text_bytes,
            },
        )
        return cast(OpResult, result)

    async def write(self, path: str, content: str) -> OpResult:
        result = await run_sync_on_thread(
            self._helper.request,
            {
                "op": "write",
                "path": path,
                "content": content,
            },
        )
        return cast(OpResult, result)

    async def edit(
        self,
        path: str,
        *,
        old_text: str | None = None,
        new_text: str | None = None,
        edits: Sequence[EditEntry] | None = None,
    ) -> OpResult:
        result = await run_sync_on_thread(
            self._helper.request,
            {
                "op": "edit",
                "path": path,
                "oldText": old_text,
                "newText": new_text,
                "edits": list(edits) if edits is not None else None,
            },
        )
        return cast(OpResult, result)

    async def shell(
        self,
        command: str,
        timeout: int | None = None,
        max_output: int | None = None,
    ) -> OpResult:
        invalid = validate_shell_arguments(command, timeout)
        if invalid is not None:
            return invalid
        resolved_timeout = 120 if timeout is None else timeout
        from ._posix_shell_request import StandaloneShellRequest, supports_standalone_shell

        if (
            self._disposable_shell
            and supports_standalone_shell(self.sandbox)
            and not self.spec.fork
            and not self._start_in_scratch
            and self._copy_on_write_environment is None
        ):
            if max_output is not None and (not isinstance(max_output, int) or max_output < 1):
                return {"error": "max_output must be >= 1"}
            standalone = StandaloneShellRequest()
            return await run_shell_worker(
                standalone,
                functools.partial(
                    self._helper.standalone_shell,
                    command,
                    resolved_timeout if isinstance(resolved_timeout, int) else 120,
                    min(
                        max_output if max_output is not None else _MAX_TOOL_OUTPUT_CHARS, 5_000_000
                    ),
                    standalone,
                ),
            )
        request: dict[str, object] = {
            "op": "shell",
            "command": command,
            "timeout": resolved_timeout,
        }
        if max_output is not None:
            request["max_output"] = max_output
        result = await run_sync_on_thread(self._helper.request, request)
        return cast(OpResult, result)

    async def isolated_shell(
        self,
        command: str,
        timeout: int | None = None,
        max_output: int | None = None,
        *,
        launcher: str | None = None,
    ) -> OpResult:
        from ._bwrap_shell_request import BwrapShellRequest

        invalid = validate_shell_arguments(command, timeout)
        if invalid is not None:
            return invalid
        resolved_timeout = 120 if timeout is None else timeout
        if max_output is not None and (not isinstance(max_output, int) or max_output < 1):
            return {"error": "max_output must be >= 1"}
        if (
            not self._relaunch_when_stale
            or self.spec.fork
            or self._start_in_scratch
            or self._copy_on_write_environment is not None
        ):
            return {"error": "This environment does not support reusable shell requests"}
        request = BwrapShellRequest(launcher=launcher)
        return await run_shell_worker(
            request,
            functools.partial(
                self._helper.shell_request,
                command,
                resolved_timeout if isinstance(resolved_timeout, int) else 120,
                min(max_output if max_output is not None else _MAX_TOOL_OUTPUT_CHARS, 5_000_000),
                request,
            ),
        )

    def run_git(
        self, argv: list[str], cwd: Path, timeout: float
    ) -> subprocess.CompletedProcess[bytes]:
        """Use the persistent sandbox helper; callers must use a worker thread."""
        result = self._helper.request(
            {"op": "git", "argv": argv, "cwd": str(cwd), "timeout": timeout}
        )
        if result.get("timed_out"):
            raise subprocess.TimeoutExpired(["git", *argv], timeout)
        if result.get("error"):
            raise OSError(result["error"])
        return subprocess.CompletedProcess(
            ["git", *argv],
            result["returncode"],
            base64.b64decode(result["stdout"]),
            base64.b64decode(result["stderr"]),
        )

    async def delete(self, path: str, *, recursive: bool = False) -> OpResult:
        result = await run_sync_on_thread(
            self._helper.request,
            {"op": "delete", "path": path, "recursive": recursive},
        )
        return cast(OpResult, result)

    def close(self) -> None:
        self._helper.close()
        if self._owns_copy_on_write and self._copy_on_write_environment is not None:
            self._copy_on_write_environment.close()
        if self._fork_dir is not None:
            shutil.rmtree(self._fork_dir, ignore_errors=True)
            self._fork_dir = None

    def __del__(self) -> None:
        self.close()


def create_os_environment(
    spec: OSEnvSpec | None,
    *,
    copy_on_write_environment: CopyOnWriteEnvironment | None = None,
    sandbox_policy: SandboxPolicy | None = None,
    additional_read_roots: Sequence[Path] = (),
    relaunch_when_stale: bool = False,
    model_access: ClaudeModelAccess | None = None,
    disposable_shell: bool = False,
) -> OSEnvironment | None:
    """Instantiate the configured OS environment.

    :param relaunch_when_stale: Relaunch the helper before a request once a
        fresh launch would have different mounts or inherited environment
        values. Credential-proxy helpers relaunch for every request to resolve
        their sources again. A relaunch discards the helper's scratch dir.
    :param disposable_shell: Avoid loading a file helper for supported per-call
        shells. Their brokers and scratch state remain owned by that call.
    """
    if spec is None:
        return None
    if spec.type != "caller_process":
        raise NotImplementedError(f"os_env type '{spec.type}' is not implemented")

    cwd = Path(spec.cwd or os.getcwd()).resolve(strict=False)
    fork_dir: Path | None = None
    if spec.fork:
        if model_access is not None:
            original_policy = sandbox_policy or resolve_sandbox(spec, cwd)
            if original_policy.active:
                model_access.protect_sources(original_policy, cwd)
        fork_dir = Path(tempfile.mkdtemp(prefix="omnigent-fork-"))
        effective_cwd = fork_dir / "root"
        _copy_tree(cwd, effective_cwd)
        cwd = effective_cwd
    sandbox = replace(sandbox_policy) if sandbox_policy is not None else resolve_sandbox(spec, cwd)
    if additional_read_roots:
        sandbox = with_additional_read_roots(sandbox, list(additional_read_roots))
    if spec.start_in_scratch and not sandbox.active:
        raise ValueError(
            "os_env.start_in_scratch requires an active sandbox; "
            f"resolved sandbox type {sandbox.backend_type!r} is inactive"
        )
    shell_path = shutil.which("bash") or shutil.which("sh")
    if shell_path is None:
        # No POSIX shell on PATH. On Windows fall back to cmd.exe; elsewhere
        # keep the historical /bin/sh default.
        shell_path = os.environ.get("COMSPEC", "cmd.exe") if IS_WINDOWS else "/bin/sh"
    egress_rules = spec.sandbox.egress_rules if spec.sandbox else None
    egress_allow_private = (
        spec.sandbox.egress_allow_private_destinations if spec.sandbox else False
    )
    environment = CallerProcessOSEnvironment(
        spec=spec,
        cwd=cwd,
        sandbox=sandbox,
        shell_path=shell_path,
        _copy_on_write_environment=copy_on_write_environment,
        _fork_dir=fork_dir,
        _start_in_scratch=spec.start_in_scratch,
        _egress_rules=egress_rules,
        _egress_allow_private_destinations=egress_allow_private,
        _relaunch_when_stale=relaunch_when_stale,
        _disposable_shell=disposable_shell,
    )
    if model_access is not None:
        environment.isolate_model_credentials(model_access)
    return environment


def default_os_env_spec_for_type(env_type: str) -> OSEnvSpec:
    """Build a default OSEnvSpec for string shorthand config."""
    if env_type != "caller_process":
        raise NotImplementedError(f"os_env type '{env_type}' is not implemented")
    return OSEnvSpec(type="caller_process")


# Descriptor-relative copies require dir_fd and fd support.
_NOFOLLOW_COPY_SUPPORTED = (
    all(fn in os.supports_dir_fd for fn in (os.open, os.stat, os.readlink, os.mkdir, os.symlink))
    and os.listdir in os.supports_fd
    and os.chmod in os.supports_fd
    and os.utime in os.supports_fd
    and hasattr(os, "O_NOFOLLOW")
    and hasattr(os, "O_DIRECTORY")
)
_COPY_DIR_FLAGS = os.O_RDONLY | getattr(os, "O_DIRECTORY", 0) | getattr(os, "O_CLOEXEC", 0)
_COPY_READ_FLAGS = (
    os.O_RDONLY
    | getattr(os, "O_NOFOLLOW", 0)
    | getattr(os, "O_NONBLOCK", 0)
    | getattr(os, "O_CLOEXEC", 0)
)
_COPY_WRITE_FLAGS = (
    os.O_WRONLY
    | os.O_CREAT
    | os.O_EXCL
    | getattr(os, "O_NOFOLLOW", 0)
    | getattr(os, "O_CLOEXEC", 0)
)
_COPY_BUFFER_BYTES = 1024 * 1024
# Linux sendfile copies between two regular files in the kernel, as copytree does. Not used
# elsewhere: macOS sendfile needs a socket.
_SENDFILE_COPY = sys.platform.startswith("linux") and hasattr(os, "sendfile")
_SENDFILE_CHUNK_BYTES = 64 * 1024 * 1024


def _copy_tree(src: Path, dst: Path) -> None:
    """Copy a directory tree, copying symlinks as links and never following one.

    Contents, permission bits and times are copied; extended attributes and
    file flags are not. Special files are refused.

    :param src: Existing source directory, already resolved.
    :param dst: Destination directory; must not exist.
    :raises shutil.Error: When an entry is special or changes during the copy.
    :raises OSError: When the source cannot be read or *dst* cannot be created.
    """
    if not _NOFOLLOW_COPY_SUPPORTED:
        shutil.copytree(str(src), str(dst), symlinks=True)
        return
    src_fd = os.open(src, _COPY_DIR_FLAGS | os.O_NOFOLLOW)
    try:
        src_stat = os.fstat(src_fd)
        os.mkdir(dst, 0o700)
        dst_fd = os.open(dst, _COPY_DIR_FLAGS | os.O_NOFOLLOW)
        try:
            _copy_dir_contents(src_fd, dst_fd, src, dst)
            _copy_fd_metadata(src_stat, dst_fd)
        finally:
            os.close(dst_fd)
    finally:
        os.close(src_fd)


def _copy_dir_contents(src_fd: int, dst_fd: int, src_path: Path, dst_path: Path) -> None:
    """Copy every entry of the directory *src_fd* into the empty directory *dst_fd*.

    :param src_fd: Descriptor of the source directory.
    :param dst_fd: Descriptor of the destination directory.
    :param src_path: Path of *src_fd*, for error messages only.
    :param dst_path: Path of *dst_fd*, for error messages only.
    :raises shutil.Error: When an entry cannot be copied, naming its source and destination.
    """
    try:
        names = sorted(os.listdir(src_fd))
    except OSError as exc:
        raise shutil.Error([(str(src_path), str(dst_path), str(exc))]) from exc
    for name in names:
        try:
            _copy_dir_entry(name, src_fd, dst_fd, src_path, dst_path)
        except shutil.Error:
            raise
        except OSError as exc:
            # The descriptor calls only know the entry name; say where it was.
            raise shutil.Error([(str(src_path / name), str(dst_path / name), str(exc))]) from exc


def _copy_dir_entry(name: str, src_fd: int, dst_fd: int, src_path: Path, dst_path: Path) -> None:
    """Copy the entry *name* of the directory *src_fd* into the directory *dst_fd*."""
    entry_stat = os.stat(name, dir_fd=src_fd, follow_symlinks=False)
    mode = entry_stat.st_mode
    if stat.S_ISLNK(mode):
        os.symlink(os.readlink(name, dir_fd=src_fd), name, dir_fd=dst_fd)
        if os.utime in os.supports_follow_symlinks:
            os.utime(
                name,
                ns=(entry_stat.st_atime_ns, entry_stat.st_mtime_ns),
                dir_fd=dst_fd,
                follow_symlinks=False,
            )
    elif stat.S_ISDIR(mode):
        child_src = _open_copy_entry(name, src_fd, entry_stat, src_path, _COPY_DIR_FLAGS)
        try:
            os.mkdir(name, 0o700, dir_fd=dst_fd)
            child_dst = os.open(name, _COPY_DIR_FLAGS | os.O_NOFOLLOW, dir_fd=dst_fd)
            try:
                _copy_dir_contents(child_src, child_dst, src_path / name, dst_path / name)
                _copy_fd_metadata(entry_stat, child_dst)
            finally:
                os.close(child_dst)
        finally:
            os.close(child_src)
    elif stat.S_ISREG(mode):
        child_src = _open_copy_entry(name, src_fd, entry_stat, src_path, 0)
        try:
            out_fd = os.open(name, _COPY_WRITE_FLAGS, 0o600, dir_fd=dst_fd)
            try:
                _copy_file_contents(child_src, out_fd, entry_stat.st_size)
                _copy_fd_metadata(entry_stat, out_fd)
            finally:
                os.close(out_fd)
        finally:
            os.close(child_src)
    else:
        raise shutil.Error(
            [(str(src_path / name), name, "special files cannot be copied into a fork")]
        )


def _copy_file_contents(in_fd: int, out_fd: int, size_hint: int) -> None:
    """Copy all of *in_fd* to *out_fd*, both regular files opened by the caller.

    Uses Linux ``sendfile`` when it works for the pair, else a read/write loop over one buffer.
    """
    if _SENDFILE_COPY:
        copied = 0
        try:
            while True:
                sent = os.sendfile(out_fd, in_fd, None, _SENDFILE_CHUNK_BYTES)
                if sent == 0:
                    return
                copied += sent
        except OSError as exc:
            # As shutil does: fall back only before any byte moved, and never on a full disk.
            if copied or exc.errno == errno.ENOSPC:
                raise
    buffer = bytearray(max(1, min(size_hint, _COPY_BUFFER_BYTES)))
    view = memoryview(buffer)
    while True:
        count = os.readv(in_fd, [buffer])
        if count == 0:
            return
        pending = view[:count]
        while pending:
            pending = pending[os.write(out_fd, pending) :]


def _open_copy_entry(
    name: str, parent_fd: int, entry_stat: os.stat_result, src_path: Path, extra_flags: int
) -> int:
    """Open *name* without following it and check it is still the ``lstat``-ed entry.

    :param name: Entry name relative to *parent_fd*.
    :param parent_fd: Descriptor of the entry's parent directory.
    :param entry_stat: The entry's ``lstat`` result.
    :param src_path: Path of *parent_fd*, for error messages only.
    :param extra_flags: Flags added to the read-only no-follow open.
    :returns: An open descriptor the caller must close.
    :raises shutil.Error: When the entry was replaced since its ``lstat``.
    """
    changed = shutil.Error([(str(src_path / name), name, "entry changed while being copied")])
    try:
        fd = os.open(name, _COPY_READ_FLAGS | extra_flags, dir_fd=parent_fd)
    except OSError as exc:
        if exc.errno in (errno.ELOOP, errno.ENOTDIR, errno.ENOENT, errno.ENXIO):
            raise changed from exc
        raise
    opened = os.fstat(fd)
    if (opened.st_dev, opened.st_ino, stat.S_IFMT(opened.st_mode)) != (
        entry_stat.st_dev,
        entry_stat.st_ino,
        stat.S_IFMT(entry_stat.st_mode),
    ):
        os.close(fd)
        raise changed
    return fd


def _copy_fd_metadata(source_stat: os.stat_result, fd: int) -> None:
    """Apply *source_stat*'s permission bits and times to the open descriptor *fd*."""
    os.chmod(fd, stat.S_IMODE(source_stat.st_mode))
    os.utime(fd, ns=(source_stat.st_atime_ns, source_stat.st_mtime_ns))


# Sandbox backends that run the helper, and so Git, inside their confinement.
_GIT_CONTAINING_SANDBOXES = frozenset({"linux_bwrap", "darwin_seatbelt"})


def _handle_helper_request(
    *,
    request: OpRequest,
    cwd: Path,
    shell_path: str,
    sandbox: SandboxPolicy,
) -> OpResult:
    op = request.get("op")
    if op == "shell_encoding":
        return {
            "encoding": "utf-8" if sys.flags.utf8_mode else locale.getencoding(),
            "locale": _shell_locale_env(os.environ),
        }
    if op == "git":
        from omnigent.runtime.filesystem_registry import (
            _LOCK_FREE_GIT_READ_OPTIONS,
            GitRepositoryNotLocated,
            _anchored_git_env,
            refine_uncontained_git_read,
            uncontained_git_read,
            uncontained_git_read_hardening_enabled,
        )

        args, target, timeout = request.get("argv"), request.get("cwd"), request.get("timeout")
        if (
            not isinstance(args, list)
            or not args
            or not all(isinstance(arg, str) for arg in args)
            or args[0] not in {"status", "diff", "show"}
            or not isinstance(target, str)
            or not isinstance(timeout, (int, float))
            or timeout <= 0
        ):
            return {"error": "Invalid Git read request"}
        try:
            git_cwd = _resolve_path(cwd, target)
            _assert_within_reach(cwd, sandbox, git_cwd, need_write=False)
            _assert_read_allowed(sandbox, git_cwd, cwd)
            options = ["--no-ext-diff", "--no-textconv"] if args[0] == "diff" else []
            argv = [
                "git",
                *_LOCK_FREE_GIT_READ_OPTIONS,
                "-c",
                "core.fsmonitor=false",
                args[0],
                *options,
                *args[1:],
            ]
            git_env = _anchored_git_env()
            if args[0] == "show":
                # Baseline reads distinguish missing HEAD paths from other Git failures.
                git_env["LC_ALL"] = "C"
            # Only an active bwrap or seatbelt sandbox contains what the repository's
            # configuration makes Git run; otherwise it would run as the session owner.
            contained = sandbox.active and sandbox.backend_type in _GIT_CONTAINING_SANDBOXES
            hardened = not contained and uncontained_git_read_hardening_enabled()
            read = (
                uncontained_git_read(args, git_cwd, timeout=timeout, env=git_env)
                if hardened
                else contextlib.nullcontext((argv, git_env, timeout))
            )
            with (
                read as (argv, git_env, read_timeout),
                tempfile.TemporaryFile() as stdout,
                tempfile.TemporaryFile() as stderr,
            ):
                started = time.monotonic()
                completed = subprocess.run(
                    argv,
                    cwd=git_cwd,
                    env=git_env,
                    stdout=stdout,
                    stderr=stderr,
                    timeout=read_timeout,
                )
                stdout.seek(0)
                stderr.seek(0)
                output, errors = (
                    stdout.read(10 * 1024 * 1024 + 1),
                    stderr.read(10 * 1024 * 1024 + 1),
                )
                if hardened and completed.returncode == 0 and len(output) <= 10 * 1024 * 1024:
                    output = refine_uncontained_git_read(
                        args,
                        output,
                        env=git_env,
                        timeout=read_timeout - (time.monotonic() - started),
                    )
            if max(len(output), len(errors)) > 10 * 1024 * 1024:
                return {"error": "Git output exceeds the 10 MiB read limit"}
            return {
                "returncode": completed.returncode,
                "stdout": base64.b64encode(output).decode("ascii"),
                "stderr": base64.b64encode(errors).decode("ascii"),
            }
        except GitRepositoryNotLocated as exc:
            return {
                "returncode": exc.completed.returncode,
                "stdout": "",
                "stderr": base64.b64encode(exc.completed.stderr[: 64 * 1024]).decode("ascii"),
            }
        except subprocess.TimeoutExpired:
            return {"timed_out": True}
        except OSError as exc:
            return {"error": str(exc)}

    if op == "read":
        raw_path = request.get("path")
        if not isinstance(raw_path, str) or not raw_path.strip():
            return {"error": "path must be a non-empty string"}
        try:
            path = _resolve_path(cwd, raw_path)
            _assert_within_reach(cwd, sandbox, path, need_write=False)
            _assert_read_allowed(sandbox, path, cwd)
        except PermissionError as exc:
            return {"error": str(exc)}
        offset_raw = request.get("offset", 1)
        offset = offset_raw if isinstance(offset_raw, int) else 1
        max_bytes_raw = request.get("max_bytes")
        max_bytes = max_bytes_raw if isinstance(max_bytes_raw, int) else None
        if request.get("regular_only"):
            if not max_bytes or max_bytes < 0 or not hasattr(os, "O_NONBLOCK"):
                return {"error": "A bounded regular-file read is unavailable"}
            try:
                descriptor = os.open(path, os.O_RDONLY | os.O_NONBLOCK)
                with os.fdopen(descriptor, "rb") as source:
                    if not stat.S_ISREG(os.fstat(source.fileno()).st_mode):
                        return {"error": "Original content requires a regular file"}
                    content = source.read(max_bytes + 1)
                if len(content) > max_bytes or b"\0" in content:
                    return {"error": "Original content exceeds the text read limit"}
                return {"content": content.decode("utf-8"), "encoding": "utf-8"}
            except (OSError, UnicodeError) as exc:
                return {"error": str(exc)}
        return _read_impl(
            path,
            offset,
            request.get("limit"),
            max_bytes=max_bytes,
            byte_offset=request.get("byte_offset"),
            max_text_bytes=request.get("max_text_bytes"),
        )

    if op == "write":
        raw_path = request.get("path")
        if not isinstance(raw_path, str) or not raw_path.strip():
            return {"error": "path must be a non-empty string"}
        try:
            path = _resolve_path(cwd, raw_path)
            _assert_within_reach(cwd, sandbox, path, need_write=True)
            _assert_write_allowed(sandbox, path)
        except PermissionError as exc:
            return {"error": str(exc)}
        # ``content`` is optional — JSON ``null`` or missing maps to an
        # empty-file write. Non-string values are rejected.
        raw_content = request.get("content")
        if raw_content is None:
            content = ""
        elif isinstance(raw_content, str):
            content = raw_content
        else:
            return {"error": "content must be a string"}
        return _write_impl(path, content)

    if op == "edit":
        raw_path = request.get("path")
        if not isinstance(raw_path, str) or not raw_path.strip():
            return {"error": "path must be a non-empty string"}
        try:
            path = _resolve_path(cwd, raw_path)
            _assert_within_reach(cwd, sandbox, path, need_write=True)
            _assert_read_allowed(sandbox, path, cwd)
            _assert_write_allowed(sandbox, path)
        except PermissionError as exc:
            return {"error": str(exc)}
        return _edit_impl(
            path,
            request.get("oldText"),
            request.get("newText"),
            request.get("edits"),
        )

    if op == "delete":
        raw_path = request.get("path")
        recursive = request.get("recursive", False)
        if not isinstance(raw_path, str) or not raw_path.strip():
            return {"error": "path must be a non-empty string", "code": "invalid_path"}
        if not isinstance(recursive, bool):
            return {"error": "recursive must be a boolean", "code": "invalid_path"}
        return _delete_impl(cwd, sandbox, raw_path, recursive=recursive)

    if op == "shell":
        command = request.get("command")
        if not isinstance(command, str) or not command.strip():
            return {"error": "command must be a non-empty string"}
        timeout_raw = request.get("timeout", 120)
        timeout = timeout_raw if isinstance(timeout_raw, int) else 120
        if timeout < 1:
            return {"error": "timeout must be >= 1"}
        max_output_raw = request.get("max_output")
        if max_output_raw is not None:
            if not isinstance(max_output_raw, int) or max_output_raw < 1:
                return {"error": "max_output must be >= 1"}
        # Cap at 5 MB to prevent context blowouts from adversarial or accidental values.
        max_output = min(
            max_output_raw if isinstance(max_output_raw, int) else _MAX_TOOL_OUTPUT_CHARS,
            5_000_000,
        )
        return _shell_impl(
            command=command,
            timeout=timeout,
            shell_path=shell_path,
            cwd=cwd,
            max_output=max_output,
        )

    return {"error": f"Unsupported os_env helper operation: {op!r}"}


def _resolve_path(cwd: Path, path: str) -> Path:
    """Resolve *path* against *cwd*, refusing a result that still contains a symlink.

    :raises PermissionError: When resolution stopped at a symlink loop and left
        a link in the result, which a later open would follow unchecked.
    """
    candidate = Path(path)
    if not candidate.is_absolute():
        candidate = cwd / candidate
    resolved = candidate.resolve(strict=False)
    if has_unresolved_symlink(str(resolved)):
        # Not the resolved path: it names where an outward symlink points.
        raise PermissionError(f"Path {path!r} could not be resolved inside the environment root")
    return resolved


def _assert_within_cwd(cwd: Path, resolved: Path) -> None:
    """Block access to paths outside the environment root.

    Runs **unconditionally** — even when the sandbox policy is
    inactive (``type: "none"``) — so symlink escapes are caught
    regardless of sandbox configuration.

    :param cwd: The environment's root working directory (already
        resolved).
    :param resolved: The fully-resolved target path (after
        ``_resolve_path``).
    :raises PermissionError: If *resolved* is not equal to or
        inside *cwd*.
    """
    resolved_cwd = cwd.resolve()
    try:
        resolved.relative_to(resolved_cwd)
    except ValueError as exc:
        raise PermissionError(
            f"Access to '{resolved}' is blocked: path is outside "
            f"the environment root '{resolved_cwd}'"
        ) from exc


def _assert_within_reach(
    cwd: Path,
    policy: SandboxPolicy,
    resolved: Path,
    *,
    need_write: bool,
) -> None:
    """Confine a file-tool op to *cwd*, extended by declared sandbox grants.

    Replaces the historical cwd-only guard at the read / write / edit sites.
    The grants come from :func:`omnigent.inner.sandbox.reachable_roots`, which
    is also what the filesystem APIs advertise as reachable, so what is
    enforced here and what a caller is told it can reach cannot drift apart.
    *resolved* is already canonicalised by :func:`_resolve_path` (symlinks
    followed, ``..`` collapsed) and every grant root is canonicalised at
    resolve time, so a symlink or ``..`` chain whose real target leaves both
    *cwd* and every grant is rejected -- the confinement boundary cannot be
    escaped by traversal.

    Precedence and grant semantics:

    - A path inside *cwd* is always permitted here (the active-sandbox
      allow-list narrowing in :func:`_assert_read_allowed` /
      :func:`_assert_write_allowed` still runs afterwards, unchanged).
    - A path OUTSIDE *cwd* is permitted only when an explicitly declared
      grant of the right kind covers it. These reuse the SAME grant shapes the
      active backends already populate -- ``read_paths`` / ``write_paths`` are
      directory roots (containment match against ``read_roots`` /
      ``write_roots``) and ``write_files`` is the single-file grant (exact
      resolved-path match); no new grant vocabulary is introduced. A **write**
      grant (``write_paths`` / ``write_files``) admits both reads and writes of
      that subtree (a writable path is readable); a **read** grant
      (``read_paths``) admits reads only -- so a read grant never confers
      write. Read grants are directory roots; a single readable file is
      expressed by rooting a ``read_paths`` entry at that file (an exact-path
      match still succeeds, but there is no ``read_files`` shape).
    - With NO grants declared, ``write_roots`` / ``write_files`` are empty and
      ``read_roots`` is ``None``: nothing outside *cwd* is permitted, byte for
      byte the previous cwd-confinement behaviour. This default-unchanged
      property is the security invariant.

    The target is resolved ONCE (by :func:`_resolve_path`) before comparison,
    so this guard shares the prior cwd-guard's TOCTOU posture: a symlink
    swapped between this check and the later open could redirect the op. That
    is unchanged by this diff -- for an ACTIVE sandbox the backend's OS-level
    mount mask stays the hard boundary, and under ``type: none`` the file tools
    were never a containment boundary anyway (the co-resident ``sys_os_shell``
    is unconfined). Widening reach to declared grants does not alter that
    posture.

    :param cwd: The environment root (resolved inside).
    :param policy: Resolved sandbox policy carrying the declared grants.
    :param resolved: Fully-resolved target path (post ``_resolve_path``).
    :param need_write: ``True`` for write / edit ops (only write grants admit
        an out-of-cwd path); ``False`` for read ops (read OR write grants
        admit).
    :raises PermissionError: If *resolved* is outside *cwd* and no grant of
        the required kind covers it.
    """
    for root in reachable_roots(cwd, policy):
        # Read grants admit reads only; write grants admit both.
        if need_write and root.access != "write":
            continue
        if root.contains(resolved):
            return
    resolved_cwd = cwd.resolve()
    kind = "write" if need_write else "read"
    raise PermissionError(
        f"Access to '{resolved}' is blocked: path is outside the "
        f"environment root '{resolved_cwd}' and no sandbox {kind} grant "
        f"covers it"
    )


def _assert_read_allowed(policy: SandboxPolicy, path: Path, cwd: Path) -> None:
    roots = policy.read_roots
    if not policy.active or roots is None:
        return
    if _is_within(path, cwd):
        return
    if any(_is_within(path, root) for root in (*roots, *policy.write_roots)):
        return
    if any(path == allowed for allowed in policy.write_files):
        return
    raise PermissionError(f"Read access to '{path}' is blocked by sandbox.")


def _assert_write_allowed(policy: SandboxPolicy, path: Path) -> None:
    if not policy.active:
        return
    if any(path == allowed for allowed in policy.write_files):
        return
    if any(_is_within(path, root) for root in policy.write_roots):
        return
    raise PermissionError(f"Write access to '{path}' is blocked by sandbox.")


_NOFOLLOW_DELETE_SUPPORTED = (
    all(fn in os.supports_dir_fd for fn in (os.open, os.stat, os.unlink, os.rmdir))
    and hasattr(os, "O_NOFOLLOW")
    and hasattr(os, "O_DIRECTORY")
)
# ``O_PATH`` (Linux) and ``O_SEARCH`` (macOS 13+, BSDs) need only search
# permission. Older kernels may ignore ``O_SEARCH`` and require read permission.
_DIR_TRAVERSE_FLAGS = (
    (getattr(os, "O_PATH", 0) or getattr(os, "O_SEARCH", 0) or os.O_RDONLY)
    | getattr(os, "O_DIRECTORY", 0)
    | getattr(os, "O_CLOEXEC", 0)
)


def _delete_impl(cwd: Path, sandbox: SandboxPolicy, raw_path: str, *, recursive: bool) -> OpResult:
    """Remove the entry *raw_path* names, confined like a write and never followed.

    The parent is resolved and the entry must be within write reach, exactly as
    for ``write``; the leaf itself is not resolved, so deleting a symlink removes
    the link rather than its target. The resolved parent is then reopened one
    component at a time with ``O_NOFOLLOW`` from the grant that admitted it, so
    a directory swapped for a symlink after the check is refused, and the leaf
    is removed relative to that descriptor. A non-recursive directory delete is
    a single ``rmdir``, which refuses a non-empty directory atomically. Deletion
    is refused if safe traversal is unavailable or a parent cannot be opened.

    :param cwd: The environment root.
    :param sandbox: Resolved sandbox policy carrying the declared grants.
    :param raw_path: Path to remove, relative to *cwd*.
    :param recursive: Also remove a directory's contents.
    :returns: ``{"deleted": True, "type": ..., "bytes_deleted": ...}``, or
        ``{"error": ..., "code": ...}`` with code ``invalid_path``,
        ``not_found``, ``directory_not_empty``, ``permission_denied`` or
        ``delete_failed``.
    """
    if "\x00" in raw_path:
        return {"error": "Path contains NUL bytes", "code": "invalid_path"}
    parent_raw, name = os.path.split(os.path.normpath(raw_path))
    if name in ("", ".", ".."):
        return {
            "error": f"Path {raw_path!r} does not name a deletable entry",
            "code": "invalid_path",
        }
    try:
        parent = _resolve_path(cwd, parent_raw or ".")
        entry = parent / name
        _assert_within_reach(cwd, sandbox, entry, need_write=True)
    except PermissionError:
        # Not str(exc): that names where an outward symlink points.
        return {"error": f"Path {raw_path!r} escapes the environment root", "code": "invalid_path"}
    resolved_cwd = cwd.resolve()
    if resolved_cwd.is_relative_to(entry):
        return {
            "error": "Cannot delete the environment root or a directory containing it",
            "code": "invalid_path",
        }
    try:
        _assert_write_allowed(sandbox, entry)
    except PermissionError:
        return {
            "error": f"Write access to {raw_path!r} is blocked by sandbox",
            "code": "permission_denied",
        }
    anchor = _delete_anchor(cwd, sandbox, parent, entry)
    if anchor is None:
        return {"error": f"Cannot delete the reachable root {raw_path!r}", "code": "invalid_path"}
    try:
        return _delete_beneath(*anchor, name, recursive=recursive)
    except OSError as exc:
        if exc.errno in (errno.ENOENT, errno.ENOTDIR):
            code = "not_found"
        elif exc.errno in (errno.ENOTEMPTY, errno.EEXIST):
            code = "directory_not_empty"
        elif exc.errno in (errno.EACCES, errno.EPERM, errno.EROFS):
            code = "permission_denied"
        else:
            code = "delete_failed"
        return {"error": str(exc), "code": code}


def _delete_anchor(
    cwd: Path, sandbox: SandboxPolicy, parent: Path, entry: Path
) -> tuple[Path, tuple[str, ...]] | None:
    """Pick the trusted directory a delete walks from.

    :param cwd: The environment root.
    :param sandbox: Resolved sandbox policy carrying the declared grants.
    :param parent: Resolved parent of the entry.
    :param entry: The entry, parent resolved and leaf not.
    :returns: ``(base, parts)``: a write grant to open by path and the
        components from it down to *parent*, or ``None`` when *entry* is a
        grant root whose parent no grant covers.
    """
    for root in reachable_roots(cwd, sandbox):
        if root.access != "write":
            continue
        if root.kind == "tree" and root.contains(parent):
            return root.path, parent.relative_to(root.path).parts
        if root.kind == "file" and root.path == entry:
            return parent, ()
    return None


def _delete_beneath(base: Path, parts: Sequence[str], name: str, *, recursive: bool) -> OpResult:
    """Remove *name* inside *base*/*parts*, refusing any symlinked component.

    Refuse deletion when descriptor traversal is unavailable or a directory
    cannot be opened. Falling back to a checked pathname would allow a replaced
    intermediate directory to redirect the removal.

    :param base: Directory to open by path.
    :param parts: Components from *base* to the entry's parent.
    :param name: The entry's final component.
    :param recursive: Also remove a directory's contents.
    :returns: The delete result in :func:`_delete_impl`'s shape.
    :raises OSError: When a component or the entry cannot be removed.
    """
    if not _NOFOLLOW_DELETE_SUPPORTED:
        return {
            "error": "Safe directory traversal is unavailable on this platform",
            "code": "permission_denied",
        }
    fd = os.open(base, _DIR_TRAVERSE_FLAGS)
    try:
        for part in parts:
            try:
                next_fd = os.open(part, _DIR_TRAVERSE_FLAGS | os.O_NOFOLLOW, dir_fd=fd)
            except OSError as exc:
                if exc.errno in (errno.ELOOP, errno.ENOTDIR) and stat.S_ISLNK(
                    os.stat(part, dir_fd=fd, follow_symlinks=False).st_mode
                ):
                    return {
                        "error": f"{part!r} became a symbolic link during the delete",
                        "code": "invalid_path",
                    }
                raise
            os.close(fd)
            fd = next_fd
        return _delete_leaf(name, fd, recursive=recursive)
    finally:
        os.close(fd)


def _delete_leaf(name: str, dir_fd: int, *, recursive: bool) -> OpResult:
    """Remove *name* without following it.

    :param name: Entry to remove, relative to *dir_fd*.
    :param dir_fd: Descriptor of the entry's parent.
    :param recursive: Also remove a directory's contents.
    :returns: The delete result in :func:`_delete_impl`'s shape.
    :raises OSError: When the entry cannot be removed.
    """
    st = os.stat(name, dir_fd=dir_fd, follow_symlinks=False)
    if stat.S_ISDIR(st.st_mode):
        if not recursive:
            os.rmdir(name, dir_fd=dir_fd)
        elif shutil.rmtree.avoids_symlink_attacks:
            shutil.rmtree(name, dir_fd=dir_fd)
        else:
            return {"error": "Recursive delete is not symlink-safe here", "code": "delete_failed"}
        entry_type = "directory"
    else:
        os.unlink(name, dir_fd=dir_fd)
        if stat.S_ISLNK(st.st_mode):
            entry_type = "symlink"
        elif stat.S_ISREG(st.st_mode):
            entry_type = "file"
        else:
            entry_type = "other"
    return {
        "deleted": True,
        "type": entry_type,
        "bytes_deleted": st.st_size if entry_type == "file" else None,
    }


# Bytes sampled to classify a file as text vs binary. A NUL byte or an invalid
# UTF-8 sequence in this prefix marks the file binary (the same prefix-sniff
# heuristic git uses), so a multi-MB binary is never read in full just to find
# out it is not text.
_BINARY_SNIFF_BYTES = 8192


def _is_binary_file(path: Path) -> bool:
    """Classify *path* as binary by inspecting only its first chunk.

    Reads at most :data:`_BINARY_SNIFF_BYTES` and reports binary when those
    bytes contain a NUL or are not valid UTF-8. The NUL check matters because
    ``\x00`` *is* valid UTF-8, so a UTF-16/NUL-laden file would otherwise be
    misread as text; checking for it explicitly matches git's heuristic. An
    incremental decoder is used with ``final=False`` so a multi-byte character
    straddling the chunk boundary is treated as *incomplete* (text), not
    invalid (binary).

    :param path: Absolute path of the file to classify.
    :returns: ``True`` if the prefix contains a NUL or is not decodable UTF-8.
    """
    with path.open("rb") as fh:
        prefix = fh.read(_BINARY_SNIFF_BYTES)
    if b"\x00" in prefix:
        return True
    try:
        codecs.getincrementaldecoder("utf-8")("strict").decode(prefix, final=False)
    except UnicodeDecodeError:
        return True
    return False


def _read_binary_impl(path: Path, max_bytes: int | None) -> OpResult:
    """Read a binary file as base64, bounded by *max_bytes*.

    Only ``stat`` (for the total size) and at most *max_bytes* are read
    from disk, so a large file neither saturates memory nor inflates IPC.

    :param path: Absolute path of the binary file.
    :param max_bytes: Byte cap. ``None`` returns a descriptor only (the
        agent ``sys_os_read`` path); a positive int inlines up to that many
        base64-encoded bytes (the filesystem-service path).
    :returns: An :class:`OpResult` with ``encoding="base64"`` (see
        :func:`_read_impl`).
    """
    total = path.stat().st_size
    if max_bytes is None:
        # Agent tool path: return a descriptor only — inlining base64 the
        # model cannot use would waste (and risk saturating) the context.
        return {
            "path": str(path),
            "encoding": "base64",
            "content": "",
            "total_bytes": total,
            # Not truncated — the content was deliberately not inlined.
            "truncated": False,
            "note": (
                f"Binary file not inlined ({total} bytes). "
                "View or download it via the file viewer."
            ),
        }
    with path.open("rb") as fh:
        payload = fh.read(max_bytes)
    return {
        "path": str(path),
        "content": base64.b64encode(payload).decode("ascii"),
        "encoding": "base64",
        "total_bytes": total,
        "returned_bytes": len(payload),
        "truncated": len(payload) < total,
    }


def _read_impl(
    path: Path,
    offset: int,
    limit: JsonValue,
    max_bytes: int | None = None,
    byte_offset: JsonValue = None,
    max_text_bytes: JsonValue = None,
) -> OpResult:
    """
    Read a file as UTF-8 text, or as base64-encoded bytes when it is binary.

    The file's first chunk is sniffed for UTF-8 validity (see
    :func:`_is_binary_file`). Files that look like text are read and returned
    with the usual line-oriented ``offset``/``limit`` windowing.

    ``max_bytes`` bounds the raw prefix read from disk, for callers that
    preview or download files: text is decoded from at most that many bytes
    (dropping an incomplete trailing UTF-8 character), and binary content is
    inlined as base64. It is not combined with ``byte_offset`` or
    ``max_text_bytes``, which serve the agent read path.

    For binary files the behaviour depends on ``max_bytes``:

    * ``None`` (the default, used by the agent ``sys_os_read`` tool) — the
      base64 payload is **not** inlined. A model cannot decode base64, and a
      multi-MB blob would saturate the context window, so only a descriptor
      (``total_bytes`` + a ``note``) is returned.
    * a positive int (used by the filesystem service that feeds the web
      viewer / downloads) — up to that many raw bytes are base64-encoded and
      returned, with ``truncated`` set when the file was larger.

    :param path: Absolute path of the file to read.
    :param offset: 1-based line number to start reading from (text only).
    :param limit: Maximum number of lines to return, or ``None`` for no
        limit (return all lines from *offset* to end of file).  Callers
        that want the default agent-tool cap should pass
        :data:`_DEFAULT_READ_LIMIT` explicitly.  Ignored for binary files.
    :param max_bytes: Raw prefix bound for preview callers. ``None`` reads
        the whole text file and returns a descriptor only for binary files.
    :param byte_offset: 0-based byte position in the file to resume a text
        read from, as reported by ``next_byte_offset``. Replaces *offset*.
    :param max_text_bytes: Cap on the text bytes one read returns, applied
        after line windowing (see :func:`_read_text_window`).
    :returns: For text, an :class:`OpResult` with ``encoding="utf-8"``,
        ``content``, ``offset``, ``limit``, ``returned_lines``, and
        ``total_lines`` (unknown when prefix-truncated), and ``truncated``.
        For binary, ``encoding="base64"``, ``total_bytes``,
        ``truncated`` and either ``content`` (the base64 string, byte-capped
        callers) or a ``note`` (descriptor-only callers).
    """
    if offset < 1:
        return {"error": "offset must be >= 1"}
    if limit is not None:
        if not isinstance(limit, int) or limit < 1:
            return {"error": "limit must be >= 1"}
    if max_bytes is not None and max_bytes < 1:
        return {"error": "max_bytes must be >= 1"}
    if byte_offset is not None:
        if isinstance(byte_offset, bool) or not isinstance(byte_offset, int) or byte_offset < 0:
            return {"error": "byte_offset must be an integer >= 0"}
        if offset != 1:
            return {"error": "Pass either offset or byte_offset, not both"}
    if max_text_bytes is not None:
        if (
            isinstance(max_text_bytes, bool)
            or not isinstance(max_text_bytes, int)
            or max_text_bytes < 1
        ):
            return {"error": "max_text_bytes must be >= 1"}
    if max_bytes is not None and (byte_offset is not None or max_text_bytes is not None):
        return {"error": "max_bytes cannot be combined with byte_offset or max_text_bytes"}

    if _is_binary_file(path):
        return _read_binary_impl(path, max_bytes)

    truncated = False
    try:
        if max_bytes is None:
            raw = path.read_bytes()
            text = raw.decode("utf-8", errors="strict")
        else:
            with path.open("rb") as fh:
                raw = fh.read(max_bytes + 1)
            truncated = len(raw) > max_bytes
            text = codecs.getincrementaldecoder("utf-8")("strict").decode(
                raw[:max_bytes], final=not truncated
            )
    except UnicodeDecodeError:
        # The sniffed prefix decoded cleanly but bytes further in did not (a
        # file that is text up front and binary later). Fall back to the binary
        # path so we never return garbled text.
        return _read_binary_impl(path, max_bytes)

    if max_bytes is None:
        return _read_text_window(path, raw, text, offset, limit, byte_offset, max_text_bytes)

    lines = text.splitlines(keepends=True)
    start = offset - 1
    effective_limit = len(lines) if limit is None else limit
    resolved_limit = min(len(lines), start + effective_limit)
    content = "".join(lines[start:resolved_limit])
    return {
        "path": str(path),
        "content": content,
        "encoding": "utf-8",
        "offset": offset,
        "limit": effective_limit,
        "returned_lines": max(0, resolved_limit - start),
        "total_lines": None if truncated else len(lines),
        "truncated": truncated,
    }


def _is_utf8_continuation(byte: int) -> bool:
    """:returns: Whether *byte* continues a multi-byte UTF-8 character."""
    return byte & 0xC0 == 0x80


def _cut_text_at_byte_cap(text: str, cap: int) -> str:
    """Return the longest prefix of *text* within *cap* UTF-8 bytes.

    The cut lands on a character boundary and never between ``\r`` and
    ``\n``. At least one character is returned so paging always advances.

    :param text: Text longer than *cap* bytes when encoded.
    :param cap: Byte budget, ``>= 1``.
    :returns: The prefix to return.
    """
    encoded = text.encode("utf-8")
    cut = cap
    while cut > 0 and _is_utf8_continuation(encoded[cut]):
        cut -= 1
    if cut == 0:
        # The first character alone exceeds the cap; return it whole.
        cut = 1
        while cut < len(encoded) and _is_utf8_continuation(encoded[cut]):
            cut += 1
    if encoded[cut - 1 : cut + 1] == b"\r\n":
        cut = cut - 1 if cut > 1 else cut + 1
    return encoded[:cut].decode("utf-8")


def _read_text_window(
    path: Path,
    raw: bytes,
    text: str,
    offset: int,
    limit: int | None,
    byte_offset: int | None,
    max_text_bytes: int | None,
) -> OpResult:
    """Window a whole decoded text file by lines, then cap the result's bytes.

    Lines are taken from line *offset*, or from the line holding *byte_offset*
    (starting mid-line when it does), up to *limit* lines. When
    *max_text_bytes* would be exceeded, the read stops after the last whole
    line that fits; a single line larger than the cap is cut at a UTF-8
    character boundary instead. A capped result carries ``next_byte_offset``
    (and ``next_offset`` when it ended on a line boundary) to continue from.
    Byte positions, ``byte_offset`` and ``returned_bytes`` count the file's raw
    bytes; returned content translates ``\r\n`` and ``\r`` to ``\n`` as a
    universal-newline text read does. A line that would overflow the cap is left
    whole for the next call, so ordinary files keep resuming on line boundaries.

    :param raw: The file's bytes.
    :param text: *raw* decoded as UTF-8.
    :returns: The text :class:`OpResult`.
    """
    lines = text.splitlines(keepends=True)
    if byte_offset is None:
        start_line = offset - 1
        lead_trim = 0
    else:
        if byte_offset > len(raw):
            size = len(raw)
            return {
                "error": f"byte_offset {byte_offset} is past the end of the file ({size} bytes)"
            }
        if byte_offset < len(raw) and _is_utf8_continuation(raw[byte_offset]):
            return {"error": f"byte_offset {byte_offset} is inside a UTF-8 character"}
        if byte_offset > 0 and raw[byte_offset - 1 : byte_offset + 1] == b"\r\n":
            return {"error": f"byte_offset {byte_offset} splits a CRLF line ending"}
        start_char = len(raw[:byte_offset].decode("utf-8"))
        start_line, lead_trim, line_start = len(lines), 0, 0
        for index, line in enumerate(lines):
            if start_char < line_start + len(line):
                start_line, lead_trim = index, start_char - line_start
                break
            line_start += len(line)

    effective_limit = len(lines) if limit is None else limit
    pieces = lines[start_line : start_line + effective_limit]
    if pieces and lead_trim:
        pieces[0] = pieces[0][lead_trim:]

    returned: list[str] = []
    returned_bytes = 0
    capped = False
    cut_mid_line = False
    for piece in pieces:
        size = len(piece.encode("utf-8"))
        if max_text_bytes is not None and returned_bytes + size > max_text_bytes:
            capped = True
            if not returned:
                piece = _cut_text_at_byte_cap(piece, max_text_bytes)
                returned.append(piece)
                returned_bytes += len(piece.encode("utf-8"))
                cut_mid_line = True
            break
        returned.append(piece)
        returned_bytes += size

    content = "".join(returned).replace("\r\n", "\n").replace("\r", "\n")
    result: dict[str, JsonValue] = {
        "path": str(path),
        "content": content,
        "encoding": "utf-8",
        "offset": start_line + 1,
        "limit": effective_limit,
        "returned_lines": len(returned),
        "total_lines": len(lines),
        "truncated": capped,
    }
    if byte_offset is None and not capped:
        return result
    start_byte = (
        byte_offset
        if byte_offset is not None
        else len("".join(lines[:start_line]).encode("utf-8"))
    )
    result["byte_offset"] = start_byte
    result["returned_bytes"] = returned_bytes
    if capped:
        next_byte_offset = start_byte + returned_bytes
        result["next_byte_offset"] = next_byte_offset
        last_line = start_line + len(returned)
        if cut_mid_line:
            result["note"] = (
                f"Text capped at {max_text_bytes} bytes partway through line {last_line}. "
                f"Continue with byte_offset={next_byte_offset}."
            )
        else:
            result["next_offset"] = last_line + 1
            result["note"] = (
                f"Text capped at {max_text_bytes} bytes after line {last_line}. "
                f"Continue with offset={last_line + 1}."
            )
    return result


def _write_impl(path: Path, content: str) -> OpResult:
    path.parent.mkdir(parents=True, exist_ok=True)
    existed = path.exists()
    path.write_text(content, encoding="utf-8")
    return {
        "path": str(path),
        "bytes_written": len(content.encode("utf-8")),
        "created": not existed,
    }


def _edit_impl(
    path: Path,
    old_text: JsonValue,
    new_text: JsonValue,
    edits: JsonValue,
) -> OpResult:
    original = path.read_text(encoding="utf-8", errors="replace")
    try:
        replacements = _normalize_edits(
            old_text if isinstance(old_text, str) else None,
            new_text if isinstance(new_text, str) else None,
            edits,
        )
    except ValueError as exc:
        return {"error": str(exc)}

    updated = original
    applied = 0
    for edit in replacements:
        before = edit["oldText"]
        after = edit["newText"]
        count = updated.count(before)
        if count == 0:
            return {"error": f"Could not find oldText in '{path}': {before[:80]!r}"}
        if count > 1:
            return {
                "error": (
                    f"oldText matched {count} locations in '{path}'; provide a more specific edit."
                )
            }
        updated = updated.replace(before, after, 1)
        applied += 1

    path.write_text(updated, encoding="utf-8")
    return {
        "path": str(path),
        "replacements": applied,
        "bytes_written": len(updated.encode("utf-8")),
    }


def _truncate_output(
    text: str, label: str, limit: int = _MAX_TOOL_OUTPUT_CHARS, *, omitted: int = 0
) -> str:
    """
    Truncate a tool output field to ``limit`` characters.

    Appends a notice so the model knows the content was cut rather than
    silently presenting a partial view as the full output.

    :param text: The raw output string to potentially truncate.
    :param label: Human-readable field name for the truncation notice,
        e.g. ``"stdout"``.
    :param limit: Maximum number of characters to return. Defaults to
        :data:`_MAX_TOOL_OUTPUT_CHARS`.
    :param omitted: Characters already discarded while draining the process pipes.
    :returns: The original string if within the limit, otherwise the
        first ``limit`` characters followed by a ``"[truncated: ...]"``
        sentinel.
    """
    if len(text) <= limit and not omitted:
        return text
    truncated = text[:limit]
    dropped = max(0, len(text) - limit) + omitted
    return (
        truncated + f"\n[{label} truncated: {dropped:,} characters omitted."
        " Use a more targeted command to see the full output.]"
    )


def _shell_impl(
    *,
    command: str,
    timeout: int,
    shell_path: str,
    cwd: Path,
    max_output: int = _MAX_TOOL_OUTPUT_CHARS,
) -> OpResult:
    """
    Execute a shell command and return its output.

    :param command: The shell command to run.
    :param timeout: Maximum seconds to wait before killing the command.
    :param shell_path: Absolute path to the shell binary, e.g. ``"/bin/bash"``.
    :param cwd: Working directory for the command.
    :param max_output: Maximum characters to return per output field
        (``stdout`` and ``stderr`` each). Defaults to
        :data:`_MAX_TOOL_OUTPUT_CHARS`.
    :returns: An :class:`OpResult` dict with ``stdout``, ``stderr``,
        ``exit_code``, ``timed_out``, ``shell``, and ``cwd`` fields.
        ``stdout`` and ``stderr`` are each truncated to ``max_output``
        characters.
    """
    argv = _shell_argv(shell_path, command)
    try:
        completed = run_isolated(
            argv,
            cwd=str(cwd),
            env=_child_shell_env(),
            stdin=subprocess.DEVNULL,
            text=True,
            capture_output=True,
            timeout=timeout,
        )
    except subprocess.TimeoutExpired as exc:
        # ``subprocess.TimeoutExpired.stdout``/``stderr`` are ``str | bytes
        # | None`` from the stdlib; widening the op result at this boundary
        # would leak ``None`` into a JSON-serialized field that downstream
        # consumers treat as a plain string.
        stdout = exc.stdout if isinstance(exc.stdout, str) else ""
        stderr = exc.stderr if isinstance(exc.stderr, str) else ""
        return _shell_result(
            stdout=stdout,
            stderr=stderr,
            exit_code=None,
            timed_out=True,
            timeout=timeout,
            shell_path=shell_path,
            cwd=cwd,
            max_output=max_output,
        )
    except OSError as exc:
        return {"error": f"Failed to run shell command: {exc}"}

    return _shell_result(
        stdout=completed.stdout,
        stderr=completed.stderr,
        exit_code=completed.returncode,
        timed_out=False,
        timeout=timeout,
        shell_path=shell_path,
        cwd=cwd,
        max_output=max_output,
    )


def _shell_request_result(
    completed: ShellRequestResult, *, timeout: int, max_output: int, shell_path: str, cwd: Path
) -> OpResult:
    if completed.encoding is None:
        raise OSError("Shell request did not identify its output encoding")
    if not isinstance(completed.stdout, CapturedOutput) or not isinstance(
        completed.stderr, CapturedOutput
    ):
        raise OSError("Shell request did not bound its output")
    stdout, stderr = completed.stdout, completed.stderr
    decoding_error = stdout.decoding_error or stderr.decoding_error
    if decoding_error is not None:
        if not completed.timed_out:
            return {"error": f"os_env helper exception: {decoding_error}"}
        stdout = stderr = CapturedOutput("")
    detail = ""
    if not completed.timed_out and completed.exit_code != 0:
        detail = next(
            (
                _truncate_output(value.text, label, max_output, omitted=value.omitted).strip()
                for label, value in (("stderr", stderr), ("stdout", stdout))
                if value.nonblank or value.text.strip()
            ),
            "",
        )
    return _shell_result(
        stdout=stdout.text,
        stderr=stderr.text,
        stdout_omitted=stdout.omitted,
        stderr_omitted=stderr.omitted,
        error_detail=detail,
        exit_code=completed.exit_code,
        timed_out=completed.timed_out,
        timeout=timeout,
        shell_path=shell_path,
        cwd=cwd,
        max_output=max_output,
    )


def _shell_result(
    *,
    stdout: str,
    stderr: str,
    exit_code: int | None,
    timed_out: bool,
    timeout: int,
    shell_path: str,
    cwd: Path,
    max_output: int,
    stdout_omitted: int = 0,
    stderr_omitted: int = 0,
    error_detail: str | None = None,
) -> OpResult:
    result: OpResult = {
        "stdout": _truncate_output(stdout, "stdout", max_output, omitted=stdout_omitted),
        "stderr": _truncate_output(stderr, "stderr", max_output, omitted=stderr_omitted),
        "exit_code": exit_code,
        "timed_out": timed_out,
        "shell": shell_path,
        "cwd": str(cwd),
    }
    if timed_out:
        result["error"] = f"Command timed out after {timeout} seconds"
    elif exit_code != 0:
        detail = error_detail if error_detail is not None else stderr.strip() or stdout.strip()
        if detail:
            result["error"] = f"Command exited with status {exit_code}: {detail}"
        else:
            result["error"] = f"Command exited with status {exit_code}"
    return result


def _normalize_edits(
    old_text: str | None,
    new_text: str | None,
    edits: JsonValue,
) -> list[EditEntry]:
    if edits is not None and (old_text is not None or new_text is not None):
        raise ValueError("Provide either oldText/newText or edits, not both")
    if edits is not None:
        if not isinstance(edits, list):
            raise ValueError("edits must be an array of {oldText, newText} objects")
        normalized: list[EditEntry] = []
        for edit in edits:
            if not isinstance(edit, dict):
                raise ValueError("Each edit must be an object")
            old_value = edit.get("oldText")
            new_value = edit.get("newText")
            if not isinstance(old_value, str) or not isinstance(new_value, str):
                raise ValueError("Each edit must contain string oldText and newText")
            normalized.append({"oldText": old_value, "newText": new_value})
        return normalized
    if old_text is None or new_text is None:
        raise ValueError("edit requires oldText/newText or edits")
    return [{"oldText": old_text, "newText": new_text}]


def _is_within(path: Path, root: Path) -> bool:
    try:
        path.relative_to(root)
        return True
    except ValueError:
        return False


def _shell_argv(shell_path: str, command: str) -> list[str]:
    shell_name = Path(shell_path).name.lower()
    if shell_name in ("cmd.exe", "cmd"):
        return [shell_path, "/c", command]
    if shell_name in ("powershell.exe", "powershell", "pwsh.exe", "pwsh"):
        return [shell_path, "-NoProfile", "-Command", command]
    if shell_name in ("bash", "bash.exe"):
        return [shell_path, "--noprofile", "--norc", "-c", command]
    return [shell_path, "-c", command]


def _project_root() -> Path:
    # File lives at omnigent/inner/os_env.py; climb two levels to the
    # repo root that hosts `omnigent/` as a package.
    return Path(__file__).resolve().parents[2]


def _same_path(entry: str, root: Path) -> bool:
    """True when ``entry`` names the same directory as ``root``."""
    try:
        return Path(entry).resolve() == root
    except OSError:
        return os.path.normpath(entry) == os.path.normpath(str(root))


def _child_shell_env(helper_env: Mapping[str, str] | None = None) -> dict[str, str]:
    """
    Environment for agent shell commands, minus omnigent's own package root.

    The helper prepends its project root to ``PYTHONPATH`` at spawn (see
    ``_HelperProcessClient._start_locked``) purely so ``python -m
    omnigent.inner.os_env`` can import omnigent. That entry has no business in
    the commands the agent runs: under a tool install it points at omnigent's
    ``site-packages`` and shadows the project venv's own packages on
    ``sys.path`` (e.g. a 3.12 ``pydantic_core`` failing to load under a 3.13
    project). Strip only omnigent's entry — any other ``PYTHONPATH`` the caller
    set is preserved, in order.
    """
    env = dict(os.environ if helper_env is None else helper_env)
    raw = env.get("PYTHONPATH")
    if not raw:
        return env
    root = _project_root()
    kept = [entry for entry in raw.split(os.pathsep) if not (entry and _same_path(entry, root))]
    if kept:
        env["PYTHONPATH"] = os.pathsep.join(kept)
    else:
        env.pop("PYTHONPATH", None)
    return env


def _shell_locale_env(env: Mapping[str, str]) -> dict[str, str]:
    return {
        name: value
        for name, value in env.items()
        if name in {"LANG", "LANGUAGE"} or name.startswith("LC_")
    }


def _authorize_proxy_env(env: MutableMapping[str, str], token: str | None) -> None:
    """Add broker authorization only to an in-process or FD-delivered environment."""
    if not token:
        return
    for key in ("HTTP_PROXY", "HTTPS_PROXY", "http_proxy", "https_proxy"):
        current = env.get(key)
        if not current:
            continue
        parts = urlparse(current)
        if not parts.hostname:
            continue
        netloc = f"omnigent:{token}@{parts.hostname}"
        if parts.port is not None:
            netloc += f":{parts.port}"
        env[key] = urlunparse(parts._replace(netloc=netloc))


def _read_config_from_fd(fd: int) -> JsonValue:
    """Read and JSON-decode the helper config from an inherited fd.

    Wraps the legacy "config-on-argv" path; see the matching
    parent-side code in
    :meth:`_HelperProcessClient._start_locked` for the rationale.
    The fd is fully drained (read until EOF) so the caller can close
    it immediately after — there is exactly one config payload per
    helper invocation.

    :param fd: The inherited read end of the parent-created pipe.
    :returns: Decoded JSON value (always a dict in practice).
    :raises ValueError: When the payload is not valid JSON or the
        pipe was closed before any data arrived.
    """
    chunks: list[bytes] = []
    while True:
        chunk = os.read(fd, 65536)
        if not chunk:
            break
        chunks.append(chunk)
    with contextlib.suppress(OSError):
        os.close(fd)
    raw = b"".join(chunks)
    if not raw:
        raise ValueError(
            f"os_env helper got empty config on fd {fd}; expected a "
            "JSON object written by the parent before exec."
        )
    return cast(JsonValue, json.loads(raw.decode("utf-8")))


def _read_config_from_file(path: str) -> JsonValue:
    """Read and unlink the helper config file (Windows config-delivery path).

    The parent writes the config to a file in the helper's private tmpdir when
    inherited-fd delivery is unavailable (Windows has no ``pass_fds``). Unlink
    it immediately after reading so a secret-bearing config (none on Windows
    today — egress is POSIX-only) lives on disk only momentarily.

    :param path: Absolute path to the JSON config file.
    :returns: Decoded JSON value (always a dict in practice).
    :raises ValueError: When the file is empty or not valid JSON.
    """
    config_path = Path(path)
    try:
        raw = config_path.read_bytes()
    finally:
        with contextlib.suppress(OSError):
            config_path.unlink()
    if not raw:
        raise ValueError(
            f"os_env helper got empty config file {path!r}; expected a "
            "JSON object written by the parent before spawn."
        )
    return cast(JsonValue, json.loads(raw.decode("utf-8")))


def _run_helper(config: JsonValue) -> int:
    if not isinstance(config, dict):
        raise ValueError("Invalid os_env helper config")

    cwd_value = config.get("cwd")
    shell_path_value = config.get("shell_path")
    sandbox_value = config.get("sandbox")
    if not isinstance(cwd_value, str) or not isinstance(shell_path_value, str):
        raise ValueError("Invalid os_env helper config payload")
    if not isinstance(sandbox_value, dict):
        raise ValueError("Invalid os_env helper sandbox payload")

    # S4 (security): if the parent shipped a Proxy-Authorization
    # token via the config FD, splice it into HTTP_PROXY / HTTPS_PROXY
    # NOW — before any HTTP client in the helper (or any subprocess
    # we later spawn) reads those env vars. The token MUST NOT be
    # passed to us via env (the parent puts the token-less URL there
    # specifically so a same-UID ``ps -E`` reader gets nothing). The
    # mutation lives only in libc's in-process ``environ`` array;
    # the kernel's execve-time snapshot read by ``ps`` / ``sysctl
    # KERN_PROCARGS2`` is untouched, so the token never appears in
    # any external observer's view.
    token_value = config.get("egress_auth_token")
    if isinstance(token_value, str) and token_value:
        _authorize_proxy_env(os.environ, token_value)

    cwd = Path(cwd_value)
    os.chdir(cwd)

    sandbox = SandboxPolicy.from_jsonable(sandbox_value)
    activate_sandbox(sandbox)

    handled = 0
    for line in sys.stdin:
        line = line.strip()
        if not line:
            continue
        try:
            request = json.loads(line)
            if not isinstance(request, dict):
                raise ValueError("helper requests must be JSON objects")
            response = _handle_helper_request(
                request=request,
                cwd=cwd,
                shell_path=shell_path_value,
                sandbox=sandbox,
            )
        except Exception as exc:  # noqa: BLE001 — helper loop surfaces any error through the JSON response envelope
            response = {"error": f"os_env helper exception: {exc}"}
        handled += 1
        sys.stdout.write(json.dumps(response) + "\n")
        sys.stdout.flush()
    if not handled:
        # A reply-less exit 0 is otherwise indistinguishable from a launcher
        # that never ran the helper.
        with contextlib.suppress(OSError, ValueError):
            sys.stderr.write("os_env helper: stdin closed before any request was received\n")
            sys.stderr.flush()
    return 0


def main(argv: list[str] | None = None) -> int:
    args = argv or sys.argv[1:]
    if not args:
        raise SystemExit("usage: python -m omnigent.inner.os_env <helper|launch> ...")

    command = args[0]
    if command == "helper":
        # Config is delivered off-band so the policy/token never lands on argv:
        # POSIX via an inherited pipe (``--config-fd N``); Windows via a private
        # file (``--config-file PATH``), since Windows has no ``pass_fds``. The
        # legacy positional ``<base64-json>`` form was removed (it leaked the
        # policy onto the command line). Reject anything else loudly so a stale
        # launcher script doesn't silently boot a helper with no config.
        if len(args) != 3 or args[1] not in ("--config-fd", "--config-file"):
            raise SystemExit(
                "usage: python -m omnigent.inner.os_env helper "
                "(--config-fd <fd> | --config-file <path>)"
            )
        if args[1] == "--config-fd":
            try:
                fd = int(args[2])
            except ValueError as exc:
                raise SystemExit(f"os_env helper: invalid --config-fd value {args[2]!r}") from exc
            config = _read_config_from_fd(fd)
        else:
            config = _read_config_from_file(args[2])
        return _run_helper(config)

    if command == "launch":
        if len(args) < 3:
            raise SystemExit(
                "usage: python -m omnigent.inner.os_env launch <sandbox> <target> [args...]"
            )
        return _run_launcher(args[1], args[2], args[3:])

    raise SystemExit(f"unknown os_env subcommand: {command}")


if __name__ == "__main__":
    raise SystemExit(main())
