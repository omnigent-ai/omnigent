"""
Kubernetes sandbox launcher.

Implements the managed-launch subset of
:class:`~omnigent.onboarding.sandboxes.base.SandboxLauncher` for an
agent-runner Job spawned on demand in a Kubernetes cluster. This module ships
in the OSS build; the official ``kubernetes`` Python client is an optional
dependency (``pip install 'omnigent[kubernetes]'``) imported lazily, so the
provider can be listed and the module probed without it.

The model is **entrypoint-as-host**: the Job's Pod template container command IS
``omnigent host``. :meth:`~KubernetesSandboxLauncher.provision` only RESERVES
the Job name (no Job yet); :meth:`~KubernetesSandboxLauncher.start_host` then
creates the Job — an init container prepares the workspace (``mkdir`` + optional
``git clone``) and the main container runs the host under a tiny PID-1 reaper,
which dials back over the existing managed launch-token tunnel. Because the host
is never started by ``exec``-ing into an already-running container, this launcher
needs no ``pods/exec`` rights and no exec transport — it implements only
``prepare`` / ``provision`` / ``start_host`` / ``resume`` / ``terminate``.

Platform notes that shape this launcher:

- **Token via Secret.** The launch token rides a per-Job Kubernetes Secret
  referenced by ``secretKeyRef`` — never the Pod spec, an exec request URI, or
  any audit-logged surface. Harness LLM credentials ride a pre-created Secret
  projected via ``envFrom`` (``sandbox.kubernetes.secret_name``).
- **Writable HOME.** The host image's WORKDIR is ``/root`` (root-owned), but
  the Pod runs as the image's non-root ``sandbox`` user (:data:`_RUN_AS_UID`)
  for least privilege, so ``$HOME`` would be unwritable. The Pod sets ``HOME``
  to :data:`_HOME_DIR`, mounts an ``emptyDir`` there shared by both containers,
  and ``fsGroup`` makes it group-writable. When the host receives a literal
  ``OMNIGENT_CONFIG_HOME``, the init container receives the same value so its
  config injection lands where the host loader reads it.
- **PID-1 reaper.** The in-sandbox host re-parents orphaned runner processes to
  PID 1, so the container command is a tiny supervisor that spawns
  ``omnigent host``, reaps any children, and forwards SIGTERM for prompt,
  graceful termination.
- **Least privilege.** ``automountServiceAccountToken: false`` keeps the runner
  SA's (absent) rights out of the sandbox, the Pod runs as a non-root user,
  drops all capabilities, and disables privilege escalation. The root
  filesystem stays writable (the host writes ``/tmp`` and ``~/.omnigent``).
- **No CLI bootstrap / port forward.** Like Modal/Daytona/Islo, the launcher
  exists for server-managed hosts only.
"""

from __future__ import annotations

import contextlib
import importlib
import logging
import os
import posixpath
import re
import shlex
import time
import uuid
from collections.abc import Mapping, Sequence
from typing import TYPE_CHECKING, ClassVar, Literal, cast

import click

from omnigent.host.identity import (
    HOST_ID_ENV_VAR,
    HOST_NAME_ENV_VAR,
    HOST_TOKEN_ENV_VAR,
)
from omnigent.host.identity_env import MANAGED_SANDBOX_ENV_VAR
from omnigent.onboarding.sandboxes.base import (
    DEFAULT_HOST_IMAGE,
    SandboxHostLauncher,
    render_host_config_write_command,
)
from omnigent.onboarding.sandboxes.types import SandboxCapabilities, clone_dir_names

if TYPE_CHECKING:
    from collections.abc import Callable

    from kubernetes import client as k8s_client

    from omnigent.onboarding.sandboxes.types import RepoWorkspace


_logger = logging.getLogger(__name__)


# ── Constants ──────────────────────────────────────────

HOST_IMAGE_ENV_VAR: str = "OMNIGENT_KUBERNETES_HOST_IMAGE"
"""Environment variable overriding
:data:`~omnigent.onboarding.sandboxes.base.DEFAULT_HOST_IMAGE` for Kubernetes
sandbox Pods (published multi-arch: amd64 + arm64)."""

NAMESPACE_ENV_VAR: str = "OMNIGENT_KUBERNETES_NAMESPACE"
"""Environment variable naming the namespace sandbox Pods are created in.
Defaults to :data:`_DEFAULT_NAMESPACE`. The ``sandbox.kubernetes.namespace``
config takes precedence."""

SANDBOX_SECRET_ENV_VAR: str = "OMNIGENT_KUBERNETES_SECRET"
"""Environment variable naming a pre-created Kubernetes ``Secret`` whose keys
are projected into every sandbox Pod via ``envFrom`` — the harness LLM
credentials and ``GIT_TOKEN``. The ``sandbox.kubernetes.secret_name`` config
takes precedence."""

SANDBOX_ENV_PASSTHROUGH_ENV_VAR: str = "OMNIGENT_KUBERNETES_SANDBOX_ENV"
"""Environment variable naming (comma-separated) the SERVER-process environment
variables whose values are injected as literal ``env`` into every sandbox Pod.
Prefer :data:`SANDBOX_SECRET_ENV_VAR` for credentials. The
``sandbox.kubernetes.env`` config takes precedence."""

SERVICE_ACCOUNT_ENV_VAR: str = "OMNIGENT_KUBERNETES_SERVICE_ACCOUNT"
"""Environment variable naming the (deliberately powerless) ServiceAccount
sandbox Pods run as. Defaults to :data:`_DEFAULT_SERVICE_ACCOUNT`. The
``sandbox.kubernetes.service_account`` config takes precedence."""

KUBECONFIG_ENV_VAR: str = "OMNIGENT_KUBERNETES_KUBECONFIG"
"""Environment variable naming an explicit kubeconfig path for the
out-of-cluster fallback. Ignored when in-cluster config loads."""

# Default namespace / ServiceAccount, matching the deploy overlay
# (deploy/kubernetes/overlays/sandbox-runners/). The default namespace is the
# DEDICATED runner namespace, where the overlay grants the server SA its scoped
# pods + secrets rights — creating runner Pods in the server namespace would 403
# and defeat the two-namespace blast-radius split.
_DEFAULT_NAMESPACE: str = "omnigent-sandboxes"
_DEFAULT_SERVICE_ACCOUNT: str = "omnigent-runner"

# Pod resource sizing. Matches the other launchers' 2 vCPU / 4 GiB ceiling; a
# low request keeps the Pod schedulable on modest nodes while the limit caps a
# runaway runner.
_SANDBOX_CPU_REQUEST: str = "500m"
_SANDBOX_CPU_LIMIT: str = "2"
_SANDBOX_MEMORY_REQUEST: str = "1Gi"
_SANDBOX_MEMORY_LIMIT: str = "4Gi"

# Default ``sizeLimit`` on the writable-HOME emptyDir. An unbounded emptyDir
# lives on the node's root filesystem (kubelet nodefs), so one sandbox that
# fills its HOME (tool caches, clones, build output) pushes the whole node into
# disk pressure and the kubelet then evicts by node-wide ranking — which can
# kill a tiny, innocent Pod to reclaim space from the offender. With a
# sizeLimit the kubelet evicts only the Pod that exceeded it. Overridable via
# ``sandbox.kubernetes.home_size_limit`` (mirrored as a default in
# omnigent.server.managed_hosts); an explicit ``null`` there restores the
# unbounded behaviour.
_HOME_SIZE_LIMIT_DEFAULT: str = "8Gi"

# Labels stamped on every managed runner Pod + its token Secret, so an operator
# (or a future reconciler) can select omnigent-managed objects for GC.
_MANAGED_BY_LABEL: str = "app.kubernetes.io/managed-by"
_MANAGED_BY_VALUE: str = "omnigent"
_ROLE_LABEL: str = "omnigent.ai/role"
_ROLE_VALUE: str = "sandbox-host"

# Optional classifier stamped on the runner Pod naming the resolved built-in
# agent the session runs, so an admission policy can select managed runners by
# agent. The value is the server-resolved agent name verbatim — a join key an
# operator writes into a policy — never a client-supplied labels spec.
_AGENT_LABEL: str = "omnigent.ai/agent"

# Kubernetes label VALUE grammar: 1–63 chars, starting and ending alphanumeric,
# with ``-``/``_``/``.`` allowed only in the interior. The agent name is stamped
# only when it already satisfies this; it is never rewritten to fit.
_LABEL_VALUE_MAX_LEN: int = 63
_LABEL_VALUE_RE = re.compile(r"[A-Za-z0-9]([A-Za-z0-9._-]*[A-Za-z0-9])?")

# Non-root identity the Pod runs as: the ``sandbox`` user/group baked into the
# official host image (deploy/docker/Dockerfile, uid/gid 1000660000). It MUST be
# a uid that EXISTS in the image's /etc/passwd — a uid with no passwd entry has
# no name, so ``whoami`` fails ("cannot find name for user ID …"), the shell
# prompt shows glibc's "I have no name!" fallback, and ``git commit`` aborts with
# "Author identity unknown" (git derives its default identity via getpwuid).
# fsGroup makes the HOME emptyDir group-writable.
_RUN_AS_UID: int = 1000660000
_RUN_AS_GID: int = 1000660000

# Writable HOME for the uid-1000 Pod (the image's /root is unwritable to it).
# A constant the launcher controls, so the workspace path is known without
# asking the sandbox. Mounted as an emptyDir shared by both containers.
_HOME_DIR: str = "/home/omnigent"

# Container names. The init container prepares the workspace; the main container
# runs the host. Single-sourced so the manifest and the log/diagnostic lookups
# name the same containers.
_CONTAINER_NAME: str = "host"
_INIT_CONTAINER_NAME: str = "workspace-prep"

# Tight pod-start budget so scheduling or image-pull failures fail fast; raise via
# ``sandbox.kubernetes.pod_ready_timeout_s`` or :data:`_POD_READY_TIMEOUT_ENV_VAR`.
# Clone time is bounded separately by _WORKSPACE_PREP_TIMEOUT_S.
_POD_READY_TIMEOUT_S: int = 90
_POD_READY_POLL_S: float = 2.0

# Env var fallback for the pod-ready wait budget, mirroring
# omnigent.onboarding.sandboxes.e2b.MAX_LIFETIME_ENV_VAR. Only consulted when
# the launcher wasn't constructed with an explicit pod_ready_timeout_s (i.e.
# sandbox.kubernetes.pod_ready_timeout_s is unset in the bundle) — the
# explicit config key always wins when both are present.
_POD_READY_TIMEOUT_ENV_VAR: str = "OMNIGENT_K8S_POD_READY_TIMEOUT_S"

# Clone budget, counted from when the init container is observed running — clone
# duration scales with the repository, not the cluster, so it is bounded apart
# from the tight pod-start budget. Override via workspace_prep_timeout_s or its env var.
_WORKSPACE_PREP_TIMEOUT_S: int = 30 * 60
_WORKSPACE_PREP_TIMEOUT_ENV_VAR: str = "OMNIGENT_K8S_WORKSPACE_PREP_TIMEOUT_S"

# Per-request client timeout for the blocking calls. Without it a stalled
# apiserver socket blocks indefinitely and the wait deadline never fires.
_POD_READY_REQUEST_TIMEOUT_S: float = 10.0

# terminate() retries a transient (timeout/connection) delete a few times before
# giving up best-effort — a delete that never lands orphans a running,
# credential-bearing Job until activeDeadlineSeconds expires.
_DELETE_MAX_ATTEMPTS: int = 3
_DELETE_BACKOFF_S: float = 1.0

_RESUME_DELETE_TIMEOUT_S: float = 120.0
_RESUME_DELETE_POLL_S: float = 1.0

# Job-level retry budget (lifetime, shared across init AND main containers).
# Under OnFailure the kubelet restart counter is monotonic for the Pod's whole
# life, so init-container retries (e.g. transient git clone failures) consume
# from the same pool as host-container crashes.  6 leaves headroom for a couple
# of init retries while still surfacing a persistently crashing host promptly.
_JOB_BACKOFF_LIMIT: int = 6

# Hard lifetime cap for a Job (seconds).  Prevents indefinitely-running
# sandboxes when no explicit terminate arrives.  7 days matches the managed
# launch-token TTL.
_JOB_ACTIVE_DEADLINE_S: int = 7 * 24 * 3600

# How long a Job's objects (and its terminated Pod) stick around after the
# Job itself reaches a terminal state (Complete or Failed), before the
# cluster garbage-collects them. Backstop for the case where nothing ever
# calls terminate() on a Job that ends on its own — a crash-loop exhausting
# backoffLimit, or activeDeadlineSeconds finally expiring — so a
# credential-bearing Pod object doesn't linger indefinitely just because
# application-level cleanup never ran. 24h leaves a window to inspect a
# failed Job's status/logs before it's swept.
_JOB_TTL_SECONDS_AFTER_FINISHED: int = 24 * 3600

# Lines of container log tail surfaced in a start-failure message (e.g. the git
# clone error from the init container).
_LOG_TAIL_LINES: int = 20

# Container ``waiting.reason`` values that are genuinely terminal — the kubelet
# will NOT self-heal them, so the start wait fast-fails rather than burning the
# budget. Deliberately EXCLUDES ImagePull* (kubelet retries cold pulls / flaps)
# and Unschedulable (autoscalers trigger scale-up by leaving Pods Pending).
_FATAL_WAITING_REASONS: frozenset[str] = frozenset(
    {"InvalidImageName", "CreateContainerConfigError", "RunContainerError"}
)

# Credential key SEGMENTS (uppercase) that mark an env-passthrough name as
# sensitive: an operator must put credentials in the envFrom Secret, not literal
# Pod env (which lands in the Pod spec / etcd). A name matches iff one of its
# ``_``-delimited segments is in this set — so ``MONKEY`` / ``KEYBOARD`` do not.
_SENSITIVE_KEY_SEGMENTS: frozenset[str] = frozenset(
    {"TOKEN", "KEY", "SECRET", "PASSWORD", "CREDENTIAL", "CREDENTIALS"}
)

# Reserved env names the Pod sets itself — an env passthrough naming one is an
# operator error (a duplicate entry could shadow the writable-HOME emptyDir).
_RESERVED_ENV_NAMES: frozenset[str] = frozenset(
    {"HOME", MANAGED_SANDBOX_ENV_VAR, HOST_ID_ENV_VAR, HOST_NAME_ENV_VAR, HOST_TOKEN_ENV_VAR}
)

# PID-1 reaper, run as the host container's entrypoint. It spawns its argv
# (``omnigent host …``) as a child, forwards SIGTERM/SIGINT for prompt graceful
# shutdown, and loops os.wait() to reap every child — including runner processes
# the in-sandbox host re-parents to PID 1 — until the host child exits. Stdlib
# only, so it runs under the image's bare python3.
_REAPER_SRC: str = """\
import os, signal, subprocess, sys

child = subprocess.Popen(sys.argv[1:])


def _forward(signum, _frame):
    try:
        child.send_signal(signum)
    except ProcessLookupError:
        pass


signal.signal(signal.SIGTERM, _forward)
signal.signal(signal.SIGINT, _forward)

while True:
    try:
        pid, status = os.wait()
    except ChildProcessError:
        break
    if pid == child.pid:
        if os.WIFSIGNALED(status):
            sys.exit(128 + os.WTERMSIG(status))
        sys.exit(os.WEXITSTATUS(status))
"""

# RFC 1123 forms for Kubernetes object names. Mirror the parse-time validators
# in :mod:`omnigent.server.managed_hosts` (which validate config-sourced names);
# duplicated rather than imported so this launcher stays self-contained (no
# onboarding→server dependency) while validating its own ENV-VAR overrides,
# which bypass the config parser. RFC 1123 is fixed, so the copies cannot drift.
_DNS1123_LABEL_RE: re.Pattern[str] = re.compile(r"^[a-z0-9]([-a-z0-9]*[a-z0-9])?$")
_DNS1123_SUBDOMAIN_RE: re.Pattern[str] = re.compile(
    r"^[a-z0-9]([-a-z0-9]*[a-z0-9])?(\.[a-z0-9]([-a-z0-9]*[a-z0-9])?)*$"
)


# ── module helpers ─────────────────────────────────────


def _ensure_sdk() -> None:
    """
    Verify the Kubernetes client is importable, with an install hint when not.

    Called at the top of every launcher entry point because the client is an
    optional dependency — the base ``omnigent`` install does not pull it in.

    :raises click.ClickException: When the ``kubernetes`` package is absent.
    """
    try:
        importlib.import_module("kubernetes")
    except ImportError as exc:
        raise click.ClickException(
            "The Kubernetes client is required for the 'kubernetes' sandbox "
            "provider. Install it with `pip install 'omnigent[kubernetes]'`."
        ) from exc


def _resolve_timeout_s(configured: int | None, env_var: str, default: int) -> int:
    """
    Resolve a wait budget: the explicit config value wins, then the env
    override, then the built-in default.

    :param configured: The launcher's constructor argument, or ``None`` when
        the bundle didn't set it.
    :param env_var: Environment variable consulted when *configured* is ``None``.
    :param default: Built-in budget when neither is set.
    :returns: The budget in seconds.
    :raises click.ClickException: When the env override is not a positive,
        finite number.
    """
    if configured is not None:
        return configured
    raw = os.environ.get(env_var)
    if raw is None:
        return default
    message = f"{env_var} must be a positive number of seconds"
    try:
        value = int(float(raw))
    except (ValueError, OverflowError) as exc:
        raise click.ClickException(message) from exc
    if value <= 0:
        raise click.ClickException(message)
    return value


def _resolve_pod_ready_timeout_s(configured: int | None) -> int:
    """
    Resolve the pod-ready wait budget for :meth:`_wait_for_pod_running`.

    Precedence: the explicit ``sandbox.kubernetes.pod_ready_timeout_s``
    config value (``configured``, already parsed by the caller) wins when
    set; otherwise :data:`_POD_READY_TIMEOUT_ENV_VAR` overrides the
    :data:`_POD_READY_TIMEOUT_S` default, mirroring
    ``omnigent.onboarding.sandboxes.e2b.resolve_max_lifetime_s``.

    :param configured: The launcher's ``pod_ready_timeout_s`` constructor
        argument, or ``None`` when the bundle didn't set it.
    :returns: The timeout in seconds to wait for the Pod to reach ``Running``.
    :raises click.ClickException: When the env override is not a positive number.
    """
    return _resolve_timeout_s(configured, _POD_READY_TIMEOUT_ENV_VAR, _POD_READY_TIMEOUT_S)


def _resolve_workspace_prep_timeout_s(configured: int | None) -> int:
    """
    Resolve the workspace-preparation budget for :meth:`_wait_for_pod_running`,
    with :func:`_resolve_timeout_s` precedence.

    :param configured: The launcher's ``workspace_prep_timeout_s`` constructor
        argument, or ``None`` when the bundle didn't set it.
    :returns: Seconds the running init container may take before the launch fails.
    :raises click.ClickException: When the env override is not a positive number.
    """
    return _resolve_timeout_s(
        configured, _WORKSPACE_PREP_TIMEOUT_ENV_VAR, _WORKSPACE_PREP_TIMEOUT_S
    )


def _env_name_is_sensitive(name: str) -> bool:
    """
    Whether an env var NAME looks like a credential — i.e. a ``_``-delimited
    segment is in :data:`_SENSITIVE_KEY_SEGMENTS` (case-insensitive).
    """
    segments = {seg.upper() for seg in name.split("_") if seg}
    return bool(segments & _SENSITIVE_KEY_SEGMENTS)


def _validate_k8s_name_env(
    value: str, *, env_var: str, kind: Literal["label", "subdomain"]
) -> None:
    """
    Validate an environment-variable-sourced Kubernetes object name.

    The config path validates names at parse time, but env-var overrides bypass
    that parser and flow straight into the Pod spec; validating here fails fast
    with a message naming the variable instead of an opaque apiserver 422.

    :param value: The resolved env-var value (already known non-empty).
    :param env_var: The variable the value came from, named in the error.
    :param kind: ``"label"`` (namespace, ≤63 chars, no dots) or ``"subdomain"``
        (Secret / ServiceAccount, dot-separated labels, ≤253 chars).
    :raises click.ClickException: When *value* is not a valid RFC 1123 name.
    """
    max_len, pattern, form = (
        (63, _DNS1123_LABEL_RE, "RFC 1123 DNS label")
        if kind == "label"
        else (253, _DNS1123_SUBDOMAIN_RE, "RFC 1123 DNS subdomain")
    )
    # fullmatch, not match: ``$`` also matches just before a trailing newline,
    # so match() would accept e.g. "ns\n" — exactly the apiserver-422 class this
    # guards against.
    if len(value) > max_len or not pattern.fullmatch(value):
        raise click.ClickException(
            f"environment variable {env_var} is not a valid Kubernetes name "
            f"({form}, max {max_len} chars): {value!r}"
        )


def _resolve_pod_resources(resources: dict[str, object] | None) -> dict[str, dict[str, str]]:
    """
    Merge a configured ``sandbox.kubernetes.resources`` block over the built-in
    defaults, producing the container ``resources`` mapping.

    Each tier and field is optional; an omitted field keeps the default. The
    config shape is validated at parse time, so this merge reads only the
    recognized string fields: ``cpu``, ``memory`` and ``ephemeral-storage``.

    ``ephemeral-storage`` has no built-in default: when it is not configured
    the field is left unset so a namespace ``LimitRange`` can default it. When
    it is set, the request lets the scheduler spread sandboxes by disk and the
    limit makes the kubelet evict *only* a sandbox that exceeds it (an
    unbounded Pod is otherwise evicted by node-wide ranking).

    :param resources: The configured block, or ``None`` for the defaults.
    :returns: A ``{"requests": {...}, "limits": {...}}`` mapping.
    """
    resolved: dict[str, dict[str, str]] = {
        "requests": {"cpu": _SANDBOX_CPU_REQUEST, "memory": _SANDBOX_MEMORY_REQUEST},
        "limits": {"cpu": _SANDBOX_CPU_LIMIT, "memory": _SANDBOX_MEMORY_LIMIT},
    }
    if not resources:
        return resolved
    for tier in ("requests", "limits"):
        tier_cfg = resources.get(tier)
        if isinstance(tier_cfg, dict):
            for field in ("cpu", "memory", "ephemeral-storage"):
                value = tier_cfg.get(field)
                if value is not None:
                    resolved[tier][field] = str(value)
    return resolved


def _new_pod_name(label: str) -> str:
    """
    Derive a DNS-label-safe Job/Pod name from a human label.

    Lowercase, non-``[a-z0-9-]`` runs collapse to ``-``, leading/trailing ``-``
    stripped, empty falls back to ``host``, truncated to keep the full name
    within the 63-char DNS label limit (also the Kubernetes label-value limit,
    since the Job name becomes a ``job-name`` label on its child Pod), and a
    6-hex random suffix guarantees uniqueness across relaunches.

    :param label: Human-readable label, e.g. ``"managed-a1b2c3d4"``.
    :returns: A name like ``"omnigent-managed-a1b2c3d4-1a2b3c"``.
    """
    base = re.sub(r"[^a-z0-9-]+", "-", label.lower()).strip("-")
    base = re.sub(r"-+", "-", base) or "host"
    return f"omnigent-{base[:40]}-{uuid.uuid4().hex[:6]}"


def _is_valid_label_value(value: str) -> bool:
    """
    Report whether *value* is already a valid Kubernetes label value.

    Valid means 1–63 characters, starting and ending alphanumeric, using only
    ``[A-Za-z0-9._-]`` in between (case-sensitive). The agent classifier is
    echoed only when this holds — it is never coerced, because two distinct
    names must never collapse to one value (see :func:`build_job_manifest`).

    :param value: The raw string, e.g. a server-resolved agent name.
    :returns: ``True`` when *value* may be stamped verbatim.
    """
    return len(value) <= _LABEL_VALUE_MAX_LEN and _LABEL_VALUE_RE.fullmatch(value) is not None


def _token_secret_name(job_name: str) -> str:
    """
    Name of the per-Job launch-token Secret for *job_name*.

    Named after the Job (not the Pod) so the Secret identity is stable across
    ``restartPolicy: OnFailure`` container restarts — the same Pod restarts in
    place and the ``secretKeyRef`` keeps resolving.

    :param job_name: The Job name (≤63 chars), so the ``-token`` suffix keeps
        the Secret within the 253-char DNS subdomain limit.
    :returns: The Secret name, e.g. ``"omnigent-managed-a1b2c3d4-1a2b3c-token"``.
    """
    return f"{job_name}-token"


def _render_workspace_prep_command(
    workspace: str,
    repos: Sequence[RepoWorkspace],
    server_url: str,
    host_id: str,
    host_config: dict[str, object] | None = None,
) -> list[str]:
    """
    Render the init container command that prepares the workspace.

    Creates ``<workspace>``, clones each requested repository into
    ``<workspace>/<repo_name>`` **in parallel**, and merges *host_config* into
    ``config.yaml`` under ``$OMNIGENT_CONFIG_HOME`` or the default
    ``~/.omnigent`` when set — all BEFORE the host starts. Running in an init
    container means a failure terminates the init container non-zero — surfaced
    fast by the start wait with the error as the container log tail — rather
    than silently leaving the host without its workspace or provider config.

    :param workspace: The workspace root to create, e.g. ``"/home/omnigent/workspace"``.
    :param repos: Repositories to clone into ``<workspace>/<repo_name>``; empty
        for an empty workspace.
    :param host_config: Deployment-supplied config content to merge in (lands
        under the same config directory seen by the host container), or
        ``None``.
    :returns: The ``["bash", "-lc", script]`` command.
    """
    script = f"set -e\nmkdir -p {shlex.quote(workspace)}\n"
    if repos:
        # Keep the launch token in the init container's environment: the helper
        # reads it in-process instead of persisting it or putting it in argv.
        helper_source = (
            "import os,sys; from omnigent.git_credential_github import main; "
            f"sys.exit(main(['--server',{server_url!r},'--host-id',{host_id!r},"
            f"'--host-token',os.environ[{HOST_TOKEN_ENV_VAR!r}],*sys.argv[1:]]))"
        )
        helper = f"!python3 -Ic {shlex.quote(helper_source)}"
        helper_key = "credential.https://github.com.helper"
        expected_helpers = ["", helper]
        wire = (
            "import os,subprocess,sys; import omnigent.git_credential_github as g; "
            "cfg=g._git_config; _=g._install_broker_helper; "
            "g._install_broker_helper=lambda *_:("
            f"cfg('--replace-all',{helper_key!r},''),"
            f"cfg('--add',{helper_key!r},{helper!r})); "
            f"token=(os.environ.get({HOST_TOKEN_ENV_VAR!r}) or '').strip(); "
            f"wired=g.configure_clone_credentials({server_url!r},{host_id!r}); "
            "helpers=(subprocess.run(['git','config','--global','--get-all',"
            f"{helper_key!r}],check=True,capture_output=True,text=True).stdout.splitlines() "
            "if wired is True else []); "
            f"verified=(bool(token) and wired is True and helpers=={expected_helpers!r}); "
            "sys.exit(10 if bool(token) and wired is False else 0 if verified else 1)"
        )
        # Clone every repo concurrently, then wait on each and fail the init
        # container if ANY clone failed — a half-populated workspace must abort
        # the launch loudly, not boot the host on it. ``set -e`` stays on, but a
        # backgrounded failure doesn't trip it; the explicit per-pid exit-code
        # check below does. ``--`` separates options from the (already-validated)
        # URL so it can never be parsed as a flag; --single-branch keeps
        # branch-pinned clones fast.
        # ponytail: unbounded fan-out; add `xargs -P <n>` if huge repo sets on a
        # 2-vCPU pod ever thrash.
        script += "pids=''\nwired=''\ncredential_config=''\n"
        script += (
            "cleanup_credentials() {\n"
            '  if [ -n "$credential_config" ]; then rm -f -- "$credential_config"; fi\n'
            "}\n"
            "trap cleanup_credentials EXIT\n"
        )
        # One guarded ``python3 -c`` wiring call serves every clone; preserved
        # workspaces never call it.
        script += (
            "wire_credentials() {\n"
            "  credential_config=$(mktemp)\n"
            "  wire_rc=0\n"
            f'  GIT_CONFIG_GLOBAL="$credential_config" PYTHONSAFEPATH=1 '
            f"PYTHONNOUSERSITE=1 PYTHONPATH= python3 -c {shlex.quote(wire)} || wire_rc=$?\n"
            '  if [ "$wire_rc" -eq 0 ]; then\n'
            '    export GIT_CONFIG_GLOBAL="$credential_config"\n'
            '  elif [ "$wire_rc" -eq 10 ]; then\n'
            '    rm -f -- "$credential_config"\n'
            "    credential_config=''\n"
            "  else\n"
            '    exit "$wire_rc"\n'
            "  fi\n"
            "}\n"
        )
        # Replacing an empty reserved directory is atomic; a writer that adds
        # anything to it makes os.rename fail instead of nesting the clone.
        script += (
            "replace_empty_dir() {\n"
            '  python3 - "$1" "$2" <<\'PY\'\n'
            "import os\n"
            "import sys\n"
            "os.rename(sys.argv[1], sys.argv[2])\n"
            "PY\n"
            "}\n"
        )
        # Distinct URLs can derive the same repo_name (e.g. two orgs' "api"); a
        # shared clone dir would fail the concurrent clones, so disambiguate.
        dirnames = clone_dir_names(repos)
        # Keep each staging name distinct from every clone destination and
        # sibling staging path so cleanup cannot target another checkout.
        taken = set(dirnames)
        staging_names: list[str] = []
        for dirname in dirnames:
            staging, n = f"{dirname}.tmp", 2
            while staging in taken:
                staging = f"{dirname}.tmp{n}"
                n += 1
            taken.add(staging)
            staging_names.append(staging)
        for repo, dirname, staging in zip(repos, dirnames, staging_names, strict=True):
            clone_dir = f"{workspace}/{dirname}"
            staging_dir = f"{workspace}/{staging}"
            clone = shlex.join(
                [
                    "git",
                    "clone",
                    *repo.git_clone.clone_args(repo.branch),
                    "--",
                    repo.url,
                    f"{staging_dir}/clone",
                ]
            )
            target = shlex.quote(clone_dir)
            gitfile = shlex.quote(f"{clone_dir}/.git")
            temporary = shlex.quote(staging_dir)
            marker = shlex.quote(f"{staging_dir}/.omnigent-workspace-prep")
            staged_clone = shlex.quote(f"{staging_dir}/clone")
            error = shlex.quote(
                f"Workspace {clone_dir} has no Git checkout and is not an empty directory; "
                "refusing to overwrite it"
            )
            staging_error = shlex.quote(
                f"Staging path {staging_dir} is not owned by workspace prep; refusing to remove it"
            )
            script += (
                f"if ! {{ [ ! -f {gitfile} ] || "
                f"awk 'END {{ exit (NR == 1 ? 0 : 1) }}' {gitfile}; }} ||\n"
                f"   ! {{ [ -e {gitfile} ] && ( unset GIT_DIR GIT_WORK_TREE; "
                f"target_dir=$(cd -P -- {target} && pwd) || exit 1; "
                f"git_dir=$(git -C {target} rev-parse --absolute-git-dir 2>/dev/null) || exit 1; "
                'case "$git_dir" in "$target_dir"/*) ;; *) exit 1;; esac; '
                f"prefix=$(git -C {target} rev-parse --show-prefix 2>/dev/null) || exit 1; "
                '[ -z "$prefix" ] ); }; then\n'
            )
            script += f"  if [ -e {target} ] || [ -L {target} ]; then\n"
            script += f"    if ! rmdir -- {target}; then\n"
            script += f"      printf '%s\\n' {error} >&2\n"
            script += "      exit 1\n    fi\n  fi\n"
            script += f"  if [ -e {temporary} ] || [ -L {temporary} ]; then\n"
            script += (
                f"    if [ -d {temporary} ] && [ ! -L {temporary} ] && [ -f {marker} ]; then\n"
            )
            script += f"      rm -rf -- {temporary}\n"
            script += "    else\n"
            script += f"      printf '%s\\n' {staging_error} >&2\n"
            script += "      exit 1\n    fi\n  fi\n"
            script += f"  mkdir -- {target}\n  mkdir -- {temporary}\n  touch -- {marker}\n"
            script += '  if [ -z "$wired" ]; then wire_credentials; wired=1; fi\n'
            script += (
                f"  ({clone} "
                f"&& replace_empty_dir {staged_clone} {target} "
                f"&& rm -f -- {marker} && rmdir -- {temporary} "
                f"|| {{ rmdir -- {target} 2>/dev/null || true; exit 1; }}) "
                f'& pids="$pids $!"\n'
            )
            script += "fi\n"
        script += 'rc=0\nfor p in $pids; do wait "$p" || rc=1; done\n'
        script += '[ "$rc" -eq 0 ]\n'
    if host_config is not None:
        script += render_host_config_write_command(host_config) + "\n"
    return ["bash", "-lc", script]


def _render_host_command(server_url: str) -> list[str]:
    """
    Render the main container command that runs ``omnigent host`` under the
    PID-1 reaper.

    ``exec`` replaces the login shell with the reaper (so it becomes PID 1, with
    the venv on PATH from the image's profile), and the reaper spawns its argv —
    ``omnigent host --server <url>`` — as its child. Identity + token reach the
    host through the Pod environment (literal env + the token ``secretKeyRef``),
    not this command.

    :param server_url: URL of this server the host dials back to.
    :returns: The ``["bash", "-lc", script]`` command.
    """
    script = (
        f"exec python3 -c {shlex.quote(_REAPER_SRC)} "
        f"omnigent host --server {shlex.quote(server_url)}"
    )
    return ["bash", "-lc", script]


def build_token_secret_manifest(
    *, secret_name: str, namespace: str, token: str
) -> dict[str, object]:
    """
    Build the per-Pod launch-token Secret manifest as a plain dict.

    The token rides this Secret (referenced by the Pod's ``secretKeyRef``)
    instead of the Pod spec, so it never lands in an audit-logged surface. The
    Secret is labeled like its Pod for GC and deleted alongside it by
    :meth:`KubernetesSandboxLauncher.terminate`. It carries only the
    ``managed-by``/``role`` GC pair — the ``omnigent.ai/agent`` classifier is
    stamped on the Pod alone, since it is an admission selector, not a GC one.

    :param secret_name: The Secret name (see :func:`_token_secret_name`).
    :param namespace: Namespace the Secret is created in.
    :param token: The raw launch token (the apiserver base64-encodes
        ``stringData``).
    :returns: The Secret manifest dict.
    """
    return {
        "apiVersion": "v1",
        "kind": "Secret",
        "metadata": {
            "name": secret_name,
            "namespace": namespace,
            "labels": {_MANAGED_BY_LABEL: _MANAGED_BY_VALUE, _ROLE_LABEL: _ROLE_VALUE},
        },
        "type": "Opaque",
        "stringData": {HOST_TOKEN_ENV_VAR: token},
    }


def build_job_manifest(
    *,
    job_name: str,
    namespace: str,
    image: str,
    service_account: str,
    host_id: str,
    host_name: str,
    server_url: str,
    token_secret_name: str,
    harness_secret: str | None,
    env_literals: dict[str, str],
    node_selector: dict[str, str] | None,
    workspace: str,
    repos: Sequence[RepoWorkspace] = (),
    host_config: dict[str, object] | None = None,
    resources: dict[str, object] | None = None,
    pvc_mounts: Sequence[Mapping[str, object]] | None = None,
    secret_mounts: Sequence[Mapping[str, object]] | None = None,
    tolerations: Sequence[Mapping[str, object]] | None = None,
    agent_name: str | None = None,
    backoff_limit: int = _JOB_BACKOFF_LIMIT,
    active_deadline_seconds: int = _JOB_ACTIVE_DEADLINE_S,
    ttl_seconds_after_finished: int = _JOB_TTL_SECONDS_AFTER_FINISHED,
    runtime_class: str | None = None,
    home_size_limit: str | None = _HOME_SIZE_LIMIT_DEFAULT,
) -> dict[str, object]:
    """
    Build the sandbox Job manifest as a plain dict.

    Pure: no SDK import, no I/O — the manifest is a literal dict the caller
    hands to ``create_namespaced_job``, which makes it the primary unit-test
    surface for every security / lifecycle decision baked into a sandbox Job.

    The Pod template is wrapped in a ``batch/v1 Job`` with
    ``restartPolicy: OnFailure`` so the kubelet automatically restarts a
    crashed host container with exponential backoff (10 s, 20 s, 40 s, …
    capped at 5 min).  The Job's ``backoffLimit`` caps the total retry count,
    and ``activeDeadlineSeconds`` enforces a hard lifetime.
    ``ttlSecondsAfterFinished`` is a backstop on top of both: once a Job
    reaches a terminal state on its own, the cluster garbage-collects it
    even if this launcher's own ``terminate()`` never runs or never lands.
    Because ``OnFailure`` restarts the SAME Pod in place, the Pod name is
    stable across retries — the token Secret ``secretKeyRef`` keeps
    resolving and the ``sandbox_id`` tracking in the managed-host machinery
    is unaffected.

    The host's existing WebSocket reconnect logic (exponential backoff in
    ``omnigent/host/connect.py``) re-registers the tunnel automatically after
    a container restart.  Combined with the runner's durable conversation
    checkpointing, an incomplete turn is auto-recovered on session re-init.

    No liveness probe is added: the PID-1 reaper propagates the child's exit
    status (``_REAPER_SRC``), so a crashed host exits the container and
    ``OnFailure`` restarts it.  A ``pgrep``-based probe would match the
    reaper's own argv (which contains ``omnigent host``), making it unable to
    detect a dead child — and it would also require ``procps`` in the image,
    which custom operator images may omit.

    The encoded design:

    - An **init container** (:data:`_INIT_CONTAINER_NAME`) creates the workspace
      and clones the repository; the **main container**
      (:data:`_CONTAINER_NAME`) runs ``omnigent host`` under the PID-1 reaper.
      Both share the writable-HOME ``emptyDir``.
    - ``restartPolicy: OnFailure`` — a crashed host is automatically restarted
      by the kubelet within the Job's ``backoffLimit``.
    - ``automountServiceAccountToken: false`` — a compromised agent cannot reach
      the API with the runner SA.
    - The launch token is referenced via ``secretKeyRef`` (never in the spec);
      the host identity rides literal env; harness credentials are projected via
      ``envFrom`` when *harness_secret* is set.
    - Pod + container ``securityContext`` satisfy Pod Security "restricted"
      (runAsNonRoot as the image's ``sandbox`` user :data:`_RUN_AS_UID`, drop ALL
      caps, ``seccompProfile: RuntimeDefault``, no privilege escalation). The
      root filesystem stays writable (the host writes ``/tmp`` + ``~/.omnigent``).
    - ``kubernetes.io/arch: amd64`` is the default; a *node_selector* entry for
      that key overrides it (e.g. ``arm64`` — the host image is multi-arch).
    - Operator *pvc_mounts* become ``persistentVolumeClaim`` volumes mounted on
      the **host container only** (read-only unless opted out); the init
      container sees only HOME, so nothing external is exposed at clone time.
    - Operator *secret_mounts* become ``secret`` volumes mounted read-only on
      the **host container only** — a runtime lane; clone-time credentials
      still ride ``envFrom``. A Secret projected as a volume (no ``subPath``)
      is refreshed in place by the kubelet, so a long-lived runner picks up a
      rotated credential without a restart — unlike ``envFrom``, read once at
      container start. Refresh is eventually consistent (kubelet sync, up to
      ~1 min), so the in-sandbox consumer must re-read the file each use — a
      value cached at start defeats the rotation.
    - An operator *runtime_class* becomes ``spec.runtimeClassName``, scheduling
      the Pod onto a sandboxed container runtime the cluster provides via a
      ``RuntimeClass`` object (e.g. Kata Containers micro-VMs, gVisor). Unset
      keeps the cluster's default runtime — today's behaviour exactly.
    - Operator *tolerations* become ``spec.tolerations`` verbatim, letting the
      Pod land on a tainted NodePool dedicated to sandboxes. A toleration only
      permits scheduling there — pair it with *node_selector* to also pin the
      Pod to that pool, or it may just as well land anywhere else untainted.

    :param job_name: DNS-label-safe Job name (see :func:`_new_pod_name`).
    :param namespace: Namespace the Job is created in.
    :param image: Host image reference to run.
    :param service_account: ServiceAccount the Pod runs as.
    :param host_id: Server-chosen host identity, injected as literal env.
    :param host_name: Server-chosen host display name, injected as literal env.
    :param server_url: URL the host dials back to (baked into the host command).
    :param token_secret_name: Per-Job Secret holding the launch token, projected
        via ``secretKeyRef``.
    :param harness_secret: Name of the harness-credentials Secret projected via
        ``envFrom``, or ``None`` for none.
    :param env_literals: Literal name → value env entries (the resolved
        server-env passthrough). Secrets ride *harness_secret*, not this map.
    :param node_selector: Extra node selector labels, or ``None``. Merged with
        a default ``kubernetes.io/arch: amd64``; an operator-supplied
        ``kubernetes.io/arch`` entry overrides the default.
    :param workspace: Absolute workspace root created by the init container.
    :param repos: Repositories the init container clones into
        ``<workspace>/<repo_name>`` in parallel; empty for an empty workspace.
    :param host_config: Deployment-supplied config content merged in by the
        init container under the host's resolved config directory, or ``None``.
        Non-secret by design:
        credentials stay behind ``api_key_ref: env:`` indirection (resolved in
        the sandbox against the ``envFrom`` harness Secret), so embedding the
        content in the init container's command is as safe as the clone URL.
    :param resources: Configured resources block, or ``None`` for the defaults.
    :param pvc_mounts: Normalized PVC mounts (``{claim_name, mount_path,
        read_only}``) added as ``persistentVolumeClaim`` volumes on the host
        container only, or ``None``.
    :param secret_mounts: Normalized Secret mounts (``{secret_name,
        mount_path}``) added as read-only ``secret`` volumes on the host
        container only, or ``None``.
    :param tolerations: Normalized Toleration entries (``{key?, operator?,
        value?, effect?, tolerationSeconds?}``) added to ``spec.tolerations``
        verbatim, or ``None`` for none. Permits scheduling onto a tainted
        NodePool; it does not by itself attract the Pod there.
    :param agent_name: Server-resolved built-in agent name the session runs,
        added as the ``omnigent.ai/agent`` classifier label. Stamped verbatim
        when it is already a valid label value, otherwise omitted (extending the
        ``None``/empty → omit fail-safe): the value selects which credential an
        admission policy injects, so it must equal the agent name exactly rather
        than be coerced into a collision with a different name.
    :param backoff_limit: Maximum container restart attempts before the Job
        is marked Failed.
    :param active_deadline_seconds: Hard lifetime cap for the Job.
    :param runtime_class: ``RuntimeClass`` name set as ``spec.runtimeClassName``,
        or ``None`` to keep the cluster's default container runtime.
    :param home_size_limit: ``sizeLimit`` quantity for the writable-HOME
        ``emptyDir`` (default :data:`_HOME_SIZE_LIMIT_DEFAULT`), or ``None``
        for an unbounded emptyDir. Bounding it makes the kubelet evict only a
        sandbox that outgrows its HOME instead of ranking every Pod on the node.
    :returns: The Job manifest dict.
    """
    pod_resources = _resolve_pod_resources(resources)
    home_volume: dict[str, object] = {"name": "home", "emptyDir": {}}
    if home_size_limit is not None:
        home_volume["emptyDir"] = {"sizeLimit": home_size_limit}
    container_security = {
        "allowPrivilegeEscalation": False,
        "capabilities": {"drop": ["ALL"]},
    }
    home_mount = [{"name": "home", "mountPath": _HOME_DIR}]
    pvc_volumes: list[dict[str, object]] = []
    pvc_volume_mounts: list[dict[str, object]] = []
    for i, mount in enumerate(pvc_mounts or ()):
        # Index-based names sidestep DNS-label collisions between similar claim
        # names and with the reserved "home" volume.
        claim_source: dict[str, object] = {"claimName": mount["claim_name"]}
        volume_mount: dict[str, object] = {
            "name": f"pvc-{i}",
            "mountPath": mount["mount_path"],
        }
        if mount["read_only"]:
            # readOnly on the volume source too, so even a future second mount
            # of the same volume cannot write through it.
            claim_source["readOnly"] = True
            volume_mount["readOnly"] = True
        pvc_volumes.append({"name": f"pvc-{i}", "persistentVolumeClaim": claim_source})
        pvc_volume_mounts.append(volume_mount)

    secret_volumes: list[dict[str, object]] = []
    secret_volume_mounts: list[dict[str, object]] = []
    for i, mount in enumerate(secret_mounts or ()):
        # Index-based names sidestep DNS-label collisions between similar Secret
        # names and with the reserved "home" / pvc-* volumes.
        secret_volumes.append(
            {
                "name": f"secret-{i}",
                "secret": {
                    "secretName": mount["secret_name"],
                    # optional=False so a missing Secret fails the mount — the
                    # Pod never goes Running, and the runner can't boot without
                    # the credential it was configured to hold.
                    "optional": False,
                    # defaultMode 0440 so the non-root runner reads it via
                    # fsGroup and nothing else in the container can — it is a
                    # credential, not a world-readable file.
                    "defaultMode": 0o440,
                },
            }
        )
        # A Secret volume is read-only regardless; readOnly makes that explicit.
        secret_volume_mounts.append(
            {"name": f"secret-{i}", "mountPath": mount["mount_path"], "readOnly": True}
        )

    init_env: list[dict[str, object]] = [{"name": "HOME", "value": _HOME_DIR}]
    if repos:
        # The clone wires the per-user broker when the owner has connected GitHub
        # (see _render_workspace_prep_command), which reads the launch token from
        # the env — project it the same way the host container does. Only added
        # when there's a repo to clone, so a workspace-less sandbox's init
        # container never sees the token.
        init_env.append(
            {
                "name": HOST_TOKEN_ENV_VAR,
                "valueFrom": {
                    "secretKeyRef": {"name": token_secret_name, "key": HOST_TOKEN_ENV_VAR}
                },
            }
        )
    config_home = env_literals.get("OMNIGENT_CONFIG_HOME")
    if config_home is not None:
        # Init and host containers share ONLY the HOME emptyDir, and both run
        # with workingDir=_HOME_DIR. The injected config the init container
        # writes is visible to the host only if its directory resolves under
        # HOME — otherwise the write lands in the init container's private
        # filesystem and the host silently boots without its providers. An empty
        # value is falsy: the writer (and host loader) treat it as unset
        # (~/.omnigent), so only a non-empty override is checked. Resolve
        # relative to HOME (the shared workingDir) and normalize so a ``..``
        # segment can't slip past the prefix check, then fail the launch loudly.
        # A runtime symlink under HOME pointing elsewhere can still defeat this
        # lexical check, so an operator must not aim OMNIGENT_CONFIG_HOME inside
        # the cloned workspace. Use posixpath: the target is always a POSIX Pod,
        # even when the server building this manifest runs on Windows.
        resolved_home = posixpath.normpath(posixpath.join(_HOME_DIR, config_home))
        if (
            config_home
            and host_config is not None
            and not (resolved_home == _HOME_DIR or resolved_home.startswith(_HOME_DIR + "/"))
        ):
            raise ValueError(
                f"OMNIGENT_CONFIG_HOME ({config_home!r}) must resolve under {_HOME_DIR!r} "
                "when sandbox.host_config is set — the init container that writes the "
                "injected config shares only the HOME volume with the host"
            )
        init_env.append({"name": "OMNIGENT_CONFIG_HOME", "value": config_home})
    init_container: dict[str, object] = {
        "name": _INIT_CONTAINER_NAME,
        "image": image,
        "workingDir": _HOME_DIR,
        "command": _render_workspace_prep_command(
            workspace, repos, server_url, host_id, host_config
        ),
        "env": init_env,
        "resources": pod_resources,
        "securityContext": container_security,
        "volumeMounts": home_mount,
    }
    if harness_secret:
        # The clone may need GIT_TOKEN (private repos) from the harness Secret.
        init_container["envFrom"] = [{"secretRef": {"name": harness_secret}}]

    host_env: list[dict[str, object]] = [
        {"name": "HOME", "value": _HOME_DIR},
        {"name": MANAGED_SANDBOX_ENV_VAR, "value": "1"},
        {"name": HOST_ID_ENV_VAR, "value": host_id},
        {"name": HOST_NAME_ENV_VAR, "value": host_name},
        {
            "name": HOST_TOKEN_ENV_VAR,
            "valueFrom": {"secretKeyRef": {"name": token_secret_name, "key": HOST_TOKEN_ENV_VAR}},
        },
    ]
    host_env.extend({"name": name, "value": value} for name, value in env_literals.items())

    host_container: dict[str, object] = {
        "name": _CONTAINER_NAME,
        "image": image,
        "workingDir": _HOME_DIR,
        "command": _render_host_command(server_url),
        "env": host_env,
        "resources": pod_resources,
        "securityContext": container_security,
        "volumeMounts": [*home_mount, *pvc_volume_mounts, *secret_volume_mounts],
    }
    if harness_secret:
        host_container["envFrom"] = [{"secretRef": {"name": harness_secret}}]

    pod_spec: dict[str, object] = {
        "restartPolicy": "OnFailure",
        "automountServiceAccountToken": False,
        "serviceAccountName": service_account,
        # amd64 default first so existing deployments keep their placement; an
        # operator "kubernetes.io/arch" entry overrides it (e.g. arm64 nodes —
        # the host image is published multi-arch).
        "nodeSelector": {"kubernetes.io/arch": "amd64", **(node_selector or {})},
        "securityContext": {
            "runAsNonRoot": True,
            "runAsUser": _RUN_AS_UID,
            "runAsGroup": _RUN_AS_GID,
            "fsGroup": _RUN_AS_GID,
            "fsGroupChangePolicy": "OnRootMismatch",
            "seccompProfile": {"type": "RuntimeDefault"},
        },
        "volumes": [home_volume, *pvc_volumes, *secret_volumes],
        "initContainers": [init_container],
        "containers": [host_container],
    }

    # Reserved pair first (never overridable). The classifier is echo-or-omit:
    # never coerced, since a lossy collision would map two agents onto one
    # credential an admission policy injects.
    labels = {_MANAGED_BY_LABEL: _MANAGED_BY_VALUE, _ROLE_LABEL: _ROLE_VALUE}
    if agent_name:
        if _is_valid_label_value(agent_name):
            labels[_AGENT_LABEL] = agent_name
        else:
            # Warned, not silent: the resolve upstream already logged this agent
            # as classified, so a quiet drop would contradict it.
            _logger.warning(
                "agent %r is not a valid %s value; runner Job %s stays unclassified",
                agent_name,
                _AGENT_LABEL,
                job_name,
            )
    if runtime_class is not None:
        # Opt-in only: an absent key (not an explicit None/null) keeps the
        # manifest byte-compatible with pre-runtime_class deployments.
        pod_spec["runtimeClassName"] = runtime_class
    if tolerations:
        # Opt-in only, same rationale as runtime_class above: an absent key
        # keeps the manifest byte-compatible with pre-tolerations deployments.
        pod_spec["tolerations"] = list(tolerations)
    return {
        "apiVersion": "batch/v1",
        "kind": "Job",
        "metadata": {
            "name": job_name,
            "namespace": namespace,
            "labels": labels,
        },
        "spec": {
            "backoffLimit": backoff_limit,
            "activeDeadlineSeconds": active_deadline_seconds,
            "ttlSecondsAfterFinished": ttl_seconds_after_finished,
            "template": {
                "metadata": {"labels": labels},
                "spec": pod_spec,
            },
        },
    }


def _api_reason(exc: Exception) -> str:
    """
    Short human reason for an ``ApiException`` / urllib3 ``HTTPError``.

    :param exc: The raised exception.
    :returns: Its ``reason``, or its class name + message, or the class name.
    """
    reason = getattr(exc, "reason", None)
    if reason:
        return str(reason)
    text = str(exc).strip()
    return f"{type(exc).__name__}: {text}" if text else type(exc).__name__


def _format_api_error(action: str, name: str, exc: k8s_client.ApiException) -> str:
    """
    Build a launcher-contract message for a Kubernetes ``ApiException``.

    Includes the HTTP reason and any response body, and adds an RBAC pointer on
    403 (the usual cause: the server ServiceAccount lacks the sandbox-manager
    Role) — the single most common misconfiguration of this provider.

    :param action: What was attempted, e.g. ``"create sandbox pod"``.
    :param name: The object the action targeted.
    :param exc: The raised ``ApiException``.
    :returns: The error message.
    """
    reason = getattr(exc, "reason", None) or "unknown error"
    message = f"Failed to {action} '{name}': {reason}"
    body = getattr(exc, "body", None)
    if body:
        message += f" ({body})"
    if getattr(exc, "status", None) == 403:
        message += (
            " — the server ServiceAccount likely lacks the sandbox-manager Role "
            "(jobs, pods, secrets); apply "
            "`kubectl apply -k deploy/kubernetes/overlays/sandbox-runners/`."
        )
    return message


def _pod_phase(pod: object) -> str | None:
    """
    Return the Pod's ``status.phase`` (e.g. ``"Running"``), or ``None``.

    :param pod: A ``V1Pod`` read from the API.
    :returns: The phase string, or ``None`` when status is absent.
    """
    status = getattr(pod, "status", None)
    return getattr(status, "phase", None) if status is not None else None


def _all_container_statuses(pod: object) -> list[object]:
    """
    Return the Pod's init + main container statuses as one list.

    :param pod: A ``V1Pod`` read from the API.
    :returns: Every container status, init first; empty when none are present.
    """
    status = getattr(pod, "status", None)
    if status is None:
        return []
    init = getattr(status, "init_container_statuses", None) or []
    main = getattr(status, "container_statuses", None) or []
    return [*init, *main]


def _terminal_failure(pod: object) -> tuple[str, str] | None:
    """
    Return ``(container_name, summary)`` for a container that has terminally
    failed, or ``None`` — so the start wait fast-fails instead of polling to the
    deadline.

    Under ``restartPolicy: OnFailure`` the kubelet retries failed containers
    with exponential backoff, so a single non-zero exit is NOT terminal.  We
    only report terminal failure when:

    - The **Pod phase** is ``Failed`` (the Job controller gave up after
      exhausting ``backoffLimit``), OR
    - An init container is crash-looping (see :func:`_init_container_crash_looping`;
      the Pod stays ``Pending``, e.g. the workspace-prep clone keeps failing), OR
    - The host container is in ``CrashLoopBackOff`` (the Pod is ``Running``).

    Either way the container is unlikely to self-heal during the launch window,
    so the failure names it and the caller attaches its log tail.

    :param pod: A ``V1Pod`` read from the API.
    :returns: The failed container name + summary, or ``None``.
    """
    status = getattr(pod, "status", None)
    if status is None:
        return None
    phase = getattr(status, "phase", None)

    # Pod phase Failed means the Job exhausted its backoffLimit — genuinely
    # terminal regardless of which container caused it.
    if phase == "Failed":
        for cs in getattr(status, "init_container_statuses", None) or []:
            terminated = getattr(getattr(cs, "state", None), "terminated", None)
            if terminated is not None and getattr(terminated, "exit_code", 0) != 0:
                reason = getattr(terminated, "reason", None) or "Error"
                return getattr(cs, "name", _INIT_CONTAINER_NAME), (
                    f"workspace prep failed (exit {terminated.exit_code}, {reason})"
                )
        for cs in getattr(status, "container_statuses", None) or []:
            terminated = getattr(getattr(cs, "state", None), "terminated", None)
            if terminated is not None:
                code = getattr(terminated, "exit_code", "?")
                reason = getattr(terminated, "reason", None) or "Terminated"
                return getattr(cs, "name", _CONTAINER_NAME), (
                    f"host container exited before coming online (exit {code}, {reason})"
                )
        return _CONTAINER_NAME, "entered terminal phase 'Failed'"

    # A crash-looping container won't self-heal during the launch window. An init
    # container crash-loops with the Pod still Pending; the host container with
    # the Pod Running.
    for cs in getattr(status, "init_container_statuses", None) or []:
        if _init_container_crash_looping(cs):
            name = getattr(cs, "name", None) or _INIT_CONTAINER_NAME
            return name, _crash_loop_summary("init container", name, cs)
    for cs in getattr(status, "container_statuses", None) or []:
        waiting = getattr(getattr(cs, "state", None), "waiting", None)
        if getattr(waiting, "reason", None) == "CrashLoopBackOff":
            name = getattr(cs, "name", None) or _CONTAINER_NAME
            return name, _crash_loop_summary("host container", name, cs)

    return None


def _init_container_crash_looping(cs: object) -> bool:
    """
    Return whether an init container is crash-looping rather than retrying once.

    Crash-looping means the kubelet is backing it off (``CrashLoopBackOff``), or
    it has restarted after a non-zero exit and has not since completed. The second
    case catches the window where the retry is running again, which the waiting
    reason does not show. A container that exits 0 after a retry is done.

    :param cs: A container status from ``status.init_container_statuses``.
    :returns: ``True`` when the init container is crash-looping.
    """
    state = getattr(cs, "state", None)
    if getattr(getattr(state, "waiting", None), "reason", None) == "CrashLoopBackOff":
        return True
    if getattr(getattr(state, "terminated", None), "exit_code", None) == 0:
        return False
    last = getattr(getattr(cs, "last_state", None), "terminated", None)
    restart_count = getattr(cs, "restart_count", 0) or 0
    return last is not None and (getattr(last, "exit_code", 0) or 0) != 0 and restart_count >= 1


def _container_failed_attempt(pod: object, name: str) -> bool:
    """
    Return whether a container's last attempt exited non-zero.

    A retry that is running or still connecting shows no failure in its current
    state, so the failed attempt is only visible in ``last_state``.

    :param pod: A ``V1Pod`` read from the API.
    :param name: The container's name.
    :returns: ``True`` when ``last_state.terminated`` reports a non-zero exit.
    """
    for cs in _all_container_statuses(pod):
        if getattr(cs, "name", None) != name:
            continue
        last = getattr(getattr(cs, "last_state", None), "terminated", None)
        if last is not None and (getattr(last, "exit_code", 0) or 0) != 0:
            return True
    return False


def _crash_loop_summary(kind: str, name: str, cs: object) -> str:
    """
    Describe a crash-looping container for the start-failure message.

    :param kind: ``"init container"`` or ``"host container"``.
    :param name: The container's name.
    :param cs: The container status, read for its restart count and state.
    :returns: A ``"<kind> '<name>' is crash-looping (...)"`` summary.
    """
    restart_count = getattr(cs, "restart_count", "?")
    waiting = getattr(getattr(cs, "state", None), "waiting", None)
    if getattr(waiting, "reason", None) == "CrashLoopBackOff":
        detail = f"restarts: {restart_count}, CrashLoopBackOff"
    else:
        last = getattr(getattr(cs, "last_state", None), "terminated", None)
        detail = f"restarts: {restart_count}, last exit {getattr(last, 'exit_code', '?')}"
    return f"{kind} '{name}' is crash-looping ({detail})"


def _fatal_waiting_reason(pod: object) -> str | None:
    """
    Return a ``reason: message`` for a container in a genuinely terminal waiting
    state (see :data:`_FATAL_WAITING_REASONS`), or ``None``.

    :param pod: A ``V1Pod`` read from the API.
    :returns: The fatal detail, or ``None``.
    """
    for cs in _all_container_statuses(pod):
        waiting = getattr(getattr(cs, "state", None), "waiting", None)
        reason = getattr(waiting, "reason", None) if waiting is not None else None
        if reason in _FATAL_WAITING_REASONS:
            message = getattr(waiting, "message", None) or ""
            return f"{reason}: {message}".strip()
    return None


def _current_wait_reason(pod: object) -> str | None:
    """
    Return the reason the Pod is not yet running — a container ``waiting.reason``
    (e.g. ``ImagePullBackOff``) or an ``Unschedulable`` condition — for the
    timeout diagnosis.

    :param pod: A ``V1Pod`` read from the API.
    :returns: A short reason string, or ``None``.
    """
    for cs in _all_container_statuses(pod):
        waiting = getattr(getattr(cs, "state", None), "waiting", None)
        reason = getattr(waiting, "reason", None) if waiting is not None else None
        if reason:
            message = getattr(waiting, "message", None)
            return f"{reason}: {message}" if message else str(reason)
    status = getattr(pod, "status", None)
    for cond in getattr(status, "conditions", None) or []:
        if (
            getattr(cond, "type", None) == "PodScheduled"
            and getattr(cond, "status", None) == "False"
            and getattr(cond, "reason", None) == "Unschedulable"
        ):
            return f"Unschedulable: {getattr(cond, 'message', None) or ''}".strip()
    return None


def _workspace_prep_state(pod: object) -> Literal["running", "completed"] | None:
    """
    Report the workspace-prep init container's progress: ``"running"`` while
    the clone is under way or retrying after a failure, ``"completed"`` once it
    exited cleanly.

    :param pod: A ``V1Pod`` read from the API.
    :returns: The state, or ``None`` before the container first starts.
    """
    status = getattr(pod, "status", None)
    for cs in getattr(status, "init_container_statuses", None) or []:
        if getattr(cs, "name", None) == _INIT_CONTAINER_NAME:
            state = getattr(cs, "state", None)
            terminated = getattr(state, "terminated", None)
            if terminated is not None and getattr(terminated, "exit_code", None) == 0:
                return "completed"
            # A clone that fails within one poll is only seen as a restart.
            if (
                getattr(state, "running", None) is not None
                or terminated is not None
                or (getattr(cs, "restart_count", 0) or 0) > 0
            ):
                return "running"
    return None


class KubernetesSandboxLauncher(SandboxHostLauncher):
    """
    :class:`SandboxLauncher` for on-demand Kubernetes Jobs.

    Server-managed only and entrypoint-as-host: :meth:`provision` reserves a Job
    name, :meth:`start_host` creates a per-Job token Secret and a Job whose Pod
    template's init container prepares the workspace and whose main container runs
    ``omnigent host``. :meth:`resume` removes a dormant Job and its stale token
    Secret so the managed-host wake path can recreate both under the same sandbox
    id, while :meth:`terminate` permanently deletes them. The Job uses
    ``restartPolicy: OnFailure`` so the kubelet automatically restarts a crashed
    host container, providing automatic failover within the Job's
    ``backoffLimit``.  All transport rides the official ``kubernetes`` client's
    ``CoreV1Api`` and ``BatchV1Api`` built into an isolated
    :class:`~kubernetes.client.Configuration` (no global client-state mutation),
    preferring in-cluster ServiceAccount config and falling back to a kubeconfig.
    """

    provider: ClassVar[str] = "kubernetes"
    can_resume: ClassVar[bool] = True

    workload_kind: ClassVar[str] = "job"
    """What ``start_host`` calls the object it creates, for progress output.
    Overridden by subclasses that wrap the Pod in a different workload kind."""

    @property
    def capabilities(self) -> SandboxCapabilities:
        return SandboxCapabilities(
            cli_bootstrap=False,
            managed_launch=True,
            local_port_forward=False,
            resume_stopped=True,
            programmatic_terminate=True,
            classifies_runner_by_agent=True,
            # The init container clones repos in parallel. agent-sandbox
            # inherits this; managed launchers (Lakebox, Arca, …)
            # are on the exec-model branch and stay single-repo until they
            # opt in themselves.
            multi_repo=True,
            git_clone_options=True,
        )

    def __init__(
        self,
        *,
        image: str | None = None,
        namespace: str | None = None,
        env: Sequence[str] | None = None,
        secret_name: str | None = None,
        node_selector: dict[str, str] | None = None,
        service_account: str | None = None,
        kubeconfig: str | None = None,
        in_cluster: bool | None = None,
        resources: dict[str, object] | None = None,
        pvc_mounts: Sequence[Mapping[str, object]] | None = None,
        secret_mounts: Sequence[Mapping[str, object]] | None = None,
        tolerations: Sequence[Mapping[str, object]] | None = None,
        pod_ready_timeout_s: int | None = None,
        workspace_prep_timeout_s: int | None = None,
        runtime_class: str | None = None,
        home_size_limit: str | None = _HOME_SIZE_LIMIT_DEFAULT,
    ) -> None:
        """
        Store provider config for lazy use by :meth:`start_host` / :meth:`terminate`.

        No Kubernetes client is created here — the ``ApiClient`` and its two
        typed wrappers are built on first use by :meth:`_load_clients` so that
        constructing the launcher is always safe (no cluster reachability
        required) and so tests can inject fakes before the real client is
        created.

        :param home_size_limit: ``sizeLimit`` for the writable-HOME emptyDir
            of every Pod, or ``None`` for an unbounded emptyDir (the caller
            decides; ``sandbox.kubernetes.home_size_limit: null`` maps here).
        """
        self._image_ref = image
        self._namespace = namespace
        self._env_names = tuple(env) if env is not None else None
        self._secret_name = secret_name
        self._node_selector = dict(node_selector) if node_selector is not None else None
        self._service_account = service_account
        self._kubeconfig = kubeconfig
        self._in_cluster = in_cluster
        self._resources = resources
        self._pvc_mounts = list(pvc_mounts) if pvc_mounts else None
        self._secret_mounts = list(secret_mounts) if secret_mounts else None
        self._tolerations = list(tolerations) if tolerations else None
        self._pod_ready_timeout_s = pod_ready_timeout_s
        self._workspace_prep_timeout_s = workspace_prep_timeout_s
        self._runtime_class = runtime_class
        self._home_size_limit = home_size_limit
        self._core: k8s_client.CoreV1Api | None = None
        self._batch: k8s_client.BatchV1Api | None = None
        self._api_client: k8s_client.ApiClient | None = None

    # ── config / clients ────────────────────────────────────

    def _load_clients(
        self, *, retries: int | None = None
    ) -> tuple[k8s_client.CoreV1Api, k8s_client.BatchV1Api]:
        """
        Return the (lazily built) ``CoreV1Api`` and ``BatchV1Api``, loading
        cluster config into an isolated :class:`~kubernetes.client.Configuration`.

        :param retries: Override transport retries when building a new client;
            ``None`` keeps the SDK default. Cached clients are unchanged.
        :returns: The cached ``(CoreV1Api, BatchV1Api)`` bound to the isolated config.
        :raises click.ClickException: When neither config source is available.
        """
        if self._core is not None and self._batch is not None:
            return self._core, self._batch
        from kubernetes import client, config

        cfg = client.Configuration()
        kubeconfig_path = self._kubeconfig or os.environ.get(KUBECONFIG_ENV_VAR) or None
        try:
            if self._in_cluster is True:
                config.load_incluster_config(client_configuration=cfg)
            elif self._in_cluster is False:
                config.load_kube_config(config_file=kubeconfig_path, client_configuration=cfg)
            else:
                try:
                    config.load_incluster_config(client_configuration=cfg)
                except config.ConfigException:
                    config.load_kube_config(config_file=kubeconfig_path, client_configuration=cfg)
        except config.ConfigException as exc:
            raise click.ClickException(
                "Could not load Kubernetes configuration for the 'kubernetes' "
                "sandbox provider. In-cluster, mount the server pod's "
                "ServiceAccount token; out of cluster, set a kubeconfig "
                f"(KUBECONFIG or {KUBECONFIG_ENV_VAR}). Underlying error: {exc}"
            ) from exc
        if retries is not None:
            cfg.retries = retries
        self._api_client = client.ApiClient(cfg)
        self._core = client.CoreV1Api(self._api_client)
        self._batch = client.BatchV1Api(self._api_client)
        return self._core, self._batch

    def _load_core(self) -> k8s_client.CoreV1Api:
        """Return the cached ``CoreV1Api``."""
        core, _ = self._load_clients()
        return core

    def _load_batch(self) -> k8s_client.BatchV1Api:
        """Return the cached ``BatchV1Api``."""
        _, batch = self._load_clients()
        return batch

    def _close_clients(self) -> None:
        """
        Close the cached ``ApiClient`` (its urllib3 ``PoolManager``) and drop
        the cached handles.
        """
        api_client = self._api_client
        self._api_client = None
        self._core = None
        self._batch = None
        if api_client is not None:
            with contextlib.suppress(Exception):
                api_client.close()

    # ── resolution helpers ──────────────────────────────────

    def _name_env_override(
        self, env_var: str, *, kind: Literal["label", "subdomain"]
    ) -> str | None:
        """
        Read and validate a Kubernetes-name environment-variable override.

        Config-supplied names are validated at parse time, but env-var overrides
        bypass that parser, so they are validated here before reaching the spec.

        :param env_var: The environment variable to read.
        :param kind: RFC 1123 form to enforce — ``"label"`` or ``"subdomain"``.
        :returns: The validated value, or ``None`` when unset/empty.
        :raises click.ClickException: When the value is not a valid RFC 1123 name.
        """
        value = os.environ.get(env_var)
        if not value:
            return None
        _validate_k8s_name_env(value, env_var=env_var, kind=kind)
        return value

    def _resolve_image(self) -> str:
        """
        Resolve the host image: constructor → env override → default.

        :returns: The image reference to run.
        """
        return self._image_ref or os.environ.get(HOST_IMAGE_ENV_VAR) or DEFAULT_HOST_IMAGE

    def _resolve_namespace(self) -> str:
        """
        Resolve the namespace: constructor → env override → default.

        :returns: The namespace to create Pods in.
        :raises click.ClickException: When the env-var override is invalid.
        """
        return (
            self._namespace
            or self._name_env_override(NAMESPACE_ENV_VAR, kind="label")
            or _DEFAULT_NAMESPACE
        )

    def _resolve_secret(self) -> str | None:
        """
        Resolve the harness Secret name: constructor → env override → ``None``.

        :returns: The Secret name to project, or ``None`` for none.
        :raises click.ClickException: When the env-var override is invalid.
        """
        return (
            self._secret_name
            or self._name_env_override(SANDBOX_SECRET_ENV_VAR, kind="subdomain")
            or None
        )

    def _resolve_service_account(self) -> str:
        """
        Resolve the ServiceAccount: constructor → env override → default.

        :returns: The ServiceAccount the Pod runs as.
        :raises click.ClickException: When the env-var override is invalid.
        """
        return (
            self._service_account
            or self._name_env_override(SERVICE_ACCOUNT_ENV_VAR, kind="subdomain")
            or _DEFAULT_SERVICE_ACCOUNT
        )

    def _resolve_sandbox_env(self) -> dict[str, str]:
        """
        Resolve the literal env vars to inject into created Pods.

        Explicit constructor names win; otherwise
        :data:`SANDBOX_ENV_PASSTHROUGH_ENV_VAR` (comma-separated) applies. Values
        come from the server's own environment — a configured name that is unset
        there fails loud (silently launching without it would surface much later
        as an opaque failure inside the sandbox).

        :returns: Name → value mapping for literal Pod ``env``.
        :raises click.ClickException: When a configured name is unset in the
            server environment, names a reserved variable, or looks like a
            credential (use ``sandbox.kubernetes.secret_name`` for those).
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
            if name in _RESERVED_ENV_NAMES:
                raise click.ClickException(
                    f"sandbox env passthrough names '{name}', which is reserved "
                    "by the kubernetes sandbox (the launcher sets it on every "
                    f"pod) — remove it from sandbox.kubernetes.env / "
                    f"{SANDBOX_ENV_PASSTHROUGH_ENV_VAR}."
                )
            if _env_name_is_sensitive(name):
                raise click.ClickException(
                    f"sandbox env passthrough names '{name}', which looks like a "
                    "credential — its value would be stored in the Pod spec (and "
                    "etcd). Put it in the Secret named by "
                    "sandbox.kubernetes.secret_name (projected via envFrom) "
                    "instead, or rename it if it is not actually sensitive."
                )
            value = os.environ.get(name)
            if value is None:
                raise click.ClickException(
                    f"sandbox env passthrough names '{name}' but it is not set in "
                    "the server's environment — set it (or remove it from "
                    f"sandbox.kubernetes.env / {SANDBOX_ENV_PASSTHROUGH_ENV_VAR})."
                )
            resolved[name] = value
        return resolved

    # ── lifecycle ───────────────────────────────────────────

    def prepare(self) -> None:
        """
        Local preflight: verify the Kubernetes client is installed.

        Cluster reachability is not pre-checked — the first
        :meth:`start_host` call surfaces a config/connection error with the same
        clear message and cleans up after itself, so a separate probe would only
        open a client pool with no later op to close it.

        :raises click.ClickException: When the client is not installed.
        """
        _ensure_sdk()

    def provision(self, name: str) -> str:
        """
        Reserve a Job name for a managed launch — no Job is created here.

        Entrypoint-as-host: the Job (whose Pod boots running ``omnigent host``)
        is materialized by :meth:`start_host`, not here. ``provision`` only
        mints the DNS-label-safe name, so the server can register the launch
        token against it BEFORE the Job exists — closing the host dial-back
        race by construction.

        :param name: Human-readable label, e.g. ``"managed-a1b2c3d4"``.
        :returns: The reserved Job name (see :func:`_new_pod_name`).
        """
        return _new_pod_name(name)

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
        agent_name: str | None = None,
        on_stage: Callable[[str], None] | None = None,
    ) -> str:
        """
        Create the token Secret + runner Job and wait for the host to start.

        :param sandbox_id: The Job name from :meth:`provision`.
        :param token: The raw launch token, delivered via the per-Job Secret.
        :param host_id: Server-chosen host identity.
        :param host_name: Server-chosen host display name.
        :param server_url: URL the host dials back to.
        :param repos: Repositories the init container clones into
            ``<workspace>/<repo_name>`` in parallel; empty for an empty
            workspace. The returned path is the single clone directory when one
            repo is cloned, else the workspace root parenting them all.
        :param host_config: Deployment-supplied ``~/.omnigent/config.yaml``
            content the init container merges in before the host starts, or
            ``None``.
        :param agent_name: Server-resolved built-in agent name the session runs,
            stamped as the Job's ``omnigent.ai/agent`` classifier, or ``None`` to
            leave the runner unclassified.
        :param on_stage: Progress observer; invoked with ``"starting"``, then
            ``"cloning"`` once the init container is cloning *repos* and
            ``"starting"`` again once the host container runs.
        :returns: The absolute in-sandbox workspace path.
        :raises click.ClickException: When creation fails or the host does not
            start in time.
        """
        _ensure_sdk()
        from kubernetes.client.rest import ApiException
        from urllib3.exceptions import HTTPError

        namespace = self._resolve_namespace()
        image = self._resolve_image()
        env_literals = self._resolve_sandbox_env()
        secret_name = _token_secret_name(sandbox_id)
        workspace = f"{_HOME_DIR}/workspace"
        if on_stage is not None:
            on_stage("starting")
        core = self._load_core()
        click.echo(
            f"▸ Creating Kubernetes {self.workload_kind} '{sandbox_id}' in "
            f"namespace '{namespace}' from {image}"
        )
        try:
            try:
                manifest = build_job_manifest(
                    job_name=sandbox_id,
                    namespace=namespace,
                    image=image,
                    service_account=self._resolve_service_account(),
                    host_id=host_id,
                    host_name=host_name,
                    server_url=server_url,
                    token_secret_name=secret_name,
                    harness_secret=self._resolve_secret(),
                    env_literals=env_literals,
                    node_selector=self._node_selector,
                    workspace=workspace,
                    repos=repos,
                    host_config=host_config,
                    resources=self._resources,
                    pvc_mounts=self._pvc_mounts,
                    secret_mounts=self._secret_mounts,
                    tolerations=self._tolerations,
                    agent_name=agent_name,
                    runtime_class=self._runtime_class,
                    home_size_limit=self._home_size_limit,
                )
                # Secret before Job so the Pod's secretKeyRef resolves
                # immediately.
                core.create_namespaced_secret(
                    namespace,
                    cast(
                        "k8s_client.V1Secret",
                        build_token_secret_manifest(
                            secret_name=secret_name, namespace=namespace, token=token
                        ),
                    ),
                    _request_timeout=_POD_READY_REQUEST_TIMEOUT_S,
                )
                self._create_workload(namespace, manifest)
            except (ApiException, HTTPError) as exc:
                self._best_effort_delete(namespace, sandbox_id, secret_name)
                if isinstance(exc, ApiException):
                    raise click.ClickException(
                        _format_api_error("create sandbox job", sandbox_id, exc)
                    ) from exc
                raise click.ClickException(
                    f"timed out creating Kubernetes job '{sandbox_id}' ({_api_reason(exc)})"
                ) from exc

            try:
                self._wait_for_pod_running(
                    namespace, sandbox_id, on_stage=on_stage, cloning=bool(repos)
                )
            except BaseException:
                self._best_effort_delete(namespace, sandbox_id, secret_name)
                raise
        finally:
            self._close_clients()
        if repos and on_stage is not None:
            on_stage("starting")
        click.echo(f"  → {self.workload_kind} '{sandbox_id}' is starting the host")
        # One repo → drop the agent straight into it; several (or none) → the
        # workspace root that parents every clone.
        return f"{workspace}/{repos[0].repo_name}" if len(repos) == 1 else workspace

    def _create_workload(self, namespace: str, manifest: dict[str, object]) -> None:
        """
        Create the object that runs the sandbox host from a Job manifest.

        Seam for subclasses that wrap the same Pod template in a different
        workload kind: see
        :class:`~omnigent.onboarding.sandboxes.agent_sandbox.AgentSandboxLauncher`.

        :param namespace: Namespace to create the object in.
        :param manifest: The manifest from :func:`build_job_manifest`.
        """
        self._load_batch().create_namespaced_job(
            namespace,
            cast("k8s_client.V1Job", manifest),
            _request_timeout=_POD_READY_REQUEST_TIMEOUT_S,
        )

    def _find_job_pod(self, namespace: str, job_name: str) -> str | None:
        """
        Find the active Pod spawned by a Job using the ``job-name`` label.

        Filters out Pods with a ``deletionTimestamp`` (being torn down) and
        prefers a running Pod over a pending one when a replacement exists.
        Re-raises 401/403 so RBAC misconfigurations surface immediately
        instead of masquerading as a readiness timeout.

        :param namespace: Namespace the Job lives in.
        :param job_name: The Job whose child Pod to find.
        :returns: The Pod name, or ``None`` when no child Pod exists yet.
        :raises click.ClickException: On a 401/403 from the apiserver.
        """
        from kubernetes.client.rest import ApiException
        from urllib3.exceptions import HTTPError

        try:
            pod_list = self._load_core().list_namespaced_pod(
                namespace,
                label_selector=f"job-name={job_name}",
                _request_timeout=_POD_READY_REQUEST_TIMEOUT_S,
            )
        except ApiException as exc:
            if getattr(exc, "status", None) in (401, 403):
                raise click.ClickException(
                    _format_api_error("list sandbox pods", job_name, exc)
                ) from exc
            return None
        except HTTPError:
            return None
        items = getattr(pod_list, "items", None) or []
        # Filter out Pods being deleted and prefer the one most likely alive.
        alive = [
            p
            for p in items
            if not getattr(getattr(p, "metadata", None), "deletion_timestamp", None)
        ]
        if not alive:
            return None
        # Prefer a Running Pod over Pending/other when a replacement exists.
        for p in alive:
            if _pod_phase(p) == "Running":
                return getattr(getattr(p, "metadata", None), "name", None)
        return getattr(getattr(alive[0], "metadata", None), "name", None)

    def _wait_for_pod_running(
        self,
        namespace: str,
        job_name: str,
        *,
        on_stage: Callable[[str], None] | None = None,
        cloning: bool = False,
    ) -> None:
        """
        Block until the Job's child Pod's main container is running,
        fast-failing on genuinely terminal states.

        Finds the Job's child Pod via the ``job-name`` label selector, then
        polls it.  ``phase == Running`` means every init container succeeded
        and the host container started — the handoff point to the shared
        online poll.

        The pod-ready budget bounds scheduling and the image pull. Once the
        repository clone is seen running, the wait switches to the
        workspace-prep budget.

        :param namespace: Namespace the Job lives in.
        :param job_name: The Job whose child Pod to wait on.
        :param on_stage: Progress observer told ``"cloning"`` when the clone
            starts.
        :param cloning: Whether the init container clones repositories; without
            a clone, workspace prep stays on the pod-ready budget.
        :raises click.ClickException: On a terminal state or timeout.
        """
        from kubernetes.client.rest import ApiException
        from urllib3.exceptions import HTTPError

        core = self._load_core()
        pod_ready_timeout_s = _resolve_pod_ready_timeout_s(self._pod_ready_timeout_s)
        prep_timeout_s = _resolve_workspace_prep_timeout_s(self._workspace_prep_timeout_s)
        budget_s = pod_ready_timeout_s
        deadline = time.monotonic() + budget_s
        preparing = False
        clone_started = False
        last_reason: str | None = None
        pod_name: str | None = None
        while True:
            # Discover the child Pod if we haven't yet.
            if pod_name is None:
                pod_name = self._find_job_pod(namespace, job_name)
                if pod_name is None:
                    if time.monotonic() >= deadline:
                        raise click.ClickException(
                            f"Kubernetes sandbox job '{job_name}' did not create a "
                            f"child pod within {budget_s}s."
                        )
                    time.sleep(_POD_READY_POLL_S)
                    continue

            try:
                pod = core.read_namespaced_pod(
                    pod_name, namespace, _request_timeout=_POD_READY_REQUEST_TIMEOUT_S
                )
            except ApiException as exc:
                if getattr(exc, "status", None) in (401, 403):
                    raise click.ClickException(
                        _format_api_error("read sandbox pod", pod_name, exc)
                    ) from exc
                if getattr(exc, "status", None) == 404:
                    # Under OnFailure the Job may replace the Pod (eviction,
                    # preemption, node drain) — re-discover instead of failing.
                    replaced_pod_name = pod_name
                    pod_name = None
                    clone_started = False
                    if preparing:
                        preparing = False
                        budget_s = pod_ready_timeout_s
                        deadline = time.monotonic() + pod_ready_timeout_s
                    if time.monotonic() >= deadline:
                        raise click.ClickException(
                            self._pod_failure_message(
                                namespace,
                                replaced_pod_name,
                                "disappeared and could not be rediscovered before the "
                                f"{budget_s}s deadline",
                            )
                        ) from exc
                    time.sleep(_POD_READY_POLL_S)
                    continue
                last_reason = _api_reason(exc)
                if time.monotonic() >= deadline:
                    raise click.ClickException(
                        self._pod_failure_message(
                            namespace,
                            pod_name,
                            f"could not be read before the {budget_s}s deadline ({last_reason})",
                        )
                    ) from exc
                time.sleep(_POD_READY_POLL_S)
                continue
            except HTTPError as exc:
                last_reason = _api_reason(exc)
                if time.monotonic() >= deadline:
                    raise click.ClickException(
                        self._pod_failure_message(
                            namespace,
                            pod_name,
                            f"could not be read before the {budget_s}s deadline ({last_reason})",
                        )
                    ) from exc
                time.sleep(_POD_READY_POLL_S)
                continue

            # Check for terminal failure BEFORE accepting Running — under
            # OnFailure a crash-looping container leaves the phase at Running
            # (host) or Pending (init), so phase alone is not proof of liveness.
            failure = _terminal_failure(pod)
            if failure is not None:
                container, summary = failure
                raise click.ClickException(
                    self._pod_failure_message(
                        namespace, pod_name, summary, log_container=container, pod=pod
                    )
                )
            phase = _pod_phase(pod)
            if phase == "Running":
                return
            fatal = _fatal_waiting_reason(pod)
            if fatal is not None:
                raise click.ClickException(
                    self._pod_failure_message(
                        namespace, pod_name, f"container cannot start ({fatal})"
                    )
                )
            # The clone budget starts once per Pod and survives init-container
            # restarts; a finished clone or a replacement Pod returns to the
            # pod-ready budget.
            prep_state = _workspace_prep_state(pod)
            if prep_state == "running" and cloning and not clone_started:
                clone_started = preparing = True
                budget_s = prep_timeout_s
                deadline = time.monotonic() + prep_timeout_s
                self._extend_for_workspace_prep(namespace, job_name, prep_timeout_s)
                if on_stage is not None:
                    on_stage("cloning")
            elif prep_state == "completed" and preparing:
                preparing = False
                budget_s = pod_ready_timeout_s
                deadline = time.monotonic() + pod_ready_timeout_s
            last_reason = _current_wait_reason(pod) or last_reason
            if time.monotonic() >= deadline:
                if preparing:
                    raise click.ClickException(
                        self._pod_failure_message(
                            namespace,
                            pod_name,
                            f"was still preparing its workspace after {prep_timeout_s}s",
                            log_container=_INIT_CONTAINER_NAME,
                        )
                    )
                detail = f"; last reason: {last_reason}" if last_reason else ""
                raise click.ClickException(
                    self._pod_failure_message(
                        namespace,
                        pod_name,
                        f"did not start within {budget_s}s "
                        f"(last phase '{phase or 'unknown'}'{detail})",
                    )
                )
            time.sleep(_POD_READY_POLL_S)

    def _extend_for_workspace_prep(
        self, namespace: str, workload_name: str, prep_timeout_s: int
    ) -> None:
        """
        Keep the workload alive while its clone runs. Jobs have no expiry to
        extend; see :class:`~omnigent.onboarding.sandboxes.agent_sandbox.AgentSandboxLauncher`.

        :param namespace: Namespace the workload lives in.
        :param workload_name: The workload whose clone just started.
        :param prep_timeout_s: The clone budget now in effect.
        """

    def _pod_failure_message(
        self,
        namespace: str,
        pod_name: str,
        summary: str,
        *,
        log_container: str | None = None,
        pod: object | None = None,
    ) -> str:
        """
        Build a pod-start failure message with recent events, an optional
        container log tail, and a ``kubectl describe`` pointer.

        Events carry the scheduler/kubelet's own reason; the log tail carries
        the failed container's own output (e.g. the git clone error). Both are
        best-effort — a lookup that itself errors is omitted, never masking the
        real failure.

        :param namespace: Namespace the Pod lives in.
        :param pod_name: The failed Pod.
        :param summary: What went wrong.
        :param log_container: Container whose log tail to append, or ``None``.
        :param pod: The Pod as last read. When the container's last attempt
            failed, its log is the tail, not the current attempt's progress.
        :returns: The full error message.
        """
        message = f"Kubernetes sandbox pod '{pod_name}' {summary}."
        events = self._recent_events(namespace, pod_name)
        if events:
            message += f" Recent events: {events}"
        if log_container is not None:
            failed_attempt = pod is not None and _container_failed_attempt(pod, log_container)
            tail = self._pod_log_tail(
                namespace, pod_name, log_container, failed_attempt=failed_attempt
            ).strip()
            if tail:
                message += f" Container '{log_container}' log tail: {tail[-1500:]}"
        message += f" Inspect with `kubectl describe pod {pod_name} -n {namespace}`."
        return message

    def _recent_events(self, namespace: str, pod_name: str) -> str:
        """
        Return a compact ``reason: message`` summary of the Pod's recent events,
        or empty when none are available.

        :param namespace: Namespace the Pod lives in.
        :param pod_name: The Pod to fetch events for.
        :returns: A ``"; "``-joined summary, or ``""``.
        """
        from kubernetes.client.rest import ApiException
        from urllib3.exceptions import HTTPError

        try:
            event_list = self._load_core().list_namespaced_event(
                namespace,
                field_selector=f"involvedObject.name={pod_name}",
                _request_timeout=_POD_READY_REQUEST_TIMEOUT_S,
            )
        except (ApiException, HTTPError):
            return ""
        parts: list[str] = []
        for event in getattr(event_list, "items", None) or []:
            reason = getattr(event, "reason", None)
            message = getattr(event, "message", None)
            if reason or message:
                parts.append(f"{reason or '?'}: {message or ''}".strip())
        return "; ".join(parts)

    def _pod_log_tail(
        self,
        namespace: str,
        pod_name: str,
        container: str,
        *,
        failed_attempt: bool = False,
    ) -> str:
        """
        Return the last :data:`_LOG_TAIL_LINES` lines of a container's log, or
        empty when unavailable.

        When the container's last attempt failed, the previous attempt's log is
        the tail: a retry that is still connecting prints progress that hides the
        fatal error. Otherwise the current attempt is read, falling back to the
        previous one when it is still empty.

        :param namespace: Namespace the Pod lives in.
        :param pod_name: The Pod to read logs from.
        :param container: The container whose log to tail.
        :param failed_attempt: Read the failed (previous) attempt first.
        :returns: The log tail, or ``""``.
        """
        from kubernetes.client.rest import ApiException
        from urllib3.exceptions import HTTPError

        core = self._load_core()
        for previous in (True, None) if failed_attempt else (None, True):
            try:
                log = cast(
                    str,
                    core.read_namespaced_pod_log(
                        pod_name,
                        namespace,
                        container=container,
                        previous=previous,
                        tail_lines=_LOG_TAIL_LINES,
                        _request_timeout=_POD_READY_REQUEST_TIMEOUT_S,
                    ),
                )
            except (ApiException, HTTPError):
                continue
            if log.strip():
                return log
        return ""

    def _best_effort_delete(self, namespace: str, job_name: str, secret_name: str) -> None:
        """
        Delete a Job (cascading to its Pods) and its token Secret, swallowing
        any failure.

        :param namespace: Namespace the objects live in.
        :param job_name: The Job to delete.
        :param secret_name: The token Secret to delete.
        """
        from kubernetes.client.rest import ApiException
        from urllib3.exceptions import HTTPError

        core = self._load_core()
        batch = self._load_batch()

        def _warn(kind: str, detail: str) -> None:
            click.echo(
                f"  → warning: could not clean up {kind} for '{job_name}': {detail}",
                err=True,
            )

        from kubernetes import client as k8s

        # propagationPolicy=Foreground cascades delete to the Job's child Pods.
        delete_opts = k8s.V1DeleteOptions(propagation_policy="Foreground")

        deletes: tuple[tuple[str, Callable[[], object]], ...] = (
            (
                "job",
                lambda: batch.delete_namespaced_job(
                    job_name,
                    namespace,
                    body=delete_opts,
                    _request_timeout=_POD_READY_REQUEST_TIMEOUT_S,
                ),
            ),
            (
                "secret",
                lambda: core.delete_namespaced_secret(
                    secret_name,
                    namespace,
                    _request_timeout=_POD_READY_REQUEST_TIMEOUT_S,
                ),
            ),
        )
        for kind, delete in deletes:
            try:
                delete()
            except ApiException as exc:
                if getattr(exc, "status", None) == 404:
                    if kind == "job":
                        # No Job exists — try deleting a bare Pod left by the
                        # pre-Job launcher so in-flight sandboxes are cleaned up.
                        with contextlib.suppress(ApiException, HTTPError):
                            core.delete_namespaced_pod(
                                job_name,
                                namespace,
                                _request_timeout=_POD_READY_REQUEST_TIMEOUT_S,
                            )
                else:
                    _warn(kind, _api_reason(exc))
            except HTTPError as exc:
                _warn(kind, _api_reason(exc))

    def terminate(self, sandbox_id: str) -> None:
        """
        Delete a sandbox Job (cascading to its Pods) and its token Secret,
        releasing compute.

        Idempotent: an object that no longer exists (404) is success. A
        transient timeout/connection error is retried a few bounded times
        before giving up best-effort.

        :param sandbox_id: The Job to delete.
        :raises click.ClickException: On an API delete failure other than
            not-found.
        """
        _ensure_sdk()
        from kubernetes import client as k8s

        namespace = self._resolve_namespace()
        secret_name = _token_secret_name(sandbox_id)
        delete_opts = k8s.V1DeleteOptions(propagation_policy="Foreground")
        # Delete all resources independently — a failure on one (e.g. a 403
        # on jobs:delete during a Role rollout) must not skip the others, or the
        # token Secret leaks with a valid launch token for up to 7 days.
        first_error: click.ClickException | None = None
        try:
            for kind, name, delete in (
                (
                    "job",
                    sandbox_id,
                    lambda: self._load_batch().delete_namespaced_job(
                        sandbox_id,
                        namespace,
                        body=delete_opts,
                        _request_timeout=_POD_READY_REQUEST_TIMEOUT_S,
                    ),
                ),
                # TODO(v0.29): remove this entry once all runners have rolled
                # past v0.28 — bare Pods are no longer created. Keep in sync
                # with the pods:create/delete TODO in role.yaml.
                # Fall back to deleting a bare Pod left by the pre-Job
                # launcher. Child Pods are named <job>-<rand5> so this only
                # targets pre-migration bare Pods whose name IS sandbox_id.
                (
                    "pod",
                    sandbox_id,
                    lambda: self._load_core().delete_namespaced_pod(
                        sandbox_id,
                        namespace,
                        _request_timeout=_POD_READY_REQUEST_TIMEOUT_S,
                    ),
                ),
                (
                    "secret",
                    secret_name,
                    lambda: self._load_core().delete_namespaced_secret(
                        secret_name,
                        namespace,
                        _request_timeout=_POD_READY_REQUEST_TIMEOUT_S,
                    ),
                ),
            ):
                try:
                    self._delete_with_retry(kind, name, delete)
                except click.ClickException as exc:
                    if first_error is None:
                        first_error = exc
        finally:
            self._close_clients()
        if first_error is not None:
            raise first_error

    def resume(self, sandbox_id: str) -> None:
        """
        Prepare a dormant Kubernetes sandbox for recreation in place.

        Kubernetes Jobs cannot be restarted after their host process exits.
        Remove the old Job and launch-token Secret so the shared managed-host
        wake path can call :meth:`start_host` with the same sandbox id and a
        freshly armed token. Operator-managed PVCs are external resources and
        are not touched.

        :param sandbox_id: The dormant Job name to recreate.
        :raises click.ClickException: On an API delete failure other than
            not-found, or when Job deletion cannot be confirmed in time.
        """
        click.echo(f"▸ Resuming Kubernetes sandbox '{sandbox_id}'")
        self.terminate(sandbox_id)
        self._wait_for_job_deleted(sandbox_id)

    def _wait_for_job_deleted(self, sandbox_id: str) -> None:
        """
        Wait for the old Job to release its name before recreation.

        Foreground deletion can leave a Job visible after DELETE returns.
        This wait starts after :meth:`terminate`; it is not a total wake budget.

        :param sandbox_id: The Job name to reuse.
        :raises click.ClickException: On a non-retryable API error or timeout.
        """
        _ensure_sdk()
        from kubernetes.client.rest import ApiException
        from urllib3.exceptions import HTTPError, InvalidHeader
        from urllib3.util.retry import Retry

        namespace = self._resolve_namespace()
        deadline = time.monotonic() + _RESUME_DELETE_TIMEOUT_S
        last_observation = "no Job read completed"
        self._close_clients()
        try:
            # This loop owns retries, including the API's Retry-After delay.
            _, batch = self._load_clients(retries=0)
            while (remaining := deadline - time.monotonic()) > 0:
                poll_delay = _RESUME_DELETE_POLL_S
                try:
                    batch.read_namespaced_job(
                        sandbox_id,
                        namespace,
                        _request_timeout=min(_POD_READY_REQUEST_TIMEOUT_S, remaining),
                    )
                    last_observation = "Job still present"
                except ApiException as exc:
                    status = exc.status
                    if status == 404:
                        return
                    if status not in (429, 503):
                        raise click.ClickException(
                            _format_api_error("check deletion of sandbox job", sandbox_id, exc)
                        ) from exc
                    last_observation = f"last check failed: {_api_reason(exc)}"
                    retry_after = (exc.headers or {}).get("Retry-After")
                    with contextlib.suppress(InvalidHeader):
                        poll_delay = max(poll_delay, Retry().parse_retry_after(retry_after or "0"))
                except HTTPError as exc:
                    last_observation = f"last check failed: {_api_reason(exc)}"
                remaining = max(0.0, deadline - time.monotonic())
                time.sleep(min(poll_delay, remaining))
            raise click.ClickException(
                f"Timed out confirming deletion of sandbox job '{sandbox_id}' within "
                f"{_RESUME_DELETE_TIMEOUT_S:g}s; {last_observation}"
            )
        finally:
            self._close_clients()

    def _delete_with_retry(self, kind: str, name: str, delete: Callable[[], object]) -> None:
        """
        Run *delete* with bounded retries on a transient timeout/connection
        error, treating 404 as success and never raising on a transient failure.

        :param kind: The object kind, for the warning, e.g. ``"pod"``.
        :param name: The object name, for the warning/error.
        :param delete: The zero-arg delete call.
        :raises click.ClickException: On an ``ApiException`` other than 404.
        """
        from kubernetes.client.rest import ApiException
        from urllib3.exceptions import HTTPError

        reason = ""
        for attempt in range(_DELETE_MAX_ATTEMPTS):
            try:
                delete()
                return
            except ApiException as exc:
                if getattr(exc, "status", None) == 404:
                    return
                raise click.ClickException(_format_api_error(f"delete {kind}", name, exc)) from exc
            except HTTPError as exc:
                reason = _api_reason(exc)
            if attempt + 1 < _DELETE_MAX_ATTEMPTS:
                time.sleep(_DELETE_BACKOFF_S)
        click.echo(
            f"  → warning: could not delete Kubernetes {kind} '{name}' after "
            f"{_DELETE_MAX_ATTEMPTS} attempts ({reason}); it may still exist "
            "and carries the omnigent managed-by/role labels for GC.",
            err=True,
        )
