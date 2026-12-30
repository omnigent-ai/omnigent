"""Server-launched sandbox hosts for ``host_type="managed"`` sessions.

The external host flow has a human run ``omnigent host`` on their own
machine. The managed flow replaces the human: when a session is created
with ``host_type="managed"``, the server provisions a cloud sandbox,
starts ``omnigent host`` inside it, and waits for that host to
register — after which the session rides the exact same host-launch
machinery an external host uses (binding token, ``host.launch_runner``
frame, runner tunnel).

The host's identity is DURABLE while its sandbox is not: the ``hosts``
row carries the managed columns (launch-token digest + expiry,
provider, sandbox id), and a relaunch overwrites them in place — a new
sandbox generation under the same ``host_id``, so session bindings
survive a sandbox dying at the provider's lifetime cap.

The sandbox host authenticates back with a dedicated launch token the
server mints per launch (see
:meth:`omnigent.stores.host_store.HostStore.register_managed_host`,
:meth:`omnigent.stores.host_store.HostStore.replace_managed_host_sandbox`, and
the managed-token branch in
:mod:`omnigent.server.routes.host_tunnel`) — the user's own
credentials never enter the sandbox.

How a deployment supplies the sandbox backend (two paths, one seam —
:class:`ManagedSandboxConfig` carries a launcher FACTORY, so embedding
deployments inject custom launchers the same way they inject custom
stores into ``create_app``):

1. **Server YAML** (OSS / self-hosted): :func:`parse_sandbox_config`
   builds the config from the ``sandbox:`` section
   (``omnigent server -c`` / ``OMNIGENT_CONFIG`` /
   ``<data_dir>/config.yaml``)::

       sandbox:
         # lakebox|databricks|modal|daytona|blaxel|boxlite|cwsandbox|islo|
         # e2b|openshell|kubernetes|microsandbox|gensee
         provider: modal
         server_url: https://omnigent.example.com
         # For SEVERAL providers, replace `provider:` with a `providers:`
         # list (mutually exclusive); a create picks one by name via
         # `sandbox_provider`, else the first. See parse_sandbox_config.
         shutdown_drain_s: 0      # optional; deployment-wide. Seconds a
                                  # shutting-down server waits for in-flight
                                  # launches to bind their host; needs another
                                  # replica to take the host (default: 0)
         stop_on_archive: false   # optional; per provider (a top-level value
                                  # is every `providers:` entry's default).
                                  # Stop (not delete) a session's sandbox when
                                  # the session is archived and no other
                                  # session uses its host; the next message
                                  # resumes it. Only for providers that can
                                  # resume a stopped sandbox (default: false)
         reaper:                  # optional; deployment-wide, not per-provider
           enabled: true          # default: false
           terminate_after_offline_days: 30  # default: 30 days
           sweep_interval_s: 86400            # default: 1 day
         host_config:             # optional; provider-agnostic. Verbatim
                                  # in-sandbox ~/.omnigent/config.yaml content,
                                  # installed before `omnigent host` starts
                                  # (e.g. route the `pi` harness through a
                                  # self-hosted gateway). Server-managed:
                                  # entries injected earlier are replaced or
                                  # removed on the next launch/resume; user
                                  # config in the sandbox survives. Keep
                                  # secrets out via api_key_ref: env: —
                                  # resolved in the SANDBOX env (harness
                                  # Secret / provider env lane).
           providers:
             litellm:
               kind: gateway
               default: [pi]
               openai:
                 base_url: http://litellm.litellm.svc.cluster.local/v1
                 api_key_ref: env:LITELLM_API_KEY
                 wire_api: chat
         modal:                   # optional block
           image: docker.io/me/omnigent-host:latest  # default: official image
           secrets: [omnigent-llm]  # Modal secrets injected as sandbox env
                                     # (harness LLM keys, gateway URLs)
         boxlite:                 # optional block (provider: boxlite)
           image: docker.io/me/omnigent-host:latest    # shared; default: official
           env: [OPENAI_API_KEY, GIT_TOKEN]            # shared; SERVER env var NAMES
           disk_size_gb: 100                           # shared; default: SDK default
           cpus: 2                                     # shared; default: 2
           memory_mib: 4096                            # shared; default: 4096
           # exactly one mode (mutually exclusive):
           cloud: {endpoint: https://boxlite.example.com:8100}  # CLOUD; key: BOXLITE_API_KEY env
           # local: {home_dir: /data/boxlite, registry: {...}}  # LOCAL (default if omitted)
         daytona:                 # optional block (provider: daytona)
           # snapshot: omnigent-host  # a registered Daytona image name instead of image
           image: docker.io/me/omnigent-host:latest  # default: official image
           env: [OPENAI_API_KEY, GIT_TOKEN]  # SERVER env var NAMES whose
                                             # values are injected as
                                             # sandbox env
           cpu: 4                 # optional; CPU cores, default: 2
           memory: 8              # optional; GiB, default: 4
           disk: 20               # optional; GiB, default: Daytona's
           auto_stop_minutes: 60  # optional; minutes without a keepalive
                                  # before Daytona stops a sandbox
                                  # (default: 24 hours)
           auto_delete_interval: 60  # optional; minutes a STOPPED sandbox
                                     # lingers before Daytona deletes it
                                     # (default: never)
           secrets: {MY_API_KEY: MY_API_KEY}  # optional; pre-created project secret
         blaxel:                  # optional block (provider: blaxel)
           image: blaxel/omnigent-host:TAG  # optional fixed tag override
           env: [OPENAI_API_KEY, GIT_TOKEN]  # SERVER env var NAMES
           region: us-was-1       # optional
           memory_mb: 4096        # optional; default: 4096
           ttl: 24h               # optional; default maximum age: 24h
         islo:                    # optional block (provider: islo)
           image: docker.io/me/omnigent-host:latest  # default: official image
           env: [OPENAI_API_KEY, GIT_TOKEN]  # SERVER env var NAMES injected
                                             # as sandbox env
           base_url: https://api.islo.dev    # optional API override
           gateway_profile: default          # optional Islo gateway profile
           snapshot_name: warm-host          # optional Islo snapshot name
           workdir: /root/workspace          # optional sandbox workdir
           vcpus: 2
           memory_mb: 4096
           disk_gb: 20
          idle_pause_after_s: 900           # optional; null disables idle pause
         openshell:               # optional block (provider: openshell)
           image: docker.io/me/omnigent-host:latest  # default: official image
           env: [OPENAI_API_KEY, GIT_TOKEN]  # SERVER env var NAMES injected
                                             # as sandbox env
           cluster: my-gateway              # optional OpenShell gateway name
         microsandbox:            # optional block (provider: microsandbox)
           image: docker.io/me/omnigent-host:latest  # default: official image
           env: [OPENAI_API_KEY, GIT_TOKEN]  # SERVER env var NAMES injected
                                             # as sandbox env
           cpus: 2                           # default 2
           memory_mib: 4096                  # default 4096
           idle_timeout_s: 86400             # default 24h; 0 disables draining
           network: host                     # host (default)|public-only|all
           host_ports: [8317]                # extra guest-to-host ports (the
                                             # server_url port is always allowed)
         gensee:                 # optional block (provider: gensee)
           endpoint: https://sandbox.gensee.ai
           api_token_env: GENSEE_CONTROLLER_API_TOKEN
           workspace_root: /mnt/gensee-tclone/workspaces
           env: [OPENAI_API_KEY, GIT_TOKEN]  # SERVER env var NAMES injected
         lambda_microvm:          # optional block (provider: lambda_microvm)
           region: us-east-1                 # AWS region (default: ambient boto3)
           image_identifier: arn:aws:lambda:us-east-1:123:microvm-image:omnigent-host
           image_version: "1.0"              # optional; default: latest
           execution_role_arn: arn:aws:iam::123:role/omnigent-microvm-exec
           env: [ANTHROPIC_API_KEY, GIT_TOKEN]  # SERVER env var NAMES injected
                                                # as MicroVM env

   Most providers default to a public prebaked host image, so
   ``provider`` + ``server_url`` is a complete config. Gensee instead starts a
   provider-managed runtime. Registry-backed
   providers use ``ghcr.io/omnigent-ai/omnigent-host:latest`` (see
   :data:`omnigent.onboarding.sandboxes.base.DEFAULT_HOST_IMAGE`); Blaxel uses
   ``blaxel/omnigent-host:latest``, which adds its required ``sandbox-api``.
   Both defaults remain overridable. Use a private immutable Blaxel image when
   a production rollout must stay on fixed image contents.
   Provider credentials are NOT in this file
   (12-factor): the Modal launcher reads ``MODAL_TOKEN_ID`` /
   ``MODAL_TOKEN_SECRET`` (or ``~/.modal.toml``) and the Daytona
   launcher reads ``DAYTONA_API_KEY`` (plus optional ``DAYTONA_TARGET`` /
   ``DAYTONA_OUTBOUND_PROXY_URL`` / ``DAYTONA_OUTBOUND_PROXY_CREDENTIALS_SECRET``),
   and the Islo launcher
   reads ``ISLO_API_KEY`` (plus optional ``ISLO_BASE_URL``) from the
   server process environment. Gensee reads the environment variable named by
   ``sandbox.gensee.api_token_env`` (``GENSEE_CONTROLLER_API_TOKEN`` by
   default). The Blaxel launcher reads ``BL_WORKSPACE``
   and ``BL_API_KEY`` or the local ``bl login`` profile. The OpenShell
   launcher needs no API key:
   it connects to the gateway made active with ``openshell gateway
   select`` (``$OPENSHELL_GATEWAY`` / ``~/.config/openshell/active_gateway``,
   or ``sandbox.openshell.cluster``), so the server process needs
   OpenShell gateway access. The microsandbox launcher needs no
   credentials at all: VMs run embedded on the server host itself
   (Apple Silicon macOS / KVM Linux). The ``databricks`` launcher runs
   each sandbox as the user who owns it, through that user's Databricks
   account connection (``OMNIGENT_DATABRICKS_CLIENT_ID`` /
   ``_CLIENT_SECRET``), in the workspace ``sandbox.databricks.workspace_host`` names.
   Behind the Databricks Apps OAuth proxy set
   ``sandbox.databricks.proxy_bearer: true`` (see
   :mod:`omnigent.util.proxy_bearer`).
   The ``lambda_microvm`` launcher reads AWS credentials from the server's
   ambient boto3 chain (profile / environment / instance role) and needs a
   prebuilt MicroVM image (``sandbox.lambda_microvm.image_identifier``).
   Every provider except
   ``lakebox`` has managed-launch support; ``lakebox`` parses but
   rejects at launch.

2. **Direct construction** (embedding deployments): build
   :class:`ManagedSandboxConfig` with a custom
   :class:`~omnigent.onboarding.sandboxes.base.SandboxLauncher`
   factory and pass it to ``create_app(sandbox_config=…)``::

       ManagedSandboxConfig(
           server_url=public_url,
           launcher_factory=lambda: MySandboxLauncher(...),
           token_ttl_s=7 * 24 * 3600,
       )

   A managed-only launcher implements ``prepare`` / ``provision`` /
   ``run`` / ``terminate``; the CLI-bootstrap primitives default to
   capability errors and need no overrides.
"""

from __future__ import annotations

import asyncio
import itertools
import json
import logging
import math
import os
import posixpath
import re
import secrets
import time
import uuid
from collections.abc import AsyncIterator, Awaitable, Callable, Iterator, Mapping, Sequence
from contextlib import asynccontextmanager, contextmanager, nullcontext, suppress
from dataclasses import dataclass, replace
from dataclasses import field as dataclass_field
from functools import partial
from typing import TYPE_CHECKING, Any, Protocol, cast

import click
from fastapi import HTTPException

from omnigent.chrome_browser_desktop_binding import SERVER_OWNED_LABEL_PREFIX
from omnigent.db.db_models import LABEL_VALUE_MAX_LEN
from omnigent.db.utils import builtin_agent_id, now_epoch
from omnigent.db.workspace_cache import WorkspaceScopedCache
from omnigent.debug_logging import debug_event
from omnigent.errors import ErrorCode, OmnigentError
from omnigent.inner._subprocess_lifecycle import await_cleanup_task, await_joined, to_thread_joined
from omnigent.onboarding.sandboxes.base import (
    OwnerCredentialMissingError,
    SandboxCapabilityError,
    SandboxGoneError,
    SandboxLifecycle,
    resolve_managed_keepalive_interval_s,
)
from omnigent.onboarding.sandboxes.profiles import PROFILE_ID_PATTERN
from omnigent.onboarding.sandboxes.registry import SandboxRegistryError

# RepoWorkspace lives in the launcher's own package so a launcher can accept it
# without importing omnigent.server; re-exported here (its parser is here) so
# existing `from omnigent.server.managed_hosts import RepoWorkspace` keeps working.
from omnigent.onboarding.sandboxes.types import GitCloneOptions, RepoWorkspace
from omnigent.server.feature_flags import (
    managed_resume_single_flight_enabled,
    shared_launch_failure_streaks_enabled,
)

# Launcher calls run on their own pool (see its module docstring) so a slow
# provider poll cannot occupy a default-executor thread the rest of the
# server needs for store and RPC work.
from omnigent.server.launcher_executor import run_launcher_call
from omnigent.stores.host_store import (
    MANAGED_RECOVERY_LEASE,
    MANAGED_RESUME_LEASE,
    Host,
    HostStore,
    host_is_live,
)

if TYPE_CHECKING:
    from omnigent.onboarding.sandboxes import SandboxHostLauncher
    from omnigent.server.session_mcp_selection import SessionMcpSelection
    from omnigent.stores.agent_store import AgentStore
    from omnigent.stores.conversation_store import Conversation, ConversationStore

_logger = logging.getLogger(__name__)

# Providers the YAML `sandbox:` section accepts. Parsing accepts all
# known providers so a deployment can stage config ahead of support
# landing, but only PROVIDERS_WITH_MANAGED_LAUNCH can actually serve a
# managed session today. (Deployments that construct
# ManagedSandboxConfig directly are not constrained by either set —
# their launcher factory IS the support.)
SUPPORTED_SANDBOX_PROVIDERS: frozenset[str] = frozenset(
    {
        "lakebox",
        "databricks",
        "modal",
        "daytona",
        "blaxel",
        "boxlite",
        "cwsandbox",
        "islo",
        "e2b",
        "gensee",
        "openshell",
        "kubernetes",
        "microsandbox",
        "agent_sandbox",
        "lambda_microvm",
    }
)
PROVIDERS_WITH_MANAGED_LAUNCH: frozenset[str] = frozenset(
    {
        "databricks",
        "modal",
        "daytona",
        "blaxel",
        "boxlite",
        "cwsandbox",
        "islo",
        "e2b",
        "gensee",
        "openshell",
        "kubernetes",
        "microsandbox",
        "agent_sandbox",
        "lambda_microvm",
    }
)


# How long a managed launch waits for the sandboxed host to register
# before declaring failure. The image is pre-baked (no pip install at
# boot), so a healthy launch registers in seconds; the budget covers a
# cold registry pull of the image on first use.
def _managed_host_online_timeout_s() -> int:
    """Allow cold image pulls a bounded, deployment-wide startup budget."""
    name = "OMNIGENT_MANAGED_HOST_ONLINE_TIMEOUT_S"
    raw = os.environ.get(name, "120")
    try:
        seconds = int(raw)
    except ValueError as exc:
        raise ValueError(f"{name} must be an integer between 1 and 1800 seconds") from exc
    if not 1 <= seconds <= 1800:
        raise ValueError(f"{name} must be an integer between 1 and 1800 seconds")
    return seconds


MANAGED_HOST_ONLINE_TIMEOUT_S = _managed_host_online_timeout_s()
_MANAGED_RECOVERY_HEARTBEAT_S = 20
_ONLINE_POLL_INTERVAL_S = 1.0
_ONLINE_POLL_MAX_INTERVAL_S = 5.0

# Provider defaults; sandbox.token_ttl_s can override these windows.
# Authenticated hosts renew halfway through their TTL.
# Tokens expire after the last renewal; resume/relaunch rotates the token.

# Modal's 24h sandbox cap plus an hour of slack.
MODAL_MANAGED_TOKEN_TTL_S = 25 * 3600

# Keepalives push a Daytona sandbox's lifetime timer back indefinitely. Seven days
# bounds disconnected credentials while authenticated heartbeats keep active
# sandboxes usable.
DAYTONA_MANAGED_TOKEN_TTL_S = 7 * 24 * 3600

# The blaxel launch-token TTL is NOT a constant: Blaxel reaps a sandbox at its
# configured max age (sandbox.blaxel.ttl, 24h by default), so the TTL is derived
# from that age at parse time via blaxel.managed_token_ttl_s(). It always sits
# above the age, so a live sandbox can re-authenticate its tunnel across
# reconnects while a token leaked from a reaped sandbox cannot.

# Launch-token lifetime for the YAML boxlite path. Boxlite boxes have no
# platform lifetime cap and persist across restarts, so the bound is policy,
# not platform: 7 days mirrors Daytona — long enough for a live box to
# re-authenticate its tunnel across reconnects while still expiring tokens of
# boxes nobody removed. A relaunch mints a fresh token.
BOXLITE_MANAGED_TOKEN_TTL_S = 7 * 24 * 3600

# Microsandbox VMs have no lifetime cap and drain when idle.
# The seven-day policy keeps live VMs reconnecting while stale tokens expire.
# A relaunch mints a fresh token.
MICROSANDBOX_MANAGED_TOKEN_TTL_S = 7 * 24 * 3600

# Launch-token lifetime for the YAML databricks path (resumable sandboxes).
DATABRICKS_MANAGED_TOKEN_TTL_S = 7 * 24 * 3600

# Launch-token lifetime for the YAML islo path. Islo sandboxes are
# deleted by managed-session teardown; use the same 7-day policy bound
# as Daytona for long-lived hosts and stale-token cleanup.
ISLO_MANAGED_TOKEN_TTL_S = 7 * 24 * 3600

# Launch-token lifetime for the YAML openshell path. OpenShell sandboxes
# run until deleted (no platform lifetime cap), so the bound is policy,
# not platform: the same 7-day window as Daytona/Islo keeps a long-lived
# sandbox re-authenticating across tunnel reconnects while still expiring
# tokens of sandboxes nobody deleted. A relaunch mints a fresh token.
OPENSHELL_MANAGED_TOKEN_TTL_S = 7 * 24 * 3600

# Launch-token lifetime for the YAML kubernetes path. Runner Pods have no
# platform lifetime cap (they run until deleted by managed-session teardown),
# so the bound is policy, not platform: the same 7-day window as
# Daytona/Islo/OpenShell keeps a long-lived host re-authenticating across tunnel
# reconnects while still expiring tokens of Pods nobody deleted. A relaunch
# mints a fresh token (and the per-Pod token Secret is replaced).
KUBERNETES_MANAGED_TOKEN_TTL_S = 7 * 24 * 3600

# The cwsandbox launch-token TTL is NOT a constant: CW Sandbox's lifetime is
# operator-overridable (OMNIGENT_CWSANDBOX_MAX_LIFETIME_S), so the TTL is
# derived from the resolved lifetime at parse time via
# cwsandbox.managed_token_ttl_s() — always above the cap, so a live sandbox
# can re-authenticate its tunnel across reconnects while a leaked token can't.

# Where the in-sandbox host process logs — named in launch-failure
# errors so an operator knows where to look inside the sandbox.
_HOST_LOG_PATH = "/tmp/omnigent-host.log"

# Deadline for reading a sandbox's logs before teardown, so a hung exec channel
# cannot stall the delete or leave the sandbox running.
SANDBOX_LOG_CAPTURE_TIMEOUT_S = 15.0

# How long a message POST waits for an in-flight managed launch to
# settle before giving up (see ManagedLaunchTracker). Covers the full
# launch/wake pipeline ON TOP OF the host-registration wait
# (MANAGED_HOST_ONLINE_TIMEOUT_S): the provider's provision/resume call
# (StartSandbox has no fixed upper bound), the host-tunnel reconnect on
# this replica, and the runner spawn/connect. The 120s slack must cover
# all of those so a slow cold launch/wake doesn't time the parked message
# out before the background launch settles — otherwise the first
# post-dormancy turn is lost even though the wake later succeeds. The wait
# resolves as soon as the launch settles, so this bound only bites a
# genuinely slow launch.
MANAGED_LAUNCH_RENDEZVOUS_TIMEOUT_S = MANAGED_HOST_ONLINE_TIMEOUT_S + 120

# Server-internal sandbox lifecycle labels — currently the repository a relaunch
# re-clones. A client seed would forge that reconstruction, so session
# create/patch reject any client label here, closing future keys by default.
MANAGED_SANDBOX_LABEL_NAMESPACE = "omnigent.sandbox."

# Base key for the labels recording the repository-URL workspaces a managed
# session was created with (the raw ``<url>[#<branch>]`` request values).
# ``conversations.workspace`` is overwritten with the CLONED path at bind time,
# so these labels are what a sandbox RELAUNCH parses to re-clone the repos into
# the fresh generation's workspace. Stored ONE PER REPO under ``<base>.<index>``
# (``omnigent.sandbox.repo.0``, ``.1``, …): a single joined label would be
# silently truncated at the 256-char label-value cap, losing repos on relaunch.
# Per-session state: a fork never inherits them (the store drops the whole
# ``<base>.`` family, and the fork's own launch re-stamps whatever it resolves),
# while an in-place agent switch or a continuation in the same sandbox (claude-sdk
# ``/clear``) keeps them — the sandbox is unchanged.
MANAGED_REPO_LABEL_KEY = "omnigent.sandbox.repo"

# Server-owned routing id from a managed create's or fork's ``host_id``:
# available before the host binds, and never copied from a fork's source.
REQUESTED_HOST_ID_LABEL_KEY = "omnigent.sandbox.requested_host_id"

# A move onto a new sandbox holds the session's runner with an id of this shape
# until the sandbox binds. It keeps the token-bound prefix, so checks that
# require a runner's tunnel token stay strict, but no real token-bound id (hex
# after the prefix) can equal it, so every replica can tell a move is underway.
MOVE_CLAIM_RUNNER_ID_PREFIX = "runner_token_move_"
# Only the move releases its claim, so nothing else can take the session while
# it settles. A claim older than this was left by a server that stopped
# mid-move, and may be cleared: longer than any provider's provisioning plus
# the host-registration wait and the runner's start.
MOVE_CLAIM_LEASE_S = MANAGED_LAUNCH_RENDEZVOUS_TIMEOUT_S + 3600
# Hex digits of the claim's creation time (seconds), after the prefix.
_MOVE_CLAIM_TIME_DIGITS = 12


def new_move_claim() -> str:
    """Return a fresh runner id for a move to claim a session with."""
    created = f"{int(time.time()):0{_MOVE_CLAIM_TIME_DIGITS}x}"
    return MOVE_CLAIM_RUNNER_ID_PREFIX + created + secrets.token_hex(16)


def is_move_claim(runner_id: str | None) -> bool:
    """Whether *runner_id* is a move's claim rather than a real runner."""
    return runner_id is not None and runner_id.startswith(MOVE_CLAIM_RUNNER_ID_PREFIX)


def move_claim_is_live(runner_id: str | None) -> bool:
    """Whether *runner_id* is a move's claim still within its lease."""
    if not is_move_claim(runner_id):
        return False
    assert runner_id is not None
    start = len(MOVE_CLAIM_RUNNER_ID_PREFIX)
    try:
        created = int(runner_id[start : start + _MOVE_CLAIM_TIME_DIGITS], 16)
    except ValueError:
        return False
    return time.time() - created < MOVE_CLAIM_LEASE_S


def managed_host_name(host_id: str) -> str:
    """
    The host-picker name of the managed host *host_id*, e.g. ``"managed-a1b2c3d4"``.

    ``(owner, name)`` is unique in the hosts table, so the name embeds the id's
    leading hex; a create that chooses its id must avoid an owner's taken name.

    :param host_id: The managed host's id.
    :returns: Its display name.
    """
    return f"managed-{host_id[:8]}"


def host_slice_key_enabled(labels: Mapping[str, str], host_id: str) -> bool:
    """
    Whether a session's managed host routes by its own id.

    Only when the launch requested this host id: chosen by the create or fork, or
    minted by the server for a keyed request, so callers can route by it; otherwise
    the host stays on the caller's default replica.

    :param labels: The session's labels.
    :param host_id: The session's managed host.
    :returns: ``True`` when the create requested *host_id*.
    """
    return labels.get(REQUESTED_HOST_ID_LABEL_KEY) == host_id


def sandbox_route_host_id(
    labels: Mapping[str, str], host_id: str, host: Host | None, *, sharded: bool
) -> str | None:
    """
    The host id a scheduled run for a session on *host_id* is claimed under.

    On a host-sharded deployment, a managed sandbox that doesn't route by its own id
    connects to the workspace's default route, so its runs are claimed there: ``None``.
    Otherwise the host id.

    :param labels: The session's labels.
    :param host_id: The session's host.
    :param host: That host's row, or ``None`` when it is gone.
    :param sharded: Whether the deployment shards host traffic by host id.
    :returns: The route's host id, or ``None`` for the workspace's default route.
    """
    if (
        sharded
        and host is not None
        and host.sandbox_provider is not None
        and not host_slice_key_enabled(labels, host_id)
    ):
        return None
    return host_id


def _with_host_slice_key(
    host_config: dict[str, object] | None, enabled: bool, server_url: str
) -> dict[str, object] | None:
    """
    Apply the launch's ``host.slice_key_enabled`` decision to *host_config*.

    The setting rides ``host_config`` because every launcher already installs
    it before the host starts; a host env var would need each launcher's own
    plumbing. The env var ``OMNIGENT_HOST_SLICE_KEY_ENABLED`` still overrides it.
    *host_config* is returned as is when the host would already key as
    *enabled* says, whether by the deployment's explicit
    ``host.slice_key_enabled`` or, absent one, by its default for
    *server_url*; so when no override or deployment config is needed,
    ``host_config`` stays unset for legacy launchers. An explicit deployment
    value that contradicts the launch is overwritten: the launch decides the
    host's routing, since the caller already routes by its decision.

    :param host_config: The deployment's ``sandbox.host_config``, or ``None``.
    :param enabled: Whether the host keys its traffic by its own id.
    :param server_url: URL the host dials, which sets its default.
    :returns: *host_config*, or a copy with the setting in its ``host`` section.
    """
    from omnigent.util.server_url import is_workspace_hosted_url

    existing = host_config.get("host") if host_config else None
    configured = existing.get("slice_key_enabled") if isinstance(existing, dict) else None
    current = configured if isinstance(configured, bool) else is_workspace_hosted_url(server_url)
    if enabled == current:
        return host_config
    merged = dict(host_config or {})
    host = dict(existing) if isinstance(existing, dict) else {}
    host["slice_key_enabled"] = enabled
    merged["host"] = host
    return merged


#: The repository labels a bounded label read loads: the legacy key and the first 10
#: indexed ones, so session health checks at most a session's first 10 repositories.
MANAGED_REPO_LABEL_KEYS = (
    MANAGED_REPO_LABEL_KEY,
    *(f"{MANAGED_REPO_LABEL_KEY}.{index}" for index in range(10)),
)


def managed_repo_labels(workspaces: Sequence[str]) -> dict[str, str]:
    """
    Build the per-repo relaunch labels for a managed session's workspaces.

    One label per repo, ``<base>.<index>`` → the raw ``<url>[#<branch>]`` value,
    so each stays well under the 256-char label-value cap that would truncate a
    single joined label (and lose repos on relaunch/fork). These indexed labels
    are the source of truth :func:`read_managed_repo_workspaces` reads.

    Backwards-compat shim: also write the legacy bare ``<base>`` key (the
    space-joined value) so a server predating per-repo storage — e.g. after a
    rollback against a shared database — still relaunches the repos through its
    old bare-key read. It's written only when it fits the label-value cap (so a
    truncated value is never stored); a larger set has no bare key and an old
    server would relaunch it empty, but that is the rare many-repo case and only
    a rolled-back reader. The current server ignores the bare key whenever the
    indexed labels are present.

    :param workspaces: The raw repository workspace strings, in order.
    :returns: ``{f"{MANAGED_REPO_LABEL_KEY}.{i}": ws}`` for each, plus the bare
        ``MANAGED_REPO_LABEL_KEY`` when the joined value fits; ``{}`` when
        *workspaces* is empty.
    """
    labels = {f"{MANAGED_REPO_LABEL_KEY}.{i}": ws for i, ws in enumerate(workspaces)}
    if labels:
        joined = " ".join(workspaces)
        if len(joined) <= LABEL_VALUE_MAX_LEN:
            labels[MANAGED_REPO_LABEL_KEY] = joined
    return labels


def read_managed_repo_workspaces(labels: Mapping[str, str]) -> list[str]:
    """
    Recover the ordered repository workspaces from a session's labels.

    Inverse of :func:`managed_repo_labels`: collect every ``<base>.<index>``
    label and return the values ordered by their integer index. Falls back to
    the legacy single space-joined ``<base>`` label so sessions created before
    per-repo storage still relaunch/fork with their repositories.

    :param labels: The session's labels.
    :returns: The raw workspace strings in order; ``[]`` when none are recorded.
    """
    prefix = f"{MANAGED_REPO_LABEL_KEY}."
    indexed: list[tuple[int, str]] = []
    for key, value in labels.items():
        if key.startswith(prefix):
            suffix = key[len(prefix) :]
            if suffix.isdigit():
                indexed.append((int(suffix), value))
    if indexed:
        return [value for _, value in sorted(indexed)]
    # Legacy: a single space-joined label from before per-repo storage.
    legacy = labels.get(MANAGED_REPO_LABEL_KEY)
    return legacy.split() if legacy else []


def resolve_managed_agent_label(
    agent_store: AgentStore,
    agent_id: str | None,
    *,
    session_id: str,
) -> str | None:
    """
    Resolve the agent-classifier value for a managed runner Pod, gated to
    genuine built-ins.

    The runner Pod's ``omnigent.ai/agent`` label is what an admission policy
    selects on to inject a privileged credential (e.g. a scoped git token).
    That is only trustworthy for a genuine BUILT-IN (operator-seeded) agent:
    a user can create a *session-scoped* agent whose name matches a built-in's,
    so name alone is spoofable. The gate is ``session_id is None AND id ==
    builtin_agent_id(name)`` — the same identity built-in seeding uses. A
    session-scoped or user-uploaded agent (random id, and/or an owning
    conversation) fails it and its runner gets NO agent label.

    The label is an optimization, never a launch precondition: any failure to
    resolve (no agent, unknown id, not a built-in, or a store error) returns
    ``None`` so the caller omits the label rather than stamping something
    unmatchable or failing the create. The decision is logged either way (the
    "why did this runner get no credential" line).

    :param agent_store: Store to resolve the agent record from.
    :param agent_id: The session's bound agent id, or ``None``.
    :param session_id: Session id, for log correlation only.
    :returns: The built-in agent's registered name to stamp, or ``None`` to
        omit the classifier.
    """
    if agent_id is None:
        _logger.info("session %s: no agent label (session has no bound agent)", session_id)
        return None
    try:
        agent = agent_store.get(agent_id)
    except Exception:  # the label is an optimization, never a
        # create precondition. Any store failure degrades to an unlabeled runner
        # (the admission policy skips it) rather than 500-ing a create that has
        # already committed and announced the session.
        _logger.warning(
            "session %s: agent-label resolve failed for agent %s; omitting label",
            session_id,
            agent_id,
            exc_info=True,
        )
        return None
    if agent is None:
        _logger.warning(
            "session %s: agent id %s did not resolve to an agent; omitting label",
            session_id,
            agent_id,
        )
        return None
    if agent.session_id is not None or agent.id != builtin_agent_id(agent.name):
        _logger.info(
            "session %s: agent %r (%s) is not a genuine built-in; omitting agent label",
            session_id,
            agent.name,
            agent.id,
        )
        return None
    _logger.info(
        "session %s: classifying runner with built-in agent label %r",
        session_id,
        agent.name,
    )
    return agent.name


@dataclass
class ManagedLaunch:
    """
    One session's in-flight (or failed) managed-host launch.

    Created by :meth:`ManagedLaunchTracker.begin` when
    ``POST /v1/sessions`` schedules the background launch, and settled
    by the background task via :meth:`ManagedLaunchTracker.finish` /
    :meth:`ManagedLaunchTracker.fail`.

    :param settled: Set once the launch reaches a terminal state —
        either success (host bound, runner launched) or failure.
        Waiters (a message POST racing the provision) block on this.
    :param error: Failure detail once settled unsuccessfully, e.g.
        ``"managed sandbox launch failed: …"``. ``None`` while
        in flight and on success.
    :param bound: Set once the session row records its new host. From
        then on the host's replica can finish the launch and deliver
        saved inputs, so a scheduled fire can hand off at this point.
    :param host_online_failure_hint: Recovery guidance from the active provider,
        bound while its provisioned sandbox's host registers. Read off the event
        loop when a scheduled registration wait or a message rendezvous times out.
    """

    settled: asyncio.Event
    error: str | None = None
    bound: asyncio.Event = dataclass_field(default_factory=asyncio.Event)
    # Set when another host took the session before its sandbox was ready.
    superseded: bool = False
    # The sandbox host this launch bound the session to, once it has.
    host_id: str | None = None
    host_online_failure_hint: Callable[[], str | None] | None = None
    # The scheduled-task run that began this launch, if one did. The tracker keeps one
    # entry per session, so that run tells its own launch from a later one by this.
    scheduled_run_id: str | None = None
    # Keep the exact sandbox generation for handoff or rollback during shutdown.
    handoff_host: ManagedHostLaunch | None = None
    started_sandbox_id: str | None = None
    # A move owns startup under this claim even after it releases the runner slot.
    move_claim: str | None = None
    # A failed tracker wakes waiters before the launch task writes its outcome.
    settlement_pending: bool = False
    # Set when this wake, which no request started, left a running sandbox alone.
    left_running_host: bool = False

    def owns_startup_failure(self, conv: Conversation) -> bool:
        """Whether the local error still describes an unbound launch without a stored result."""
        from omnigent.stores.conversation_store import STARTUP_LABEL, STARTUP_SETTLED_BY_LABEL

        state = conv.labels.get(STARTUP_LABEL)
        return (
            conv.host_id is None
            and conv.runner_id in (None, self.move_claim)
            and conv.labels.get(STARTUP_SETTLED_BY_LABEL) == self.move_claim
            and (state is None or (state == "pending" and self.settlement_pending))
        )


@dataclass(eq=False)
class ManagedLaunchWatch:
    """
    One caller's view of a session's launches while it decides whether to begin one.

    Opened by :meth:`ManagedLaunchTracker.watch`. Compared by identity: two callers
    watching one session hold equal fields and are still separate watches.

    :param tracker: The tracker the watch was opened on.
    :param session_id: Session/conversation identifier.
    :param seen: The launch in flight when the watch opened, replaced by each
        launch begun since. ``None`` when there has been none.
    """

    tracker: ManagedLaunchTracker
    session_id: str
    seen: ManagedLaunch | None = None

    def joinable(self) -> ManagedLaunch | None:
        """
        Return the launch the caller should wait on instead of beginning one.

        :returns: The session's in-flight launch, or one that succeeded since the
            watch opened (the tracker no longer holds it). ``None`` when there is
            no such launch or the latest one failed; the caller begins a new one.
        """
        tracked = self.tracker.get(self.session_id)
        launch = tracked if tracked is not None else self.seen
        if launch is None or launch.error is not None:
            return None
        return launch


# An unattended caller (an automation run) does not wake a session's sandbox again
# for this long after its launches failed once, doubling per further failure up to
# the cap, so a sandbox whose host never comes back is not woken around the clock.
UNATTENDED_RELAUNCH_BACKOFF_BASE_S = 15 * 60
UNATTENDED_RELAUNCH_BACKOFF_CAP_S = 4 * 60 * 60


@dataclass(frozen=True)
class LaunchFailureStreak:
    """
    A session's managed launches that failed in a row, since the last success.

    :param failures: Consecutive failed launches, e.g. ``3``.
    :param error: The most recent failure's detail.
    :param retry_after: ``time.monotonic()`` deadline before which unattended
        callers do not start another launch.
    """

    failures: int
    error: str
    retry_after: float


# A session's failure streak, kept on the session so every replica, and this one after
# a restart, backs off from the same count. Server-owned, so clients can't reset it.
MANAGED_LAUNCH_FAILURES_LABEL_KEY = SERVER_OWNED_LABEL_PREFIX + "managed_launch_failures.v1"
_PERSISTED_STREAK_ERROR_MAX_LEN = 160
# A session has at most one save task at a time. Each pass makes this many conditional
# writes, with a short pause after each conflict; what doesn't land waits for the next outcome.
_PERSISTED_STREAK_WRITE_ATTEMPTS = 5
_PERSISTED_STREAK_RETRY_S = 0.05
# How long shutdown waits for pending saves.
_PERSISTED_STREAK_DRAIN_S = 5.0


class LaunchFailureStreakStore(Protocol):
    """The conversation store methods the tracker keeps failure streaks with."""

    def get_labels(self, conversation_id: str, keys: tuple[str, ...]) -> dict[str, str]: ...

    def replace_label_if(
        self,
        conversation_id: str,
        key: str,
        *,
        expected: str | None,
        value: str | None,
        require_conversation: bool = False,
    ) -> bool: ...


@dataclass(frozen=True)
class _PersistedStreak:
    """
    A session's saved launch state: failures since the latest success on any replica.

    :param failures: Failed launches since *reset_at*; ``0`` after a success.
    :param error: The latest failure's detail.
    :param recent: Epoch times of the latest failures, oldest first, at most
        :data:`_PERSISTED_STREAK_RECENT_FAILURES`.
    :param reset_at: Epoch time of the latest successful launch, ``0`` when unknown.
    """

    failures: int
    error: str
    recent: tuple[float, ...] = ()
    reset_at: float = 0.0

    @property
    def failed_at_epoch(self) -> float:
        return self.recent[-1] if self.recent else 0.0

    @property
    def retry_after_epoch(self) -> float:
        return self.failed_at_epoch + unattended_relaunch_backoff_s(self.failures)


@dataclass(frozen=True, eq=False)
class _LaunchSuccess:
    """A launch that succeeded in this process; compared by identity."""

    at_epoch: float


@dataclass(eq=False)
class _UnsavedLaunchOutcomes:
    """
    One session's launch outcomes here that its label doesn't hold yet.

    :param success: The latest success here, if it isn't saved yet.
    :param failures: Failures here since that success, or since the last save.
    :param failed_at: Epoch times of the latest of those failures, oldest first, at
        most :data:`_PERSISTED_STREAK_RECENT_FAILURES`.
    :param error: The latest of those failures' detail.
    :param version: Bumped on each change, so a save can tell it read stale state.
    :param forgotten: Set when the session is deleted: nothing more is saved for it.
    """

    success: _LaunchSuccess | None = None
    failures: int = 0
    failed_at: list[float] = dataclass_field(default_factory=list)
    error: str = ""
    version: int = 0
    forgotten: bool = False

    def add_success(self, success: _LaunchSuccess) -> None:
        self.success = success
        self.failures = 0
        self.failed_at = []
        self.error = ""
        self.version += 1

    def add_failure(self, at_epoch: float, error: str) -> None:
        self.failures += 1
        self.failed_at = [*self.failed_at, at_epoch][-_PERSISTED_STREAK_RECENT_FAILURES:]
        self.error = error
        self.version += 1


def _count_since(times: Sequence[float], total: int, kept: Sequence[float]) -> int:
    """
    Failures since a reset, of *total* whose latest *times* are known, *kept* of them after it.

    When every known time follows the reset, the older uncounted failures may too, and
    there are enough known times that the backoff is capped either way.
    """
    return total if len(kept) == len(times) else len(kept)


def _merge_launch_state(
    saved: _PersistedStreak | None,
    *,
    success_at: float | None,
    failures: int,
    failed_at: Sequence[float],
    error: str,
) -> _PersistedStreak:
    """
    Combine the saved state with a replica's unsaved success and failures.

    Only failures after the latest success count, wherever either ran.

    :param saved: The session's saved state, or ``None`` when it has none.
    :param success_at: Epoch time of this replica's unsaved success, if any.
    :param failures: This replica's unsaved failures, all after *success_at*.
    :param failed_at: Epoch times of the latest of them, oldest first.
    :param error: The latest of them's detail.
    :returns: The state to save.
    """
    saved_reset_at = saved.reset_at if saved is not None else 0.0
    reset_at = max(saved_reset_at, success_at or 0.0)
    count = 0
    recent: list[float] = []
    saved_error = ""
    if saved is not None and saved.failures > 0:
        # This replica's success is newer than a saved failure from the same instant.
        kept = [t for t in saved.recent if success_at is None or t > success_at]
        count = _count_since(saved.recent, saved.failures, kept)
        recent = kept
        saved_error = saved.error if kept else ""
    # This replica's own success dropped its earlier failures, so these all follow it.
    # Against a success saved elsewhere a tie counts as a failure: a coarse clock can
    # give a failure right after it the same time.
    newer = [t for t in failed_at if t >= saved_reset_at]
    count += _count_since(failed_at, failures, newer)
    if count == 0:
        return _PersistedStreak(failures=0, error="", reset_at=reset_at)
    latest_is_local = bool(newer) and (not recent or newer[-1] >= recent[-1])
    return _PersistedStreak(
        failures=count,
        error=error if latest_is_local else saved_error,
        recent=tuple(sorted(recent + newer)[-_PERSISTED_STREAK_RECENT_FAILURES:]),
        reset_at=reset_at,
    )


def _encode_persisted_streak(streak: _PersistedStreak) -> str:
    error = streak.error[:_PERSISTED_STREAK_ERROR_MAX_LEN]
    while True:
        # Full precision: the merge orders these against unrounded local times.
        data: dict[str, Any] = {"failures": streak.failures, "reset_at": streak.reset_at}
        if streak.failures:
            data["recent"] = list(streak.recent)
            data["error"] = error
        value = json.dumps(data, separators=(",", ":"))
        # Escaping can lengthen the error past what a label holds.
        if len(value) <= LABEL_VALUE_MAX_LEN or not error:
            return value
        error = error[: len(error) // 2]


def _decode_persisted_streak(raw: str | None) -> _PersistedStreak | None:
    if not raw:
        return None
    try:
        data = json.loads(raw)
        failures = int(data["failures"])
        reset_at = float(data.get("reset_at", 0.0))
        recent = tuple(sorted(float(t) for t in data.get("recent", ())))
        error = str(data.get("error", ""))
    except (ValueError, TypeError, KeyError, AttributeError):
        return None
    if failures < 0 or (failures > 0 and not recent):
        return None
    return _PersistedStreak(
        failures=failures,
        error=error,
        recent=recent[-_PERSISTED_STREAK_RECENT_FAILURES:],
        reset_at=reset_at,
    )


def unattended_relaunch_backoff_s(failures: int) -> float:
    """
    How long unattended callers wait after *failures* consecutive failed launches.

    :param failures: Consecutive failed launches, at least ``1``.
    :returns: The base delay doubled per failure after the first, capped,
        e.g. ``1800`` for ``2``.
    """
    exponent = min(max(failures, 1) - 1, 16)
    return float(
        min(UNATTENDED_RELAUNCH_BACKOFF_BASE_S * 2**exponent, UNATTENDED_RELAUNCH_BACKOFF_CAP_S)
    )


def _failures_until_backoff_cap() -> int:
    """The fewest consecutive failures whose backoff is capped, e.g. ``5``."""
    failures = 1
    while unattended_relaunch_backoff_s(failures) < UNATTENDED_RELAUNCH_BACKOFF_CAP_S:
        failures += 1
    return failures


# Failure times kept, so a success saved late drops the failures before it. With one per
# uncapped backoff step, a count that can't be trimmed exactly is past the cap anyway.
_PERSISTED_STREAK_RECENT_FAILURES = _failures_until_backoff_cap()


class ManagedLaunchTracker:
    """
    In-memory index of managed-host launches keyed by session id.

    ``POST /v1/sessions`` with ``host_type="managed"`` returns before
    the sandbox exists; this tracker is how the rest of the server
    observes that window. A message POST that arrives mid-provision
    waits on the session's :class:`ManagedLaunch` instead of failing
    with "no runner bound"; a launch failure is recorded here so the
    waiting POST (and any later one) reports the real reason.

    Successful launches are removed on settle — from then on the
    session looks like any host-bound session. Failed launches are
    retained (the session row never got a host, so the recorded error
    is the only trace of why) until the process restarts or a new
    launch for the same session begins. Consecutive failures are also
    counted per session until a launch succeeds, so unattended callers
    can back off (:meth:`unattended_backoff`). With a *streak_store* the
    count is also saved on the session, so another replica, or this one
    after a restart, continues it (:meth:`load_unattended_backoff`).
    """

    def __init__(
        self,
        *,
        clock: Callable[[], float] = time.monotonic,
        wall_clock: Callable[[], float] = time.time,
        streak_store: LaunchFailureStreakStore | None = None,
    ) -> None:
        """
        Initialize the empty session-id → launch index.

        :param clock: Monotonic clock for failure backoff deadlines; tests pass a fake.
        :param wall_clock: Epoch clock for saved deadlines, which other processes read.
        :param streak_store: Where failure streaks are saved; ``None`` keeps them in
            this process only.
        """
        self._by_session: dict[str, ManagedLaunch] = {}
        self._failure_streaks: dict[str, LaunchFailureStreak] = {}
        self._watches: dict[str, list[ManagedLaunchWatch]] = {}
        self._clock = clock
        self._wall_clock = wall_clock
        self._streak_store = streak_store
        # Per session, the launch outcomes here that its label doesn't hold yet.
        self._unsaved: dict[str, _UnsavedLaunchOutcomes] = {}
        # Per session, the one task saving its outcomes; later outcomes join its next pass.
        self._streak_saves: dict[str, asyncio.Task[None]] = {}
        # Sessions being deleted: their outcomes aren't saved.
        self._deleting: dict[str, int] = {}
        # Per session, its failures here counted with saving off since its last success;
        # turning saving on saves them first unless a later success was saved.
        self._failed_while_unsaved: dict[str, _UnsavedLaunchOutcomes] = {}

    def begin(self, session_id: str) -> None:
        """
        Register a new in-flight launch for *session_id*.

        Replaces any prior entry (e.g. a retained failure from an
        earlier attempt).

        :param session_id: Session/conversation identifier,
            e.g. ``"conv_abc123"``.
        """
        launch = ManagedLaunch(settled=asyncio.Event())
        self._by_session[session_id] = launch
        for watch in self._watches.get(session_id, ()):
            watch.seen = launch

    @contextmanager
    def watch(self, session_id: str) -> Iterator[ManagedLaunchWatch]:
        """
        Follow *session_id*'s launches while a caller decides whether to begin one.

        A successful launch is forgotten as it settles, so a caller that awaits
        between :meth:`get` and :meth:`begin` cannot tell "no launch" from "one ran
        and succeeded meanwhile" and would begin a second. Open the watch before
        the first await and ask it, not :meth:`get`, for the launch to join.

        :param session_id: Session/conversation identifier.
        :returns: A context manager yielding the caller's :class:`ManagedLaunchWatch`.
        """
        current = self._by_session.get(session_id)
        in_flight = current if current is not None and not current.settled.is_set() else None
        watch = ManagedLaunchWatch(tracker=self, session_id=session_id, seen=in_flight)
        watches = self._watches.setdefault(session_id, [])
        watches.append(watch)
        try:
            yield watch
        finally:
            watches.remove(watch)
            if not watches:
                self._watches.pop(session_id, None)

    def get(self, session_id: str) -> ManagedLaunch | None:
        """
        Look up the launch state for *session_id*.

        :param session_id: Session/conversation identifier.
        :returns: The launch entry, or ``None`` when no managed launch
            is in flight or recorded as failed for this session.
        """
        return self._by_session.get(session_id)

    def finish(self, session_id: str) -> None:
        """
        Settle *session_id*'s launch as successful and forget it.

        Waiters holding the entry observe ``settled`` with
        ``error is None``; later readers find no entry and take the
        normal host-bound paths.

        :param session_id: Session/conversation identifier.
        """
        streak = self._failure_streaks.pop(session_id, None)
        entry = self._by_session.pop(session_id, None)
        # A settle with nothing to reset, such as one after the session was forgotten,
        # saves nothing.
        if entry is not None or streak is not None or session_id in self._unsaved:
            self._record_outcome(session_id, error=None)
        if entry is not None:
            entry.settled.set()

    def forget(self, session_id: str) -> None:
        """
        Settle *session_id*'s launch and drop its failure streak without saving anything.

        For a deleted session: a waiter holding the entry observes ``settled``, and
        no save recreates the session's label.

        :param session_id: Session/conversation identifier.
        """
        self._forget_unsaved(session_id)
        self._failed_while_unsaved.pop(session_id, None)
        self._failure_streaks.pop(session_id, None)
        entry = self._by_session.pop(session_id, None)
        if entry is not None:
            entry.settled.set()

    @contextmanager
    def deleting(self, session_id: str) -> Iterator[None]:
        """
        Save nothing for *session_id* while its deletion runs.

        A save already writing can't outlive the session either: the store refuses
        its first write once the session is gone.

        :param session_id: Session/conversation identifier.
        """
        self._deleting[session_id] = self._deleting.get(session_id, 0) + 1
        self._forget_unsaved(session_id)
        try:
            yield
        finally:
            if self._deleting[session_id] == 1:
                del self._deleting[session_id]
            else:
                self._deleting[session_id] -= 1

    def fail(self, session_id: str, error: str) -> None:
        """
        Settle *session_id*'s launch as failed, retaining the reason.

        The first settle of an entry also extends the session's failure streak.

        :param session_id: Session/conversation identifier.
        :param error: Human-readable failure detail, e.g.
            ``"managed sandbox launch failed: spend limit reached"``.
        """
        entry = self._by_session.get(session_id)
        if entry is None:
            return
        if not entry.settled.is_set():
            previous = self._failure_streaks.get(session_id)
            failures = (previous.failures if previous is not None else 0) + 1
            self._failure_streaks[session_id] = LaunchFailureStreak(
                failures=failures,
                error=error,
                retry_after=self._clock() + unattended_relaunch_backoff_s(failures),
            )
            self._record_outcome(session_id, error=error)
        entry.error = error
        entry.settled.set()

    def unattended_backoff(self, session_id: str) -> tuple[LaunchFailureStreak, float] | None:
        """
        The failure streak an unattended caller must wait out before relaunching.

        :param session_id: Session/conversation identifier.
        :returns: ``(streak, seconds_left)`` while the streak's backoff runs, or
            ``None`` when the session has no recent failures to wait out.
        """
        streak = self._failure_streaks.get(session_id)
        if streak is None:
            return None
        seconds_left = streak.retry_after - self._clock()
        if seconds_left <= 0:
            return None
        return streak, seconds_left

    async def load_unattended_backoff(
        self, session_id: str, *, host_seen_at: float | None = None
    ) -> tuple[LaunchFailureStreak, float] | None:
        """
        :meth:`unattended_backoff`, after taking up the state saved on the session.

        The saved state counts launches that failed on any replica, or here
        before a restart, since the latest success; when every local change is
        saved it replaces this process's count. With
        ``shared_launch_failure_streaks`` off this reads nothing.

        :param session_id: Session/conversation identifier.
        :param host_seen_at: Epoch time the session's host was last seen online, when
            it reads live: a saved failure before then was followed by a launch that
            succeeded, possibly on a replica whose save hasn't landed yet.
        :returns: As :meth:`unattended_backoff`.
        """
        # While this process's own save is pending, its count is the newer one.
        store = self._enabled_streak_store()
        if store is not None and session_id not in self._streak_saves:
            local = self._failure_streaks.get(session_id)
            outcomes = self._unsaved.get(session_id)
            version = outcomes.version if outcomes is not None else 0
            try:
                labels = await to_thread_joined(
                    store.get_labels, session_id, (MANAGED_LAUNCH_FAILURES_LABEL_KEY,)
                )
            except Exception:
                _logger.warning(
                    "Could not read the saved launch failures of session %s",
                    session_id,
                    exc_info=True,
                )
            else:
                unchanged = (
                    self._failure_streaks.get(session_id) is local
                    and self._unsaved.get(session_id) is outcomes
                    and (outcomes is None or outcomes.version == version)
                )
                if unchanged:
                    success = outcomes.success if outcomes is not None else None
                    saved = _merge_launch_state(
                        _decode_persisted_streak(labels.get(MANAGED_LAUNCH_FAILURES_LABEL_KEY)),
                        success_at=success.at_epoch if success is not None else None,
                        failures=0,
                        failed_at=(),
                        error="",
                    )
                    if host_seen_at is not None and saved.failed_at_epoch < host_seen_at:
                        saved = replace(saved, failures=0)
                    keep_local = outcomes is not None and outcomes.failures > 0
                    failed_while_unsaved = self._failed_while_unsaved.get(session_id)
                    if failed_while_unsaved is not None:
                        last_failed_at = failed_while_unsaved.failed_at[-1]
                        if last_failed_at > max(saved.reset_at, host_seen_at or 0.0):
                            keep_local = True
                        else:
                            del self._failed_while_unsaved[session_id]
                    self._adopt_saved_streak(session_id, saved, keep_local=keep_local)
        return self.unattended_backoff(session_id)

    def _adopt_saved_streak(
        self, session_id: str, saved: _PersistedStreak, *, keep_local: bool
    ) -> None:
        local = self._failure_streaks.get(session_id)
        if saved.failures == 0:
            # Nothing failed since the latest success, wherever it ran.
            if not keep_local:
                self._failure_streaks.pop(session_id, None)
            return
        retry_after = self._clock() + (saved.retry_after_epoch - self._wall_clock())
        if (
            keep_local
            and local is not None
            and (local.failures, local.retry_after) >= (saved.failures, retry_after)
        ):
            return
        self._failure_streaks[session_id] = LaunchFailureStreak(
            failures=saved.failures, error=saved.error, retry_after=retry_after
        )

    async def drain_streak_saves(self, timeout_s: float = _PERSISTED_STREAK_DRAIN_S) -> None:
        """
        Wait, up to *timeout_s*, for pending saves so a shutdown doesn't drop them.

        :param timeout_s: Longest wait in seconds, e.g. ``5.0``.
        """
        pending = list(self._streak_saves.values())
        if not pending:
            return
        _, still_pending = await asyncio.wait(pending, timeout=timeout_s)
        if still_pending:
            _logger.warning(
                "Shutting down with %d launch failure save(s) still pending", len(still_pending)
            )

    def _enabled_streak_store(self) -> LaunchFailureStreakStore | None:
        """The store to save streaks in, or ``None`` when there's none or the flag is off."""
        if self._streak_store is None or not shared_launch_failure_streaks_enabled():
            return None
        return self._streak_store

    def _forget_unsaved(self, session_id: str) -> None:
        outcomes = self._unsaved.pop(session_id, None)
        if outcomes is not None:
            outcomes.forgotten = True

    def _record_outcome(self, session_id: str, *, error: str | None) -> None:
        """Note a launch outcome to save; ``error`` is ``None`` for a success."""
        if session_id in self._deleting:
            return
        if error is None:
            self._failed_while_unsaved.pop(session_id, None)
        if self._enabled_streak_store() is None:
            # Off: count in memory only, and leave nothing for a running save to write.
            self._forget_unsaved(session_id)
            if error is not None:
                off = self._failed_while_unsaved.setdefault(session_id, _UnsavedLaunchOutcomes())
                off.add_failure(self._wall_clock(), error)
            return
        outcomes = self._unsaved.get(session_id)
        if outcomes is None:
            # The first save since saving came on also carries the failures counted while
            # it was off; a success saved after them still drops them in the merge.
            outcomes = self._failed_while_unsaved.pop(session_id, None)
            if outcomes is None:
                outcomes = _UnsavedLaunchOutcomes()
            self._unsaved[session_id] = outcomes
        if error is None:
            outcomes.add_success(_LaunchSuccess(at_epoch=self._wall_clock()))
        else:
            outcomes.add_failure(self._wall_clock(), error)
        if session_id in self._streak_saves:
            # The running save takes this outcome up on its next pass.
            return
        try:
            loop = asyncio.get_running_loop()
        except RuntimeError:
            return
        self._streak_saves[session_id] = loop.create_task(
            self._save_streak(session_id), name=f"managed-launch-streak-save:{session_id}"
        )

    async def _save_streak(self, session_id: str) -> None:
        try:
            while (outcomes := self._unsaved.get(session_id)) is not None:
                if not await self._write_streak(session_id, outcomes):
                    break
        except Exception:
            _logger.warning(
                "Could not save the launch failures of session %s", session_id, exc_info=True
            )
        finally:
            # In the same step as the last check above, so no outcome is left without a save.
            if self._streak_saves.get(session_id) is asyncio.current_task():
                del self._streak_saves[session_id]

    async def _write_streak(self, session_id: str, outcomes: _UnsavedLaunchOutcomes) -> bool:
        """
        Save *outcomes* with one conditional write, retrying conflicts.

        :returns: Whether to go on to the session's next unsaved outcomes.
        """
        key = MANAGED_LAUNCH_FAILURES_LABEL_KEY
        refused_insert = False
        for attempt in range(_PERSISTED_STREAK_WRITE_ATTEMPTS):
            if attempt:
                # Another replica saved meanwhile; merge with what it wrote.
                await asyncio.sleep(_PERSISTED_STREAK_RETRY_S * attempt)
            if outcomes.forgotten:
                return True
            store = self._enabled_streak_store()
            if store is None:
                self._forget_unsaved(session_id)
                return False
            version = outcomes.version
            success = outcomes.success
            failures = outcomes.failures
            # Joined, so a cancelled save never leaves a write landing behind the next one.
            labels = await to_thread_joined(store.get_labels, session_id, (key,))
            if outcomes.forgotten:
                return True
            raw = labels.get(key)
            if refused_insert and raw is None:
                # Only a missing session refuses an insert without leaving a label.
                self._forget_unsaved(session_id)
                return True
            if outcomes.version != version:
                continue
            merged = _merge_launch_state(
                _decode_persisted_streak(raw),
                success_at=success.at_epoch if success is not None else None,
                failures=failures,
                failed_at=outcomes.failed_at,
                error=outcomes.error,
            )
            value = _encode_persisted_streak(merged)
            if value != raw:
                if self._enabled_streak_store() is None:
                    self._forget_unsaved(session_id)
                    return False
                write = partial(
                    store.replace_label_if,
                    session_id,
                    key,
                    expected=raw,
                    value=value,
                    require_conversation=True,
                )
                if not await to_thread_joined(write):
                    refused_insert = raw is None
                    continue
                if outcomes.forgotten:
                    return True
            self._settle_saved(session_id, outcomes, merged, success=success, failures=failures)
            return True
        _logger.warning(
            "Could not save the launch failures of session %s: the saved value kept "
            "changing; the session's next outcome saves them",
            session_id,
        )
        return False

    def _settle_saved(
        self,
        session_id: str,
        outcomes: _UnsavedLaunchOutcomes,
        merged: _PersistedStreak,
        *,
        success: _LaunchSuccess | None,
        failures: int,
    ) -> None:
        """Mark *success* and the first *failures* of *outcomes* as saved as *merged*."""
        if self._unsaved.get(session_id) is not outcomes or outcomes.success is not success:
            # A later success here supersedes the write; the next pass saves it.
            return
        outcomes.success = None
        outcomes.failures -= failures
        if outcomes.failures > 0:
            outcomes.failed_at = outcomes.failed_at[-outcomes.failures :]
            outcomes.version += 1
            return
        del self._unsaved[session_id]
        self._adopt_saved_streak(session_id, merged, keep_local=False)


@dataclass
class ManagedSandboxConfig:
    """
    Everything the managed-host flow needs from a deployment.

    Built by :func:`parse_sandbox_config` from the server YAML, or
    constructed directly by embedding deployments to inject a custom
    launcher (see the module docstring).

    :param server_url: Public URL of THIS server that the sandboxed
        host dials back to, e.g. ``"https://omnigent.example.com"``
        (no trailing slash). Explicit — the server cannot reliably
        infer its own public URL behind proxies.
    :param launcher_factory: Zero-argument factory producing the
        :class:`~omnigent.onboarding.sandboxes.base.SandboxLauncher`
        each launch uses, e.g.
        ``lambda: ModalSandboxLauncher(image=…)``. Called per launch
        (launchers may cache provider handles internally). May raise
        ``HTTPException`` to report an unusable backend — the YAML
        path uses this for providers without managed support.
    :param token_ttl_s: Launch-token validity window in seconds, e.g.
        ``90000`` (25h) for Modal. Authenticated hosts renew halfway through
        this window, allowing long-lived sandboxes to reconnect after an
        outage. Tokens expire after the last renewal plus this window.
    :param managed_launch_supported: Whether ``launcher_factory`` can
        actually serve a managed launch. The YAML path sets this from
        :data:`PROVIDERS_WITH_MANAGED_LAUNCH` — staged providers
        (``lakebox``) parse but get ``False``, since their factory
        rejects at launch. Defaults to ``True`` for
        directly-constructed configs (an embedding deployment's
        custom factory IS the support). Drives the unauthenticated
        ``managed_sandboxes_enabled`` capability flag on
        ``GET /v1/info``, which gates the web UI's sandbox option.
    :param provider: Short provider name surfaced to the web UI so the
        new-session sandbox option can be labeled per provider (e.g.
        ``"modal"`` → "Modal Sandbox", ``"lakebox"`` → "Databricks
        Sandbox"). The YAML path sets it from the parsed
        ``sandbox.provider``. ``None`` for directly-constructed
        embedding configs that don't name a provider — the UI then
        falls back to the generic "New Sandbox" label. Exposed (when
        managed launch is supported) on the unauthenticated
        ``GET /v1/info`` as ``sandbox_provider``.
    :param host_config: Verbatim in-sandbox ``~/.omnigent/config.yaml``
        content (e.g. a ``providers:`` block routing a harness through
        a self-hosted gateway) installed into the sandbox's config before
        ``omnigent host`` starts, or ``None``. Server-managed: previously
        injected entries are replaced or removed on each launch/resume so
        the sandbox always reflects the current block. Provider-agnostic:
        forwarded to every launcher's ``start_host`` — see
        :func:`omnigent.onboarding.sandboxes.base.render_host_config_write_command`.
        Non-secret by design: credentials stay behind
        ``api_key_ref: env:VAR`` indirection, resolved inside the
        sandbox against its own environment. Saved session inference settings
        replace the current template's providers and bindings on restore.
    :param model_discovery: Server-only catalog endpoints and credential references,
        keyed by inference provider name. Never installed in the sandbox.
    :param git_clone: Admin clone policy for fresh or missing repo checkouts.
        Existing retained checkouts are not reconfigured.
    :param default_model_options: Optional, request-scoped provider catalog used
        when no host catalog is available for the selected harness and user.
        Supplies choices without selecting a default or provisioning a host.
        Raise :class:`NoReachableModels` when no model can serve the harness;
        the picker then blocks launch instead of offering Default.
    :param manages_profiles: Static opt-in copied from plugin metadata. Embedding
        deployments set it explicitly for launchers that require profile selection.
    :param default_profile_id: Profile a new managed session takes when its caller
        names none, from ``sandbox.default_profile_id``. Authorized and saved like an
        explicit selection. ``None`` keeps a selection mandatory.
    :param stop_on_archive: Stop an archived session's sandbox, keeping it
        resumable, when no other session uses its host. The
        provider's launcher makes the final call through
        :meth:`~omnigent.onboarding.sandboxes.base.SandboxLifecycle.stop_when_archived`
        (see :func:`stop_archived_session_sandbox`).
    :param mcp_selection: How sessions the server creates in this provider's
        sandboxes record their owner's MCP services, for a provider that
        configures MCP servers inside the sandbox rather than through the
        server's registry. ``None`` uses the registry, as on a connected host.
        See :mod:`omnigent.server.session_mcp_selection`.
    """

    server_url: str
    launcher_factory: Callable[[], SandboxHostLauncher]
    token_ttl_s: int
    managed_launch_supported: bool = True
    provider: str | None = None
    host_config: dict[str, object] | None = None
    model_discovery: dict[str, object] = dataclass_field(default_factory=dict)
    git_clone: GitCloneOptions = dataclass_field(default_factory=GitCloneOptions)
    default_model_options: Callable[[str, str | None], Awaitable[list[dict[str, Any]]]] | None = (
        None
    )
    # Request-scoped reference; teardown must not depend on launch authorization.
    profile_selection: dict[str, Any] | None = None
    # Internal continuation permission, scoped to one already-admitted legacy host.
    unprofiled_host_id: str | None = None
    manages_profiles: bool = False
    default_profile_id: str | None = None
    stop_on_archive: bool = False
    mcp_selection: SessionMcpSelection | None = None


class NoReachableModels(Exception):
    """Raised by ``default_model_options`` when no model can serve the harness.

    Use it only when the provider is certain, e.g. its catalog answered and
    nothing it serves speaks the harness's API. Returning ``[]`` stays advisory.

    :param message: User-facing reason shown verbatim, e.g.
        ``"No models are available for Codex."``. Never include upstream URLs,
        identifiers or credential details.
    """


@dataclass(frozen=True)
class ManagedSandboxReaperConfig:
    """Deployment-wide managed sandbox reaper settings.

    :param enabled: Whether the server lifespan starts the reaper loop.
        Disabled by default because terminating user compute is destructive.
    :param terminate_after_offline_days: Minimum number of days since the
        managed host's last heartbeat/disconnect before its current sandbox
        generation may be terminated.
    :param sweep_interval_s: Average seconds between one server process's
        complete deployment-wide sweeps. The first sweep runs at a random point
        within the first interval and later intervals vary by up to 10%, so
        replicas that start together do not sweep together.
    """

    enabled: bool = False
    terminate_after_offline_days: int = 30
    sweep_interval_s: int = 24 * 60 * 60


_SHUTDOWN_DRAIN_ERROR = (
    "server config 'sandbox.shutdown_drain_s' must be a non-negative number of seconds"
)


@dataclass
class ManagedSandboxDeployment:
    """
    The set of sandbox providers a server offers, as a single unit.

    Wraps one :class:`ManagedSandboxConfig` per provider. A
    single-provider deployment holds exactly one; a ``sandbox.providers``
    list holds several. Callers thread this — not a bare
    :class:`ManagedSandboxConfig` — through the managed-host lifecycle
    and resolve the per-provider config through :meth:`for_provider` /
    :meth:`recorded`, so they never branch on which config shape the
    deployment was built from.

    Built by :func:`parse_sandbox_config` from the server YAML, or by
    :meth:`single` around a directly-constructed embedding config.

    :param configs: One single-provider config per offered provider, in
        configured order. Never empty. The first is the deployment
        default a request that names no provider gets.
    :param reaper: One deployment-wide reaper policy shared by every
        configured provider.
    :param owner_credentials: Per-user credential resolvers keyed by
        connection provider name, e.g. ``{"databricks": resolve}`` where
        ``resolve(user_id)`` returns that user's current connected credential
        payload (``{"token": ..., "workspace_host": ...}``) or ``None``. Filled
        in by ``create_app`` from the configured connection providers; a
        launcher whose :attr:`~omnigent.onboarding.sandboxes.base.
        SandboxHostLauncher.owner_credential_provider` names one of them is
        bound to the host owner's resolver (:func:`build_owner_launcher`).
        Resolvers block and are only called from worker threads.
    :param factory_allowed_providers: Ordered provider allowlist for Factory projects.
        ``None`` preserves deployment defaults without checking the project.
    :param factory_project_enabled: Project Factory check attached by ``create_app``.
    :param shutdown_drain_s: Seconds a shutting-down server waits for
        in-flight launches to bind their session to a host before
        cancelling them. A launch can only bind through another replica
        (this one has stopped accepting connections), so ``0`` (no wait)
        suits a single replica. A multi-replica deployment sizes it, plus
        uvicorn's graceful shutdown, inside its termination grace period.
    """

    configs: tuple[ManagedSandboxConfig, ...]
    reaper: ManagedSandboxReaperConfig = dataclass_field(
        default_factory=ManagedSandboxReaperConfig
    )
    owner_credentials: Mapping[str, Callable[[str], Mapping[str, object] | None]] = (
        dataclass_field(default_factory=dict)
    )
    shutdown_drain_s: float = 0.0
    factory_allowed_providers: tuple[str, ...] | None = None
    factory_project_enabled: Callable[[str | None], bool] | None = None

    def factory_provider(
        self,
        provider: str | None,
        owner: str,
        project_id: str | None,
        *,
        factory_active: bool | None = None,
        multi_repo: bool = False,
        catalog: Any = None,
        profile_id: str | None = None,
        profile_revision: str | None = None,
        moving: bool = False,
    ) -> tuple[str | None, dict[str, Any] | None]:
        """Select an allowed Factory provider while preserving explicit and recorded choices."""
        allowed = self.factory_allowed_providers
        if allowed is None:
            return provider, None
        if factory_active is None:
            factory_active = (
                self.factory_project_enabled is not None
                and self.factory_project_enabled(project_id)
            )
        if not factory_active:
            return provider, None
        if provider is not None:
            if provider in allowed:
                return provider, None
            raise HTTPException(
                status_code=400,
                detail=(
                    f"Sandbox provider '{provider}' isn't allowed for Factory projects "
                    "in this deployment"
                ),
            )
        move_refused = False
        last_refusal: HTTPException | OmnigentError | None = None
        for candidate in allowed:
            entry = self.for_provider(candidate)
            if entry is None or not entry.managed_launch_supported:
                continue
            last_refusal = None
            try:
                launcher = build_owner_launcher(entry, self, owner)
            except SandboxRegistryError:
                continue
            except (HTTPException, OmnigentError) as exc:
                last_refusal = exc
                continue
            if moving and entry.manages_profiles:
                move_refused = True
                continue
            try:
                if multi_repo and not launcher.capabilities.multi_repo:
                    continue
                snapshot = None
                if profile_id is not None:
                    if catalog is None:
                        continue
                    snapshot = catalog.resolve(
                        profile_id, profile_revision, candidate, user_id=owner
                    )
                elif entry.manages_profiles:
                    if catalog is None:
                        continue
                    snapshot = catalog.default_selection(candidate, user_id=owner)
                    if snapshot is None:
                        catalog.require_selection(candidate, user_id=owner)
            except (HTTPException, OmnigentError) as exc:
                last_refusal = exc
                continue
            return candidate, snapshot
        if last_refusal is not None:
            raise last_refusal
        if move_refused:
            raise OmnigentError(
                "This sandbox provider uses sandbox profiles, so a session can't be "
                "moved onto it. Fork the session onto it instead.",
                code=ErrorCode.INVALID_INPUT,
            )
        raise HTTPException(
            status_code=400,
            detail="No sandbox provider allowed for Factory projects could start for this owner",
        )

    def __post_init__(self) -> None:
        # Enforce the "never empty" invariant the accessors rely on
        # (:attr:`default` indexes ``configs[0]``): the parser already
        # rejects an empty ``providers`` list, so a breach means a
        # direct constructor passed ``configs=()``.
        if not self.configs:
            raise ValueError("ManagedSandboxDeployment requires at least one provider config")
        # Embedders construct this directly, bypassing the YAML parser.
        if not math.isfinite(self.shutdown_drain_s) or self.shutdown_drain_s < 0:
            raise ValueError(_SHUTDOWN_DRAIN_ERROR)

    @classmethod
    def single(
        cls,
        config: ManagedSandboxConfig,
        *,
        reaper: ManagedSandboxReaperConfig | None = None,
        shutdown_drain_s: float = 0.0,
    ) -> ManagedSandboxDeployment:
        """
        Wrap one provider config as a one-provider deployment.

        The path an embedding deployment's directly-constructed config
        takes: ``create_app`` wraps it so the rest of the flow sees a
        deployment uniformly.

        :param config: The single provider's config.
        :param reaper: Optional deployment-wide reaper policy.
        :param shutdown_drain_s: See :attr:`shutdown_drain_s`.
        :returns: A deployment offering exactly *config*.
        """
        return cls(
            configs=(config,),
            reaper=reaper or ManagedSandboxReaperConfig(),
            shutdown_drain_s=shutdown_drain_s,
        )

    @property
    def default(self) -> ManagedSandboxConfig:
        """
        The provider a request that names none launches on.

        Prefers the first launch-capable provider, so the default
        launcher and the :attr:`managed_launch_supported` flag agree
        even when a staged provider (e.g. ``lakebox``) is listed first.
        Falls back to the first entry when none supports launch, so a
        deployment of only staged providers still resolves.

        :returns: The default single-provider config.
        """
        for config in self.configs:
            if config.managed_launch_supported:
                return config
        return self.configs[0]

    @property
    def managed_launch_supported(self) -> bool:
        """Whether ANY offered provider can serve a managed launch."""
        return any(config.managed_launch_supported for config in self.configs)

    def offered(self) -> tuple[ManagedSandboxConfig, ...]:
        """Every provider config this deployment offers, in configured order."""
        return self.configs

    def for_provider(self, provider: str | None) -> ManagedSandboxConfig | None:
        """
        Resolve the config backing one provider name.

        :param provider: Provider short name, e.g. ``"modal"``. ``None``
            selects the deployment :attr:`default`, which is what a
            request that names no provider gets.
        :returns: The matching single-provider config, or ``None`` when
            this deployment does not offer *provider*.
        """
        if provider is None:
            return self.default
        for config in self.configs:
            if config.provider == provider:
                return config
        return None

    def recorded(self, provider: str | None) -> ManagedSandboxConfig:
        """
        Resolve the config to act on a host launched with *provider*.

        Never fails, unlike :meth:`for_provider`: falls back to the
        :attr:`default` when the recorded provider is no longer offered,
        so the caller (which compares the built launcher's provider
        against the host row) still gets a config to try.

        :param provider: Provider recorded on the host row, or ``None``.
        :returns: The config whose launcher should act on that host.
        """
        return self.for_provider(provider) or self.default

    def launchable_providers(self) -> tuple[str, ...]:
        """
        Names of every offered provider that can actually serve a launch.

        Excludes staged providers (parse-but-reject, e.g. ``lakebox``) and
        configs naming no provider, so this is exactly what a client may
        choose from.

        :returns: Provider short names, in configured order.
        """
        return tuple(
            config.provider
            for config in self.configs
            if config.managed_launch_supported and config.provider is not None
        )

    def provider_ui_capabilities(self) -> dict[str, dict[str, bool]]:
        """
        UI-relevant capability flags per launchable provider, for ``/v1/info``.

        Only the flags the web branches on are exposed (not the full internal
        :class:`SandboxCapabilities`), so the wire contract stays small — add an
        inner key here to surface another flag. Instantiates each launchable
        provider's launcher to read its declared capabilities.

        ponytail: builds launchers on each call; memoize on the deployment only
        if /v1/info shows up hot (provider count is tiny, __init__ does no I/O).

        :returns: Capability flags for each launchable provider, in configured order.
        """
        caps: dict[str, dict[str, bool]] = {}
        for config in self.configs:
            if config.managed_launch_supported and config.provider is not None:
                launcher = config.launcher_factory()
                caps[config.provider] = {
                    "multi_repo": launcher.capabilities.multi_repo,
                    # A provider that manages sandbox profiles binds one at session
                    # create, so the move route refuses it as a destination.
                    "accepts_session_move": not config.manages_profiles,
                }
                from omnigent.inference_config import parse_inference_config
                from omnigent.server.inference_catalog import ambient_gateway_providers

                try:
                    bound = bool(parse_inference_config(config.host_config or {}))
                except ValueError:
                    # Startup rejects malformed YAML; a programmatic target advertises no catalog.
                    bound = False
                if bound:
                    caps[config.provider]["inference_models"] = True
                elif config.default_model_options is not None or ambient_gateway_providers(
                    config.host_config, config.model_discovery
                ):
                    caps[config.provider]["default_models"] = True
        return caps

    def provider_automation_notices(self) -> dict[str, str]:
        """
        Each launchable provider's ``automation_notice``, for ``/v1/info``.

        Kept apart from :meth:`provider_ui_capabilities`, whose values are flags.

        :returns: Notice text keyed by provider name; a provider without one is absent.
        """
        notices: dict[str, str] = {}
        for config in self.configs:
            if config.managed_launch_supported and config.provider is not None:
                notice = config.launcher_factory().automation_notice
                if notice:
                    notices[config.provider] = notice
        return notices


@dataclass
class ManagedHostLaunch:
    """
    Result of a successful managed host launch.

    :param host_id: The registered host's identifier, e.g.
        ``"host_a1b2c3d4..."`` — feed this to the same launch-runner
        path an external ``host_id`` takes.
    :param workspace: Absolute workspace path created inside the
        sandbox, e.g. ``"/root/workspace"`` — or the cloned repository
        directory (e.g. ``"/root/workspace/myrepo"``) when the session
        requested a repository-URL workspace.
    """

    host_id: str
    workspace: str
    sandbox_id: str | None = None
    sandbox_provider: str | None = None


# A full 40-hex object id — rejected as a clone fragment: cloning a
# commit lands the agent on a detached HEAD it cannot push from.
_COMMIT_SHA_RE = re.compile(r"^[0-9a-f]{40}$")

# Directory names a repo URL may resolve to. Conservative on purpose:
# the name is interpolated into an in-sandbox shell path.
_REPO_NAME_RE = re.compile(r"^[A-Za-z0-9._-]+$")

# Characters git forbids in ref names (plus ``#``, which can never
# reach the fragment since the workspace splits on its FIRST ``#`` —
# a second ``#`` means the branch itself contains one, which the
# fragment form does not support).
_BRANCH_FORBIDDEN_CHARS = set(" \t~^:?*[\\#")


def is_repo_workspace(workspace: str) -> bool:
    """
    Return whether *workspace* is a repository-URL workspace.

    Used by the create-session schema to tell the managed form (a git
    URL) apart from the external form (an absolute host path) without
    fully parsing it.

    :param workspace: The raw request workspace, e.g.
        ``"https://github.com/org/repo"`` or ``"/Users/me/repo"``.
    :returns: ``True`` for the ``https://`` / ``git@`` URL forms.
    """
    return workspace.startswith(("https://", "git@"))


def _validate_clone_branch(fragment: str) -> str:
    """
    Validate a ``#<branch>`` fragment as a clonable branch name.

    :param fragment: The fragment text after the first ``#``, e.g.
        ``"release-1.2"``.
    :returns: The validated branch name, unchanged.
    :raises ValueError: When the fragment is empty, is a commit SHA
        (detached HEAD — pin commits via git worktree options
        instead), or violates git ref-name rules.
    """
    if not fragment:
        raise ValueError("the '#' fragment must name a branch, e.g. '#main'")
    if _COMMIT_SHA_RE.fullmatch(fragment):
        raise ValueError(
            "the '#' fragment must be a branch, not a commit SHA — a commit "
            "checkout would leave the agent on a detached HEAD it cannot push"
        )
    if (
        any(c in _BRANCH_FORBIDDEN_CHARS or ord(c) < 0x20 for c in fragment)
        or fragment.startswith(("-", "/"))
        or fragment.endswith(("/", "."))
        or ".." in fragment
        or "@{" in fragment
    ):
        raise ValueError(f"'{fragment}' is not a valid git branch name")
    return fragment


def _derive_repo_name(url: str) -> str:
    """
    Derive the clone directory name from a repository URL.

    :param url: The fragment-stripped clone URL, e.g.
        ``"https://github.com/org/repo.git"``.
    :returns: The last path segment with ``.git`` stripped, e.g.
        ``"repo"``.
    :raises ValueError: When no usable name can be derived (empty
        path, or a name that is not filesystem-safe).
    """
    last = url.rstrip("/").split("/")[-1]
    # scp-style URLs with a single-segment path ("git@host:repo.git")
    # have no "/" after the colon — take what follows it.
    if ":" in last:
        last = last.rsplit(":", 1)[-1]
    name = last[: -len(".git")] if last.endswith(".git") else last
    if not name or name in (".", "..") or not _REPO_NAME_RE.fullmatch(name):
        raise ValueError(
            f"could not derive a repository directory name from '{url}' — "
            "the URL must end in the repository name, e.g. "
            "'https://github.com/org/repo'"
        )
    return name


def parse_repo_workspace(workspace: str) -> RepoWorkspace:
    """
    Parse and validate a managed session's repository-URL workspace.

    Grammar (Docker build-context style)::

        <repo>[#<branch>]
        <repo> := https://<host>/<path>  |  git@<host>:<path>

    The fragment splits on the FIRST ``#``; branches containing ``#``
    are not supported in this form. Fails loud on anything malformed
    so a bad workspace 422s at validation instead of surfacing as a
    mid-provision clone error.

    :param workspace: The raw request workspace, e.g.
        ``"https://github.com/org/repo#release-1.2"``.
    :returns: The parsed, validated :class:`RepoWorkspace`.
    :raises ValueError: When the URL or branch fragment is malformed.
    """
    url, sep, fragment = workspace.partition("#")
    if any(ch.isspace() for ch in workspace):
        raise ValueError("a repository workspace must not contain whitespace")
    # Each workspace is stored verbatim in its own relaunch label, whose value
    # column is capped; reject an over-long one at parse so it can't be silently
    # truncated on write and relaunch/fork the wrong ref.
    if len(workspace) > LABEL_VALUE_MAX_LEN:
        raise ValueError(
            f"a repository workspace must be at most {LABEL_VALUE_MAX_LEN} characters "
            f"(got {len(workspace)}) — shorten the URL or branch"
        )
    # Reject embedded credentials (``user:token@host``) BEFORE any error that
    # echoes the URL: the token would otherwise be persisted verbatim in a
    # session label and the sandbox Pod spec, and leak into the error/logs. A
    # well-formed URL of either form has no ``@`` after the scheme (https) or the
    # ``git@`` user (ssh), so any ``@`` in the remainder is embedded userinfo —
    # for both forms. The message must not echo the URL (it carries the secret);
    # connect the account so the clone authenticates via the credential broker.
    _cred_msg = (
        "a repository URL must not embed credentials (user:token@host) — "
        "connect the account instead of putting a token in the URL"
    )
    if url.startswith("https://"):
        rest = url[len("https://") :]
        if "@" in rest:
            raise ValueError(_cred_msg)
        host, slash, path = rest.partition("/")
        if not host or not slash or not path.strip("/"):
            raise ValueError(
                f"'{url}' is not a usable https repository URL — expected "
                "'https://<host>/<org>/<repo>'"
            )
    elif url.startswith("git@"):
        rest = url[len("git@") :]
        if "@" in rest:
            raise ValueError(_cred_msg)
        host, colon, path = rest.partition(":")
        if not host or not colon or not path.strip("/"):
            raise ValueError(
                f"'{url}' is not a usable ssh repository URL — expected 'git@<host>:<org>/<repo>'"
            )
    else:
        # Never echo the URL: an unrecognised scheme (e.g. ``HTTPS://``) can still carry userinfo.
        raise ValueError(
            "not a supported repository URL — use "
            "'https://<host>/<org>/<repo>' or 'git@<host>:<org>/<repo>'"
        )
    branch = _validate_clone_branch(fragment) if sep else None
    return RepoWorkspace(url=url, branch=branch, repo_name=_derive_repo_name(url))


def parse_project_repository(repository: object) -> RepoWorkspace:
    """
    Parse a project's saved ``{"url": ..., "branch": ...}`` repository.

    The project config is opaque client JSON, so this is the only place its
    repository shape is checked. The branch is kept apart from the URL so a
    ``#`` in the URL is rejected rather than read as a fragment.

    :param repository: The raw repository value, e.g.
        ``{"url": "https://git.example.com/team/app.git", "branch": "main"}``.
    :returns: The validated :class:`RepoWorkspace`.
    :raises ValueError: When the value is not an object with a string ``url``
        and an optional string ``branch``, or the URL or branch is malformed.
    """
    if not isinstance(repository, dict) or "url" not in repository:
        raise ValueError("repository must be an object with a 'url' and an optional 'branch'")
    if not set(repository) <= {"url", "branch"}:
        raise ValueError("repository may only set 'url' and 'branch'")
    url = repository["url"]
    branch = repository.get("branch")
    if not isinstance(url, str) or (branch is not None and not isinstance(branch, str)):
        raise ValueError("repository 'url' and 'branch' must be strings")
    url = url.strip()
    if "#" in url:
        raise ValueError("repository 'url' must not contain '#'; set 'branch' instead")
    branch = branch.strip() if branch else ""
    return parse_repo_workspace(f"{url}#{branch}" if branch else url)


def _modal_launcher_factory(
    image: str | None,
    secrets: list[str] | None,
) -> Callable[[], SandboxHostLauncher]:
    """
    Build the launcher factory for the YAML ``provider: modal`` path.

    :param image: Registry image reference with omnigent pre-installed,
        e.g. ``"docker.io/me/omnigent-host:latest"``, or ``None`` to
        use the official prebaked host image (env-overridable; see
        :func:`omnigent.onboarding.sandboxes.modal._build_sandbox_image`).
    :param secrets: Modal secret names whose env vars (harness LLM
        credentials, gateway URLs) are injected into every sandbox,
        e.g. ``["omnigent-llm"]``, or ``None`` to resolve from the
        launcher's env-var fallback / inject nothing.
    :returns: A factory producing parameterized Modal launchers.
    """

    def _build() -> SandboxHostLauncher:
        """Construct the Modal launcher (lazy SDK import inside)."""
        from omnigent.onboarding.sandboxes.modal import ModalSandboxLauncher

        return ModalSandboxLauncher(image=image, secrets=secrets)

    return _build


def _community_sandbox_providers() -> frozenset[str]:
    """Provider names contributed by packages, excluding every built-in.

    The registry merges built-ins and entry-point contributions into one map,
    so the difference against :data:`SUPPORTED_SANDBOX_PROVIDERS` is what
    isolates the contributed ones. Taking the difference rather than reaching
    for the registry's private built-in contribution keeps this to the
    registry's public API.

    Never raises: the registry records a broken plugin and carries on, and a
    server that refuses to start because somebody's optional package is
    malformed would be a worse failure than a provider that is simply absent.

    :returns: Contributed provider names, empty when none are installed.
    """
    from omnigent.onboarding.sandboxes import registry as sandbox_registry

    return frozenset(sandbox_registry.available_providers()) - SUPPORTED_SANDBOX_PROVIDERS


def _registry_token_ttl_s(provider: str) -> int:
    """The contributed provider's declared managed-token TTL, or the default.

    :param provider: A contributed provider name.
    :returns: Its ``managed_token_ttl_s``, falling back to the conservative
        Modal TTL when it declares none.
    """
    from omnigent.onboarding.sandboxes import registry as sandbox_registry

    meta = sandbox_registry.get_provider_metadata(provider)
    ttl = meta.managed_token_ttl_s if meta is not None else None
    return ttl if ttl is not None else MODAL_MANAGED_TOKEN_TTL_S


def _parse_registry_config(provider: str, section: dict[str, object] | None) -> None:
    """Validate a community provider's config block at parse time.

    Mirrors the built-ins: operator typos in ``sandbox.<provider>`` stop
    server startup rather than surfacing as a runtime error on the first
    managed session.

    :param provider: A contributed provider name.
    :param section: The ``sandbox.<provider>`` mapping, or ``None`` when
        the block is absent (accepted when no ``config_model`` is declared).
    :raises ValueError: When the block fails validation against the
        provider's declared ``config_model``.
    """
    from omnigent.onboarding.sandboxes import registry as sandbox_registry

    meta = sandbox_registry.get_provider_metadata(provider)
    if meta is None or meta.config_model is None:
        return
    try:
        meta.config_model(**dict(section or {}))
    except Exception as exc:
        raise ValueError(
            f"server config 'sandbox.{provider}' is invalid for provider '{provider}': {exc}"
        ) from exc


def _registry_launcher_factory(
    provider: str, config: dict[str, object] | None
) -> Callable[[], SandboxHostLauncher]:
    """Build the launcher factory for a contributed provider.

    Construction is deferred into the returned callable for the same reason
    every built-in factory defers it: the launcher's SDK import happens in its
    constructor, and a server whose config names a provider should still start
    when that provider's optional dependency is missing. The failure then
    surfaces on the launch that needs it, naming the provider.

    :param provider: A contributed provider name.
    :param config: The provider's ``sandbox.<provider>`` block (already
        validated against ``config_model`` at parse time), or ``None`` when
        the block is absent.
    :returns: A factory producing that provider's launcher.
    """

    def _build() -> SandboxHostLauncher:
        """Construct the contributed launcher (lazy import inside)."""
        from omnigent.onboarding.sandboxes import registry as sandbox_registry

        return sandbox_registry.instantiate(provider, config=config)

    return _build


def _unsupported_launcher_factory(provider: str) -> Callable[[], SandboxHostLauncher]:
    """
    Build a factory that rejects launch for a not-yet-supported provider.

    Lets a deployment stage ``sandbox:`` config for a provider before
    managed-launch support lands: parsing succeeds, and the clear 400
    only surfaces if a managed session is actually requested.

    :param provider: The configured provider name, e.g. ``"daytona"``.
    :returns: A factory that raises ``HTTPException`` 400 when called.
    """

    def _reject() -> SandboxHostLauncher:
        """Reject the launch with the provider named."""
        raise HTTPException(
            status_code=400,
            detail=(
                f"managed hosts are not yet supported for the "
                f"'{provider}' sandbox provider — only "
                f"{', '.join(sorted(PROVIDERS_WITH_MANAGED_LAUNCH))} is implemented"
            ),
        )

    return _reject


_MAX_KEEP_WARM_S = 30 * 24 * 3600  # 30 days; a finite, sane ceiling on runner.idle_timeout_s


def _parse_keep_warm_s(raw: dict[str, object]) -> int | None:
    """Parse the top-level ``sandbox.keep_warm_s`` knob (positive seconds), or None.

    The single agent-sandbox timing knob: how long an idle sandbox stays warm
    (its runner alive) after the last turn before it suspends.
    """
    value = raw.get("keep_warm_s")
    if value is None:
        return None
    # It becomes runner.idle_timeout_s, where the runner does float(value): a
    # value rounding to 0 DISABLES the idle watchdog (never suspends), and an
    # oversized one (e.g. 10**400) overflows float() and stops the runner
    # starting. Require a whole number in [1, _MAX_KEEP_WARM_S] (30 days, far more
    # than any real keep-warm and safely finite). bool is an int subclass (reject
    # first); a float must be finite and integral (2.9 would silently truncate);
    # the range check runs on the int/float directly so a huge int never reaches
    # a float conversion here.
    _bad = "sandbox.keep_warm_s must be a whole number of seconds, 1 to 2592000 (30 days)"
    if isinstance(value, bool) or not isinstance(value, (int, float)):
        raise ValueError(_bad)
    if isinstance(value, float) and (not math.isfinite(value) or not value.is_integer()):
        raise ValueError(_bad)
    if not 1 <= value <= _MAX_KEEP_WARM_S:
        raise ValueError(_bad)
    return int(value)


def _apply_keep_warm(
    host_config: dict[str, object] | None, keep_warm_s: int | None
) -> dict[str, object] | None:
    """Map the ``keep_warm_s`` knob onto the in-sandbox ``runner.idle_timeout_s``.

    ``keep_warm_s`` is the single agent-sandbox timing knob and is authoritative:
    it wins over an explicit ``host_config.runner.idle_timeout_s`` (logging when it
    overrides one) so there is one source of truth. A no-op when unset.
    """
    if keep_warm_s is None:
        return host_config
    merged = dict(host_config or {})
    existing = merged.get("runner")
    runner = dict(existing) if isinstance(existing, dict) else {}
    if runner.get("idle_timeout_s") not in (None, keep_warm_s):
        _logger.info(
            "sandbox.keep_warm_s=%s overrides host_config.runner.idle_timeout_s=%s",
            keep_warm_s,
            runner.get("idle_timeout_s"),
        )
    runner["idle_timeout_s"] = keep_warm_s
    merged["runner"] = runner
    return merged


def deployment_with_sandbox_profile(
    deployment: ManagedSandboxDeployment,
    snapshot: dict[str, Any] | None,
    *,
    unprofiled_host: Host | None = None,
) -> ManagedSandboxDeployment:
    """Carry the accepted profile or an admitted legacy host into its launcher."""
    if snapshot is not None:
        entry = deployment.for_provider(snapshot["provider"])
    elif unprofiled_host is not None:
        entry = deployment.recorded(unprofiled_host.sandbox_provider)
    else:
        return deployment
    if entry is None:
        raise HTTPException(status_code=400, detail="The sandbox profile provider is unavailable")
    return replace(
        deployment,
        configs=tuple(
            replace(
                config,
                profile_selection=snapshot,
                unprofiled_host_id=(
                    unprofiled_host.host_id
                    if snapshot is None and unprofiled_host is not None
                    else None
                ),
            )
            if config is entry
            else config
            for config in deployment.configs
        ),
    )


def deployment_with_inference_snapshot(
    deployment: ManagedSandboxDeployment, snapshot: dict[str, Any] | None
) -> ManagedSandboxDeployment:
    """Restore saved inference settings while retaining current sandbox lifecycle settings."""
    from omnigent.inference_config import snapshot_runtime_config

    runtime = snapshot_runtime_config(snapshot)
    if runtime is None:
        if not any((entry.host_config or {}).get("inference") for entry in deployment.configs):
            return deployment
        runtime = {"inference": {}}
    return replace(
        deployment,
        configs=tuple(
            replace(entry, host_config={**(entry.host_config or {}), **(runtime or {})})
            for entry in deployment.configs
        ),
    )


def _parse_host_config(raw: dict[str, object]) -> dict[str, object] | None:
    """
    Extract and validate the top-level ``sandbox.host_config`` block.

    Verbatim in-sandbox ``~/.omnigent/config.yaml`` content forwarded at
    managed launch (see :class:`ManagedSandboxConfig`). When a
    ``providers`` key is present, its SHAPE is validated through the same
    parser ``omnigent`` itself uses — structurally only: secret
    references (``api_key_ref: env:VAR``) name variables in the
    SANDBOX's environment, not the server's, so they are deliberately
    never resolved here. Validating at parse time matters doubly for
    this block: inside the sandbox a malformed ``providers`` entry
    degrades silently (the harness falls back to its own login), so
    server startup is the only place a typo can fail loud.

    :param raw: The raw ``sandbox`` mapping.
    :returns: The validated ``host_config`` mapping, or ``None`` when
        the key is absent.
    :raises ValueError: When present but not a mapping, or when its
        ``providers`` block fails shape validation.
    """
    host_config = raw.get("host_config")
    if host_config is None:
        return None
    if not isinstance(host_config, dict):
        raise ValueError(
            "server config 'sandbox.host_config' must be a mapping — verbatim "
            "in-sandbox ~/.omnigent/config.yaml content merged in before "
            "'omnigent host' starts"
        )
    # Key presence, not get(): an explicit `providers: null` would skip
    # validation here yet still ride to the sandbox, where the merge writes
    # `providers: null` over any existing block — the silent degradation this
    # parse exists to prevent.
    from omnigent.inference_config import parse_inference_config, validate_inference_credentials

    if parse_inference_config(host_config):
        validate_inference_credentials(host_config)
    if "providers" in host_config:
        providers = host_config["providers"]
        # load_providers silently ignores a non-mapping providers value, so
        # the mapping check must happen here to fail loud.
        if not isinstance(providers, dict):
            raise ValueError("server config 'sandbox.host_config.providers' must be a mapping")
        # Lazy imports, matching the provider branches below: the parse path
        # must not pull the onboarding layer in at module import time.
        from omnigent.errors import OmnigentError
        from omnigent.onboarding.provider_config import get_default_provider, load_providers

        try:
            parsed_providers = load_providers(host_config)
            default_scopes = {
                scope
                for provider in parsed_providers.values()
                for scope in provider.default_families
            }
            for scope in sorted(default_scopes):
                get_default_provider(host_config, scope)
        except OmnigentError as exc:
            raise ValueError(
                f"server config 'sandbox.host_config.providers' is invalid: {exc}"
            ) from exc
        for provider in parsed_providers.values():
            for family_name, family in provider.families.items():
                if family.api_key is not None:
                    raise ValueError(
                        "server config "
                        f"'sandbox.host_config.providers.{provider.name}."
                        f"{family_name}.api_key' must not contain an inline API key — "
                        "use api_key_ref: env:VAR instead"
                    )
    # The block rides json.dumps to the sandbox on every launch, and
    # yaml.safe_load produces values json can't take (an unquoted date
    # becomes datetime.date) — round-trip now so that fails startup, not
    # every launch.
    import json

    try:
        serialized = json.dumps(host_config)
        round_tripped = json.loads(serialized)
    except (TypeError, ValueError) as exc:
        raise ValueError(
            f"server config 'sandbox.host_config' must be JSON-serializable "
            f"(quote YAML scalars like dates): {exc}"
        ) from exc
    if round_tripped != host_config:
        raise ValueError(
            "server config 'sandbox.host_config' must be JSON-serializable without loss "
            "(mapping keys must be strings and values must preserve their JSON types)"
        )
    return host_config


def parse_sandbox_config(raw: object) -> ManagedSandboxDeployment | None:
    """
    Parse and validate the server config's ``sandbox:`` section.

    Fails loud on malformed config (an operator typo should stop server
    startup, not surface as a runtime 502 on the first managed session).

    Takes either a scalar ``provider:`` (one provider) or a ``providers:``
    list (several, offered side by side), never both. ``server_url`` /
    ``host_config`` stay top-level and apply to every entry. ``token_ttl_s``
    overrides provider defaults and can also be set per entry::

        sandbox:
          server_url: https://omnigent.example.com
          providers:
            - provider: modal
              modal: {image: docker.io/me/omnigent-host:latest}
            - provider: e2b

    :param raw: The raw ``sandbox`` value from the server config YAML.
        ``None`` when the section is absent.
    :returns: The parsed deployment, or ``None`` when *raw* is ``None``
        (managed hosts not configured).
    :raises ValueError: When the section is present but malformed.
    """
    if raw is None:
        return None
    if not isinstance(raw, dict):
        raise ValueError("server config 'sandbox' must be a mapping")
    reaper = _parse_managed_sandbox_reaper_config(raw)
    raw_drain = raw.get("shutdown_drain_s", 0)
    if not isinstance(raw_drain, (int, float)) or isinstance(raw_drain, bool):
        raise ValueError(_SHUTDOWN_DRAIN_ERROR)
    try:
        shutdown_drain_s = float(raw_drain)
    except OverflowError:
        raise ValueError(_SHUTDOWN_DRAIN_ERROR) from None
    if "providers" in raw:
        return replace(
            _parse_multi_provider_sandbox_config(raw, reaper=reaper),
            shutdown_drain_s=shutdown_drain_s,
        )
    return ManagedSandboxDeployment.single(
        _parse_single_provider_sandbox_config(raw),
        reaper=reaper,
        shutdown_drain_s=shutdown_drain_s,
    )


def _parse_managed_sandbox_reaper_config(
    raw: dict[str, object],
) -> ManagedSandboxReaperConfig:
    """Parse the deployment-wide ``sandbox.reaper`` block."""
    reaper_raw = raw.get("reaper")
    if reaper_raw is None:
        return ManagedSandboxReaperConfig()
    if not isinstance(reaper_raw, dict):
        raise ValueError("server config 'sandbox.reaper' must be a mapping")
    _reject_unknown_keys(
        reaper_raw,
        {"enabled", "terminate_after_offline_days", "sweep_interval_s"},
        "sandbox.reaper",
    )
    enabled = reaper_raw.get("enabled", False)
    if not isinstance(enabled, bool):
        raise ValueError("server config 'sandbox.reaper.enabled' must be a boolean")
    terminate_after_offline_days = reaper_raw.get("terminate_after_offline_days", 30)
    if (
        not isinstance(terminate_after_offline_days, int)
        or isinstance(terminate_after_offline_days, bool)
        or terminate_after_offline_days <= 0
    ):
        raise ValueError(
            "server config 'sandbox.reaper.terminate_after_offline_days' "
            "must be a positive integer"
        )
    sweep_interval_s = reaper_raw.get("sweep_interval_s", 24 * 60 * 60)
    if (
        not isinstance(sweep_interval_s, int)
        or isinstance(sweep_interval_s, bool)
        or sweep_interval_s <= 0
    ):
        raise ValueError(
            "server config 'sandbox.reaper.sweep_interval_s' must be a positive integer"
        )
    return ManagedSandboxReaperConfig(
        enabled=enabled,
        terminate_after_offline_days=terminate_after_offline_days,
        sweep_interval_s=sweep_interval_s,
    )


def _parse_multi_provider_sandbox_config(
    raw: dict[str, object],
    *,
    reaper: ManagedSandboxReaperConfig,
) -> ManagedSandboxDeployment:
    """
    Parse the ``sandbox.providers`` list shape into a deployment.

    Entries go through the single-provider parser with the shared
    top-level keys folded in, so a provider block validates identically
    in either shape.

    :param raw: The raw ``sandbox`` mapping, containing ``providers``.
    :returns: A deployment holding one config per listed provider.
    :raises ValueError: When the list or any entry is malformed.
    """
    if "provider" in raw:
        raise ValueError(
            "server config 'sandbox' must set either 'provider' (one provider) "
            "or 'providers' (several), not both"
        )
    entries = raw.get("providers")
    if not isinstance(entries, list) or not entries:
        raise ValueError(
            "server config 'sandbox.providers' must be a non-empty list of "
            "provider mappings, e.g. [{provider: modal}, {provider: e2b}]"
        )
    if "default_profile_id" in raw:
        raise ValueError(
            "server config 'sandbox.default_profile_id' names one provider's profile; "
            "set it inside that provider's 'sandbox.providers' entry"
        )
    # Shared keys describe THIS server, so they ride into every entry
    # instead of being repeated per entry.
    shared = {
        key: value
        for key, value in raw.items()
        if key not in {"providers", "provider", "reaper", "shutdown_drain_s"}
    }
    parsed: list[ManagedSandboxConfig] = []
    seen: set[str] = set()
    for index, entry in enumerate(entries):
        if not isinstance(entry, dict):
            raise ValueError(
                f"server config 'sandbox.providers[{index}]' must be a mapping "
                "naming a provider, e.g. {provider: modal}"
            )
        if "providers" in entry:
            raise ValueError(
                f"server config 'sandbox.providers[{index}]' must not nest 'providers'"
            )
        for key in ("reaper", "shutdown_drain_s"):
            if key in entry:
                raise ValueError(
                    f"server config 'sandbox.{key}' is deployment-wide and must be set "
                    "next to 'providers', not inside a provider entry"
                )
        config = _parse_single_provider_sandbox_config({**shared, **entry})
        # Always a str: the single-provider parser rejects anything else.
        name = str(config.provider)
        if name in seen:
            raise ValueError(f"server config 'sandbox.providers' lists {name!r} more than once")
        seen.add(name)
        parsed.append(config)
    return ManagedSandboxDeployment(configs=tuple(parsed), reaper=reaper)


def _parse_git_clone_options(raw: object) -> GitCloneOptions:
    if raw is None:
        return GitCloneOptions()
    if not isinstance(raw, dict):
        raise ValueError("server config 'sandbox.git_clone' must be a mapping")
    if raw.keys() - {"depth", "single_branch", "filter", "tags"}:
        raise ValueError("sandbox.git_clone only accepts depth, single_branch, filter, and tags")
    return GitCloneOptions(**raw)


def _parse_single_provider_sandbox_config(raw: dict[str, object]) -> ManagedSandboxConfig:
    """
    Parse one provider's ``sandbox`` mapping (the scalar ``provider:`` shape).

    :param raw: The raw ``sandbox`` mapping, with a scalar ``provider``.
    :returns: The parsed single-provider config.
    :raises ValueError: When the mapping is malformed.
    """
    provider = raw.get("provider")
    community = _community_sandbox_providers()
    if not isinstance(provider, str) or (
        provider not in SUPPORTED_SANDBOX_PROVIDERS and provider not in community
    ):
        supported = ", ".join(sorted(SUPPORTED_SANDBOX_PROVIDERS | community))
        raise ValueError(
            f"server config 'sandbox.provider' must be one of: {supported} (got {provider!r})"
        )
    warm_pool = _parse_agent_sandbox_warm_pool(raw)
    git_clone = _parse_git_clone_options(raw.get("git_clone"))
    server_url = raw.get("server_url")
    if not isinstance(server_url, str) or not server_url.strip():
        raise ValueError(
            "server config 'sandbox.server_url' is required — the public URL "
            "of this server that sandboxed hosts connect back to"
        )
    # Validated regardless of provider (like server_url): a malformed
    # host_config should stop startup even for staged/unsupported providers.
    host_config = _parse_host_config(raw)
    stop_on_archive = raw.get("stop_on_archive", False)
    if not isinstance(stop_on_archive, bool):
        raise ValueError("server config 'sandbox.stop_on_archive' must be a boolean")
    model_discovery = raw.get("model_discovery", {})
    if not isinstance(model_discovery, dict):
        raise ValueError("sandbox.model_discovery must be a mapping")
    for name, discovery in model_discovery.items():
        if not isinstance(discovery, dict) or set(discovery) - {
            "base_url",
            "api_key_ref",
            "auth_command",
            "family",
        }:
            raise ValueError(f"Invalid sandbox.model_discovery entry {name!r}")
        if not isinstance(discovery.get("base_url"), str):
            raise ValueError(f"sandbox.model_discovery.{name} requires base_url")
        if not (discovery.get("api_key_ref") or discovery.get("auth_command")):
            raise ValueError(f"sandbox.model_discovery.{name} requires a credential reference")
    from omnigent.inference_config import validate_inference_credentials

    validate_inference_credentials({}, model_discovery)
    if provider == "agent_sandbox":
        host_config = _apply_keep_warm(host_config, _parse_keep_warm_s(raw))
    manages_profiles = False
    if provider == "modal":
        launcher_factory = _modal_launcher_factory(
            _parse_modal_image(raw), _parse_modal_secrets(raw)
        )
        token_ttl_s = MODAL_MANAGED_TOKEN_TTL_S
    elif provider == "daytona":
        from omnigent.onboarding.sandboxes.daytona import minimum_auto_stop_minutes

        section = _parse_provider_section(raw, "daytona")
        snapshot = _parse_provider_string(raw, "daytona", "snapshot")
        if section is not None:
            _reject_unknown_keys(
                section,
                {
                    "image",
                    "snapshot",
                    "env",
                    "cpu",
                    "memory",
                    "disk",
                    "auto_stop_minutes",
                    "auto_delete_interval",
                    "secrets",
                },
                "sandbox.daytona",
            )
            if snapshot is not None and section.get("image") is not None:
                raise ValueError("sandbox.daytona.snapshot conflicts with sandbox.daytona.image")
        auto_stop_minutes = _parse_provider_nonnegative_int(raw, "daytona", "auto_stop_minutes")
        min_auto_stop_minutes = minimum_auto_stop_minutes()
        if auto_stop_minutes and auto_stop_minutes < min_auto_stop_minutes:
            raise ValueError(
                "server config 'sandbox.daytona.auto_stop_minutes' must be 0 (the default) or at "
                f"least {min_auto_stop_minutes} (twice the keepalive interval), "
                f"got {auto_stop_minutes}"
            )
        launcher_factory = _daytona_launcher_factory(
            image=_parse_provider_image(raw, "daytona"),
            snapshot=snapshot,
            env=_parse_provider_env(raw, "daytona"),
            cpu=_parse_provider_positive_int(raw, "daytona", "cpu"),
            memory=_parse_provider_positive_int(raw, "daytona", "memory"),
            disk=_parse_provider_positive_int(raw, "daytona", "disk"),
            auto_stop_minutes=auto_stop_minutes,
            auto_delete_interval=_parse_provider_nonnegative_int(
                raw, "daytona", "auto_delete_interval"
            ),
            secrets=_parse_provider_str_mapping(raw, "daytona", "secrets"),
        )
        token_ttl_s = DAYTONA_MANAGED_TOKEN_TTL_S
    elif provider == "blaxel":
        from omnigent.onboarding.sandboxes.blaxel import managed_token_ttl_s

        section = _parse_provider_section(raw, "blaxel")
        if section is not None:
            _reject_unknown_keys(
                section,
                {"image", "env", "region", "memory_mb", "ttl"},
                "sandbox.blaxel",
            )
        blaxel_ttl = _parse_provider_string(raw, "blaxel", "ttl")
        launcher_factory = _blaxel_launcher_factory(
            image=_parse_blaxel_image(raw),
            env=_parse_provider_env(raw, "blaxel"),
            region=_parse_provider_string(raw, "blaxel", "region"),
            memory_mb=_parse_provider_positive_int(raw, "blaxel", "memory_mb"),
            ttl=blaxel_ttl,
        )
        # Derived from sandbox.blaxel.ttl so the token always outlives the
        # sandbox age at which Blaxel reaps the host.
        try:
            token_ttl_s = managed_token_ttl_s(blaxel_ttl)
        except ValueError as exc:
            raise ValueError(f"server config 'sandbox.blaxel.ttl' is invalid: {exc}") from exc
    elif provider == "boxlite":
        section = _boxlite_section(raw)
        _reject_unknown_keys(
            section,
            {"image", "env", "local", "cloud", "disk_size_gb", "cpus", "memory_mib"},
            "sandbox.boxlite",
        )
        endpoint, home_dir, registry = _parse_boxlite_mode(section)
        launcher_factory = _boxlite_launcher_factory(
            endpoint,
            _parse_boxlite_image(section),
            _parse_boxlite_env(section),
            home_dir,
            registry,
            _parse_provider_positive_int(raw, "boxlite", "disk_size_gb"),
            _parse_provider_positive_int(raw, "boxlite", "cpus"),
            _parse_provider_positive_int(raw, "boxlite", "memory_mib"),
        )
        token_ttl_s = BOXLITE_MANAGED_TOKEN_TTL_S
    elif provider == "cwsandbox":
        from omnigent.onboarding.sandboxes.cwsandbox import managed_token_ttl_s

        launcher_factory = _cwsandbox_launcher_factory(
            _parse_cwsandbox_image(raw), _parse_cwsandbox_env(raw)
        )
        # Derived from OMNIGENT_CWSANDBOX_MAX_LIFETIME_S so the token always
        # outlives the (operator-overridable) sandbox lifetime.
        token_ttl_s = managed_token_ttl_s()
    elif provider == "databricks":
        section = _parse_provider_section(raw, "databricks")
        if section is not None:
            _reject_unknown_keys(
                section,
                {
                    "sandbox_id_prefix",
                    "inactivity_timeout_s",
                    "bootstrap_command",
                    "proxy_bearer",
                    "workspace_host",
                    "image_uri",
                },
                "sandbox.databricks",
            )
        workspace_host = _parse_provider_string(raw, "databricks", "workspace_host")
        if workspace_host is None:
            # Sandboxes are only reachable in the workspace that created them, so
            # pin it: an owner reconnected elsewhere is then refused, not orphaned.
            raise ValueError(
                "server config 'sandbox.databricks.workspace_host' is required — the "
                "workspace URL Sandboxes run in, e.g. https://<workspace>.cloud.databricks.com"
            )
        inactivity_timeout_s = _parse_provider_positive_int(
            raw, "databricks", "inactivity_timeout_s"
        )
        # The keepalive must land before the idle stop, or a Sandbox stops mid-run.
        min_timeout_s = 2 * resolve_managed_keepalive_interval_s("databricks")
        if inactivity_timeout_s is not None and inactivity_timeout_s < min_timeout_s:
            raise ValueError(
                "server config 'sandbox.databricks.inactivity_timeout_s' must be at least "
                f"{min_timeout_s:.0f} (twice the keepalive interval), got {inactivity_timeout_s}"
            )
        launcher_factory = _databricks_launcher_factory(
            sandbox_id_prefix=_parse_provider_string(raw, "databricks", "sandbox_id_prefix"),
            inactivity_timeout_s=inactivity_timeout_s,
            bootstrap_command=_parse_provider_string(raw, "databricks", "bootstrap_command"),
            proxy_bearer=bool(_parse_provider_bool(raw, "databricks", "proxy_bearer")),
            workspace_host=workspace_host,
            image_uri=_parse_provider_string(raw, "databricks", "image_uri"),
        )
        # Sandboxes stop on idle and resume under the same id; the token must
        # outlive an idle weekend. A wake re-arms a fresh token anyway.
        token_ttl_s = DATABRICKS_MANAGED_TOKEN_TTL_S
    elif provider == "islo":
        launcher_factory = _islo_launcher_factory(
            image=_parse_provider_image(raw, "islo"),
            env=_parse_provider_env(raw, "islo"),
            base_url=_parse_provider_string(raw, "islo", "base_url"),
            gateway_profile=_parse_provider_string(raw, "islo", "gateway_profile"),
            snapshot_name=_parse_provider_string(raw, "islo", "snapshot_name"),
            workdir=_parse_provider_string(raw, "islo", "workdir"),
            vcpus=_parse_provider_positive_int(raw, "islo", "vcpus"),
            memory_mb=_parse_provider_positive_int(raw, "islo", "memory_mb"),
            disk_gb=_parse_provider_positive_int(raw, "islo", "disk_gb"),
            idle_pause_after_s=_parse_islo_idle_pause_after_s(raw),
        )
        token_ttl_s = ISLO_MANAGED_TOKEN_TTL_S
    elif provider == "e2b":
        from omnigent.onboarding.sandboxes.e2b import managed_token_ttl_s

        launcher_factory = _e2b_launcher_factory(
            _parse_e2b_template(raw), _parse_provider_env(raw, "e2b")
        )
        # Derived from OMNIGENT_E2B_MAX_LIFETIME_S so the token always
        # outlives the (operator-overridable) sandbox lifetime — mirrors
        # the cwsandbox path.
        token_ttl_s = managed_token_ttl_s()
    elif provider == "gensee":
        from omnigent.onboarding.sandboxes.gensee import MANAGED_TOKEN_TTL_S

        section = _parse_provider_section(raw, "gensee")
        if section is not None:
            _reject_unknown_keys(
                section,
                {
                    "endpoint",
                    "api_token_env",
                    "workspace_root",
                    "operation_timeout_s",
                    "poll_interval_s",
                    "request_timeout_s",
                    "retry_timeout_s",
                    "env",
                },
                "sandbox.gensee",
            )
        launcher_factory = _gensee_launcher_factory(
            endpoint=_parse_provider_string(raw, "gensee", "endpoint"),
            api_token_env=_parse_provider_string(raw, "gensee", "api_token_env"),
            workspace_root=_parse_provider_string(raw, "gensee", "workspace_root"),
            operation_timeout_s=_parse_provider_positive_int(raw, "gensee", "operation_timeout_s"),
            poll_interval_s=_parse_provider_positive_int(raw, "gensee", "poll_interval_s"),
            request_timeout_s=_parse_provider_positive_int(raw, "gensee", "request_timeout_s"),
            retry_timeout_s=_parse_provider_nonnegative_int(raw, "gensee", "retry_timeout_s"),
            env=_parse_provider_env(raw, "gensee"),
        )
        token_ttl_s = MANAGED_TOKEN_TTL_S
    elif provider == "openshell":
        openshell_section = _parse_provider_section(raw, "openshell")
        if openshell_section is not None:
            _reject_unknown_keys(
                openshell_section,
                {
                    "image",
                    "env",
                    "cluster",
                    "workspace",
                    "providers",
                    "node_selector",
                    "runtime_class",
                },
                "sandbox.openshell",
            )
        launcher_factory = _openshell_launcher_factory(
            image=_parse_provider_image(raw, "openshell"),
            env=_parse_provider_env(raw, "openshell"),
            cluster=_parse_provider_string(raw, "openshell", "cluster"),
            workspace=_parse_provider_string(raw, "openshell", "workspace"),
            providers=_parse_provider_string_list(raw, "openshell", "providers"),
            node_selector=_parse_provider_str_mapping(raw, "openshell", "node_selector"),
            runtime_class=_parse_provider_string(raw, "openshell", "runtime_class"),
        )
        token_ttl_s = OPENSHELL_MANAGED_TOKEN_TTL_S
    elif provider in ("kubernetes", "agent_sandbox"):
        # Both providers launch the same Pod and read the same
        # `sandbox.kubernetes` block, so switching `sandbox.provider` between
        # them needs no other config change. Only the enclosing workload kind
        # and its reclamation differ (see the agent_sandbox launcher).
        kubernetes_section = _parse_provider_section(raw, "kubernetes")
        if kubernetes_section is not None:
            _reject_unknown_keys(
                kubernetes_section,
                {
                    "image",
                    "env",
                    "namespace",
                    "secret_name",
                    "service_account",
                    "node_selector",
                    "tolerations",
                    "kubeconfig",
                    "in_cluster",
                    "resources",
                    "pvc_mounts",
                    "secret_mounts",
                    "pod_ready_timeout_s",
                    "runtime_class",
                    "home_size_limit",
                },
                "sandbox.kubernetes",
            )
        pvc_mounts = _parse_kubernetes_pvc_mounts(raw)
        secret_mounts = _parse_kubernetes_secret_mounts(raw)
        _reject_overlapping_kubernetes_mounts(pvc_mounts, secret_mounts)
        launcher_factory = _kubernetes_launcher_factory(
            agent_sandbox=provider == "agent_sandbox",
            warm_pool=warm_pool,
            image=_parse_provider_image(raw, "kubernetes"),
            env=_parse_provider_env(raw, "kubernetes"),
            namespace=_parse_provider_string(raw, "kubernetes", "namespace"),
            secret_name=_parse_provider_string(raw, "kubernetes", "secret_name"),
            service_account=_parse_provider_string(raw, "kubernetes", "service_account"),
            node_selector=_parse_provider_str_mapping(raw, "kubernetes", "node_selector"),
            tolerations=_parse_kubernetes_tolerations(raw),
            kubeconfig=_parse_provider_string(raw, "kubernetes", "kubeconfig"),
            in_cluster=_parse_provider_bool(raw, "kubernetes", "in_cluster"),
            resources=_parse_kubernetes_resources(raw),
            pvc_mounts=pvc_mounts,
            secret_mounts=secret_mounts,
            pod_ready_timeout_s=_parse_provider_positive_int(
                raw, "kubernetes", "pod_ready_timeout_s"
            ),
            runtime_class=_parse_provider_string(raw, "kubernetes", "runtime_class"),
            home_size_limit=_parse_kubernetes_home_size_limit(raw),
        )
        token_ttl_s = KUBERNETES_MANAGED_TOKEN_TTL_S
    elif provider == "microsandbox":
        microsandbox_section = _parse_provider_section(raw, "microsandbox")
        if microsandbox_section is not None:
            _reject_unknown_keys(
                microsandbox_section,
                {"image", "cpus", "memory_mib", "env", "idle_timeout_s", "network", "host_ports"},
                "sandbox.microsandbox",
            )
        launcher_factory = _microsandbox_launcher_factory(
            image=_parse_provider_image(raw, "microsandbox"),
            env=_parse_provider_env(raw, "microsandbox"),
            cpus=_parse_provider_positive_int(raw, "microsandbox", "cpus"),
            memory_mib=_parse_provider_positive_int(raw, "microsandbox", "memory_mib"),
            idle_timeout_s=_parse_microsandbox_idle_timeout_s(raw),
            network=_parse_microsandbox_network(raw),
            host_ports=_resolve_microsandbox_host_ports(raw, server_url),
        )
        token_ttl_s = MICROSANDBOX_MANAGED_TOKEN_TTL_S
    elif provider == "lambda_microvm":
        from omnigent.onboarding.sandboxes.lambda_microvm import managed_token_ttl_s

        lambda_section = _parse_provider_section(raw, "lambda_microvm")
        if lambda_section is not None:
            _reject_unknown_keys(
                lambda_section,
                {
                    "region",
                    "image_identifier",
                    "image_version",
                    "execution_role_arn",
                    "env",
                    "egress_network_connectors",
                },
                "sandbox.lambda_microvm",
            )
        launcher_factory = _lambda_microvm_launcher_factory(
            region=_parse_provider_string(raw, "lambda_microvm", "region"),
            image_identifier=_parse_provider_string(raw, "lambda_microvm", "image_identifier"),
            image_version=_parse_provider_string(raw, "lambda_microvm", "image_version"),
            execution_role_arn=_parse_provider_string(raw, "lambda_microvm", "execution_role_arn"),
            env=_parse_provider_env(raw, "lambda_microvm"),
            egress_network_connectors=_parse_provider_string_list(
                raw, "lambda_microvm", "egress_network_connectors"
            ),
        )
        # Derived from OMNIGENT_LAMBDA_MICROVM_MAX_LIFETIME_S so the token always
        # outlives the (operator-overridable) 8 h MicroVM lifetime, mirroring the
        # cwsandbox / e2b path. A resume that preserves the host keeps this token.
        token_ttl_s = managed_token_ttl_s()
    elif provider in community:
        # A provider contributed through the `omnigent.sandbox_providers`
        # entry point group. The registry has validated it (name not shadowing
        # a built-in, launcher class under `omnigent.community.sandbox.*`) at
        # import time, so this only has to validate the config block and build
        # the factory.
        #
        # Deliberately below every built-in branch and gated on `community`,
        # which excludes anything in SUPPORTED_SANDBOX_PROVIDERS. Built-ins
        # that are listed but have no branch - `lakebox` today - must keep
        # falling through to the staged rejection below rather than silently
        # gaining a launcher.
        section = _parse_provider_section(raw, provider)
        _parse_registry_config(provider, section)
        launcher_factory = _registry_launcher_factory(provider, section)
        token_ttl_s = _registry_token_ttl_s(provider)
        from omnigent.onboarding.sandboxes import registry as sandbox_registry

        metadata = sandbox_registry.get_provider_metadata(provider)
        manages_profiles = metadata is not None and metadata.manages_profiles
    else:
        launcher_factory = _unsupported_launcher_factory(provider)
        # Never consulted (the factory rejects before any token is
        # minted); the conservative modal TTL keeps the field total.
        token_ttl_s = MODAL_MANAGED_TOKEN_TTL_S
    configured_token_ttl_s = raw.get("token_ttl_s")
    if configured_token_ttl_s is not None:
        if (
            not isinstance(configured_token_ttl_s, int)
            or isinstance(configured_token_ttl_s, bool)
            or not 300 <= configured_token_ttl_s <= 365 * 24 * 3600
        ):
            raise ValueError(
                "server config 'sandbox.token_ttl_s' must be an integer from "
                "300 to 31536000 seconds (5 minutes to 365 days), or null for the provider default"
            )
        token_ttl_s = configured_token_ttl_s
    default_profile_id = raw.get("default_profile_id")
    if default_profile_id is not None:
        if not manages_profiles:
            raise ValueError(
                "server config 'sandbox.default_profile_id' requires a provider that "
                "manages sandbox profiles"
            )
        if not isinstance(default_profile_id, str) or not re.fullmatch(
            PROFILE_ID_PATTERN, default_profile_id
        ):
            raise ValueError(
                "server config 'sandbox.default_profile_id' must be a profile id: "
                "lowercase letters, digits, '_' or '-', at most 64 characters"
            )
    return ManagedSandboxConfig(
        server_url=server_url.strip().rstrip("/"),
        launcher_factory=launcher_factory,
        token_ttl_s=token_ttl_s,
        managed_launch_supported=(
            provider in PROVIDERS_WITH_MANAGED_LAUNCH or provider in community
        ),
        provider=provider,
        host_config=host_config,
        model_discovery=model_discovery,
        git_clone=git_clone,
        manages_profiles=manages_profiles,
        default_profile_id=default_profile_id,
        stop_on_archive=stop_on_archive,
    )


def _parse_modal_image(raw: dict[str, object]) -> str | None:
    """
    Extract and validate the modal image from the raw ``sandbox`` dict.

    The ``modal`` section and its ``image`` field are OPTIONAL — when
    absent, sandboxes boot from the official prebaked host image
    (env-overridable; see
    :func:`omnigent.onboarding.sandboxes.modal._build_sandbox_image`).
    A present-but-malformed value still fails loud.

    :param raw: The raw ``sandbox`` mapping (provider already known to
        be ``"modal"``).
    :returns: The validated image reference, or ``None`` to use the
        official default.
    :raises ValueError: When ``sandbox.modal`` is present but not a
        mapping, or ``sandbox.modal.image`` is present but not a
        non-empty string.
    """
    modal_raw = raw.get("modal")
    if modal_raw is None:
        return None
    if not isinstance(modal_raw, dict):
        raise ValueError("server config 'sandbox.modal' must be a mapping")
    image = modal_raw.get("image")
    if image is None:
        return None
    if not isinstance(image, str) or not image.strip():
        raise ValueError(
            "server config 'sandbox.modal.image' must be a registry image "
            "reference with omnigent pre-installed, e.g. "
            "'docker.io/me/omnigent-host:latest' (omit it to use the "
            "official image)"
        )
    return image.strip()


def _parse_modal_secrets(raw: dict[str, object]) -> list[str] | None:
    """
    Extract and validate the modal secret names from the ``sandbox`` dict.

    ``sandbox.modal.secrets`` names the Modal secrets whose env vars
    (harness LLM credentials, gateway base URLs) are injected into
    every managed sandbox. OPTIONAL — absent means the launcher's
    env-var fallback applies (or nothing is injected). A
    present-but-malformed value fails loud.

    :param raw: The raw ``sandbox`` mapping (provider already known to
        be ``"modal"``).
    :returns: The validated secret names, e.g. ``["omnigent-llm"]``,
        or ``None`` when not configured.
    :raises ValueError: When ``sandbox.modal`` is present but not a
        mapping, or ``sandbox.modal.secrets`` is present but not a
        list of non-empty strings.
    """
    modal_raw = raw.get("modal")
    if modal_raw is None:
        return None
    if not isinstance(modal_raw, dict):
        raise ValueError("server config 'sandbox.modal' must be a mapping")
    secrets = modal_raw.get("secrets")
    if secrets is None:
        return None
    if not isinstance(secrets, list) or not all(
        isinstance(name, str) and name.strip() for name in secrets
    ):
        raise ValueError(
            "server config 'sandbox.modal.secrets' must be a list of Modal "
            "secret names, e.g. ['omnigent-llm']"
        )
    return [name.strip() for name in secrets]


def _daytona_launcher_factory(
    *,
    image: str | None,
    snapshot: str | None,
    env: list[str] | None,
    cpu: int | None,
    memory: int | None,
    disk: int | None,
    auto_stop_minutes: int | None,
    auto_delete_interval: int | None,
    secrets: dict[str, str] | None,
) -> Callable[[], SandboxHostLauncher]:
    """
    Build the launcher factory for the YAML ``provider: daytona`` path.

    :param image: Registry image reference with omnigent pre-installed,
        e.g. ``"docker.io/me/omnigent-host:latest"``, or ``None`` to
        use the official prebaked host image (env-overridable; see
        :class:`omnigent.onboarding.sandboxes.daytona.DaytonaSandboxLauncher`).
    :param snapshot: Name of an image registered in the Daytona project, or
        ``None`` to register *image*.
    :param env: Names of server-process environment variables (harness
        LLM credentials, gateway URLs, ``GIT_TOKEN``) injected into
        every sandbox, e.g. ``["OPENAI_API_KEY", "GIT_TOKEN"]``, or
        ``None`` to resolve from the launcher's env-var fallback /
        inject nothing.
    :param cpu: CPU cores per sandbox, or ``None`` for the launcher default.
    :param memory: Memory in GiB per sandbox, or ``None`` for the
        launcher default.
    :param disk: Disk in GiB per sandbox, or ``None`` for Daytona's own
        default.
    :param auto_stop_minutes: Minutes without a keepalive before Daytona
        stops a sandbox, or ``None`` / ``0`` for the 24-hour lifetime maximum.
    :param auto_delete_interval: Minutes a STOPPED sandbox lingers
        before Daytona deletes it server-side, or ``None`` to never
        delete it.
    :param secrets: Sandbox environment variable names mapped to pre-created
        Daytona project secret names, or ``None`` to attach no secrets.
    :returns: A factory producing parameterized Daytona launchers.
    """

    def _build() -> SandboxHostLauncher:
        """Construct the Daytona launcher (lazy SDK import inside)."""
        from omnigent.onboarding.sandboxes.daytona import DaytonaSandboxLauncher

        return DaytonaSandboxLauncher(
            image=image,
            snapshot=snapshot,
            env=env,
            cpu=cpu,
            memory=memory,
            disk=disk,
            auto_stop_minutes=auto_stop_minutes,
            auto_delete_interval=auto_delete_interval,
            secrets=secrets,
        )

    return _build


def _blaxel_launcher_factory(
    *,
    image: str | None,
    env: list[str] | None,
    region: str | None,
    memory_mb: int | None,
    ttl: str | None,
) -> Callable[[], SandboxHostLauncher]:
    """Build the launcher factory for the YAML ``provider: blaxel`` path."""

    def _build() -> SandboxHostLauncher:
        """Construct the Blaxel launcher; the optional SDK remains lazy."""
        from omnigent.onboarding.sandboxes.blaxel import BlaxelSandboxLauncher

        return BlaxelSandboxLauncher(
            image=image,
            env=env,
            region=region,
            memory_mb=memory_mb,
            ttl=ttl,
        )

    return _build


def _parse_blaxel_image(raw: dict[str, object]) -> str | None:
    """Extract an optional Blaxel image override for the public default."""
    section = _parse_provider_section(raw, "blaxel")
    if section is None:
        return None
    image = section.get("image")
    if image is None:
        return None
    if not isinstance(image, str) or not image.strip():
        raise ValueError(
            "server config 'sandbox.blaxel.image' must be a non-empty Blaxel image id, "
            "e.g. 'blaxel/omnigent-host:<tag>' (or omit it to use the "
            "public image or OMNIGENT_BLAXEL_HOST_IMAGE override)"
        )
    return image.strip()


def _boxlite_launcher_factory(
    endpoint: str | None,
    image: str | None,
    env: list[str] | None,
    home_dir: str | None,
    registry: dict[str, object] | None,
    disk_size_gb: int | None,
    cpus: int | None = None,
    memory_mib: int | None = None,
) -> Callable[[], SandboxHostLauncher]:
    """
    Build the launcher factory for the YAML ``provider: boxlite`` path.

    :param endpoint: Remote ``boxlite serve`` URL (cloud mode), or ``None`` for
        LOCAL mode — boxes run on the omnigent-server host as embedded micro-VMs
        (no daemon, no ``boxlite serve``).
    :param image: Registry image reference with omnigent pre-installed, or
        ``None`` to use the official prebaked host image (env-overridable; see
        :class:`omnigent.onboarding.sandboxes.boxlite.BoxliteSandboxLauncher`).
    :param env: Names of server-process environment variables (harness LLM
        credentials, gateway URLs, ``GIT_TOKEN``) injected into every box, e.g.
        ``["OPENAI_API_KEY", "GIT_TOKEN"]``, or ``None``.
    :param home_dir: LOCAL-mode boxlite data directory, or ``None`` for the
        default (``~/.boxlite``).
    :param registry: LOCAL-mode private-registry config for the host image
        (``host`` + optional ``transport`` / ``skip_verify`` / ``*_env``
        credential names), or ``None`` for anonymous pulls.
    :param disk_size_gb: Box disk size in GB, or ``None`` for the SDK default.
    :param cpus: Box vCPU count, or ``None`` for the built-in default.
    :param memory_mib: Box RAM in MiB, or ``None`` for the built-in default.
        The built-in is not enough for every workload — a guest-side OOM shows
        up host-side only as a stalled session — so operators need this knob.
    :returns: A factory producing parameterized boxlite launchers.
    """

    def _build() -> SandboxHostLauncher:
        """Construct the boxlite launcher (lazy SDK import inside)."""
        from omnigent.onboarding.sandboxes.boxlite import BoxliteSandboxLauncher

        return BoxliteSandboxLauncher(
            endpoint=endpoint,
            image=image,
            env=env,
            home_dir=home_dir,
            registry=registry,
            disk_size_gb=disk_size_gb,
            cpus=cpus,
            memory_mib=memory_mib,
        )

    return _build


def _boxlite_section(raw: dict[str, object]) -> dict[str, object]:
    """
    Return the validated ``sandbox.boxlite`` mapping (empty when absent).

    :raises ValueError: When ``sandbox.boxlite`` is present but not a mapping.
    """
    section = raw.get("boxlite")
    if section is None:
        return {}
    if not isinstance(section, dict):
        raise ValueError("server config 'sandbox.boxlite' must be a mapping")
    return section


def _reject_unknown_keys(mapping: dict[str, object], allowed: set[str], path: str) -> None:
    """
    Fail loud on any key outside *allowed* — catches typos and misplaced keys
    (e.g. ``endpoint`` at the section level instead of under ``cloud:``, or a
    misspelled ``passwrod_env``) that would otherwise be silently ignored and
    surface much later as a confusing runtime failure.
    """
    unknown = sorted(set(mapping) - allowed)
    if unknown:
        raise ValueError(
            f"server config '{path}' has unknown key(s): {', '.join(unknown)} "
            f"(allowed: {', '.join(sorted(allowed))})"
        )


def _parse_boxlite_mode(
    section: dict[str, object],
) -> tuple[str | None, str | None, dict[str, object] | None]:
    """
    Resolve the boxlite runtime MODE from the mutually-exclusive ``local`` /
    ``cloud`` sub-blocks and return the launcher's ``(endpoint, home_dir,
    registry)``.

    - ``cloud:`` present → CLOUD mode (a remote ``boxlite serve``).
      ``cloud.endpoint`` is required; the API key is read from
      ``BOXLITE_API_KEY`` in the server env (12-factor, not config).
    - else → LOCAL mode (embedded micro-VMs on the server host). The optional
      ``local:`` block carries ``home_dir`` / ``registry``.

    Setting both ``local`` and ``cloud`` is rejected — they are two different
    configurations and a session runs in exactly one mode.

    :returns: ``(endpoint, home_dir, registry)`` — only *endpoint* (cloud) or
        the *home_dir*/*registry* pair (local) is ever populated.
    :raises ValueError: On a malformed or ambiguous mode config.
    """
    # Test for KEY PRESENCE, not value: a bare `cloud:`/`local:` YAML key
    # parses to None, which must be rejected as malformed — not silently
    # fall through to LOCAL mode (a `cloud:` typo would then run locally).
    local_present = "local" in section
    cloud_present = "cloud" in section
    local_block = section.get("local")
    cloud_block = section.get("cloud")
    if local_present and cloud_present:
        raise ValueError(
            "server config 'sandbox.boxlite' must set at most one of 'local' or "
            "'cloud' — the two modes are mutually exclusive"
        )
    if cloud_present:
        if not isinstance(cloud_block, dict):
            raise ValueError("server config 'sandbox.boxlite.cloud' must be a mapping")
        _reject_unknown_keys(cloud_block, {"endpoint"}, "sandbox.boxlite.cloud")
        endpoint = cloud_block.get("endpoint")
        if not isinstance(endpoint, str) or not endpoint.strip():
            raise ValueError(
                "server config 'sandbox.boxlite.cloud.endpoint' is required — the "
                "boxlite REST URL, e.g. 'https://boxlite.example.com:8100'"
            )
        return endpoint.strip(), None, None
    # Local mode (the default when neither block is present).
    if not local_present:
        return None, None, None
    if not isinstance(local_block, dict):
        raise ValueError("server config 'sandbox.boxlite.local' must be a mapping")
    _reject_unknown_keys(local_block, {"home_dir", "registry"}, "sandbox.boxlite.local")
    return None, _parse_boxlite_home_dir(local_block), _parse_boxlite_registry(local_block)


def _parse_boxlite_image(section: dict[str, object]) -> str | None:
    """
    Extract the optional shared ``sandbox.boxlite.image`` (default: official
    host image). Shared by both modes.

    :returns: The validated image reference, or ``None`` to use the default.
    :raises ValueError: When present but not a non-empty string.
    """
    image = section.get("image")
    if image is None:
        return None
    if not isinstance(image, str) or not image.strip():
        raise ValueError(
            "server config 'sandbox.boxlite.image' must be a registry image "
            "reference with omnigent pre-installed, e.g. "
            "'docker.io/me/omnigent-host:latest' (omit it to use the official image)"
        )
    return image.strip()


def _parse_boxlite_env(section: dict[str, object]) -> list[str] | None:
    """
    Extract the optional shared ``sandbox.boxlite.env`` — SERVER-process
    environment variable NAMES whose values are injected into every box (names
    only, so secret values never live in the config file). Shared by both modes.

    :returns: The validated env var names, or ``None`` when not configured.
    :raises ValueError: When present but not a list of non-empty strings.
    """
    env = section.get("env")
    if env is None:
        return None
    if not isinstance(env, list) or not all(
        isinstance(name, str) and name.strip() for name in env
    ):
        raise ValueError(
            "server config 'sandbox.boxlite.env' must be a list of server "
            "environment variable NAMES to inject, e.g. ['OPENAI_API_KEY', 'GIT_TOKEN']"
        )
    return [name.strip() for name in env]


def _parse_boxlite_home_dir(local: dict[str, object]) -> str | None:
    """
    Extract the optional ``sandbox.boxlite.local.home_dir`` (boxlite data dir).

    :returns: The validated path, or ``None`` to use boxlite's default.
    :raises ValueError: When present but not a non-empty string.
    """
    home_dir = local.get("home_dir")
    if home_dir is None:
        return None
    if not isinstance(home_dir, str) or not home_dir.strip():
        raise ValueError(
            "server config 'sandbox.boxlite.local.home_dir' must be a non-empty path string"
        )
    return home_dir.strip()


def _parse_boxlite_registry(local: dict[str, object]) -> dict[str, object] | None:
    """
    Extract the optional ``sandbox.boxlite.local.registry`` block — private-
    registry config for pulling the host image in LOCAL mode.

    Shape: ``host`` (required) plus optional ``transport`` / ``skip_verify`` and
    the credential-NAME keys ``username_env`` / ``password_env`` / ``token_env``
    (which name server env vars holding the values — 12-factor, so secrets never
    live in the config file).

    :returns: The validated registry mapping, or ``None`` when not configured.
    :raises ValueError: When present but malformed.
    """
    registry = local.get("registry")
    if registry is None:
        return None
    if not isinstance(registry, dict):
        raise ValueError("server config 'sandbox.boxlite.local.registry' must be a mapping")
    _reject_unknown_keys(
        registry,
        {"host", "transport", "skip_verify", "username_env", "password_env", "token_env"},
        "sandbox.boxlite.local.registry",
    )
    host = registry.get("host")
    if not isinstance(host, str) or not host.strip():
        raise ValueError(
            "server config 'sandbox.boxlite.local.registry.host' is required — the "
            "registry hostname, e.g. 'ghcr.io'"
        )
    out: dict[str, object] = {"host": host.strip()}
    for key in ("transport", "username_env", "password_env", "token_env"):
        value = registry.get(key)
        if value is None:
            continue
        if not isinstance(value, str) or not value.strip():
            raise ValueError(
                f"server config 'sandbox.boxlite.local.registry.{key}' must be a non-empty string"
            )
        out[key] = value.strip()
    skip_verify = registry.get("skip_verify")
    if skip_verify is not None:
        if not isinstance(skip_verify, bool):
            raise ValueError(
                "server config 'sandbox.boxlite.local.registry.skip_verify' must be a boolean"
            )
        out["skip_verify"] = skip_verify
    if "token_env" in out and ("username_env" in out or "password_env" in out):
        raise ValueError(
            "server config 'sandbox.boxlite.local.registry': token_env is mutually "
            "exclusive with username_env/password_env — boxlite uses the bearer token "
            "and silently ignores basic auth, so set exactly one auth method"
        )
    return out


def _cwsandbox_launcher_factory(
    image: str | None,
    env: list[str] | None,
) -> Callable[[], SandboxHostLauncher]:
    """Build the launcher factory for the YAML ``provider: cwsandbox`` path."""

    def _build() -> SandboxHostLauncher:
        from omnigent.onboarding.sandboxes.cwsandbox import CWSandboxLauncher

        return CWSandboxLauncher(image=image, env=env)

    return _build


def _parse_cwsandbox_image(raw: dict[str, object]) -> str | None:
    """Extract and validate ``sandbox.cwsandbox.image`` (optional)."""
    section = raw.get("cwsandbox")
    if section is None:
        return None
    if not isinstance(section, dict):
        raise ValueError("server config 'sandbox.cwsandbox' must be a mapping")
    image = section.get("image")
    if image is None:
        return None
    if not isinstance(image, str) or not image.strip():
        raise ValueError(
            "server config 'sandbox.cwsandbox.image' must be a registry image "
            "reference with omnigent pre-installed (omit it to use the official image)"
        )
    return image.strip()


def _parse_cwsandbox_env(raw: dict[str, object]) -> list[str] | None:
    """Extract and validate ``sandbox.cwsandbox.env`` — server env var NAMES (optional)."""
    section = raw.get("cwsandbox")
    if section is None:
        return None
    if not isinstance(section, dict):
        raise ValueError("server config 'sandbox.cwsandbox' must be a mapping")
    env = section.get("env")
    if env is None:
        return None
    if not isinstance(env, list) or not all(
        isinstance(name, str) and name.strip() for name in env
    ):
        raise ValueError(
            "server config 'sandbox.cwsandbox.env' must be a list of server "
            "environment variable NAMES to inject, e.g. ['ANTHROPIC_API_KEY', 'GIT_TOKEN']"
        )
    return [name.strip() for name in env]


def _e2b_launcher_factory(
    template: str | None,
    env: list[str] | None,
) -> Callable[[], SandboxHostLauncher]:
    """
    Build the launcher factory for the YAML ``provider: e2b`` path.

    :param template: E2B template NAME the Omnigent host image was built
        into (``e2b template build``), or ``None`` to use the launcher's
        env-var fallback / the default template. Unlike the other
        providers' ``image`` field this is NOT a registry reference —
        E2B boots from templates (see
        :class:`omnigent.onboarding.sandboxes.e2b.E2BSandboxLauncher`).
    :param env: Names of server-process environment variables (harness
        LLM credentials, gateway URLs, ``GIT_TOKEN``) injected into
        every sandbox, e.g. ``["OPENAI_API_KEY", "GIT_TOKEN"]``, or
        ``None`` to resolve from the launcher's env-var fallback /
        inject nothing.
    :returns: A factory producing parameterized E2B launchers.
    """

    def _build() -> SandboxHostLauncher:
        """Construct the E2B launcher (lazy SDK import inside)."""
        from omnigent.onboarding.sandboxes.e2b import E2BSandboxLauncher

        return E2BSandboxLauncher(template=template, env=env)

    return _build


def _gensee_launcher_factory(
    *,
    endpoint: str | None,
    api_token_env: str | None,
    workspace_root: str | None,
    operation_timeout_s: int | None,
    poll_interval_s: int | None,
    request_timeout_s: int | None,
    retry_timeout_s: int | None,
    env: list[str] | None,
) -> Callable[[], SandboxHostLauncher]:
    """Build the launcher factory for the YAML ``provider: gensee`` path."""
    from omnigent.onboarding.sandboxes.gensee import (
        API_TOKEN_ENV_VAR,
        DEFAULT_OPERATION_TIMEOUT_S,
        DEFAULT_POLL_INTERVAL_S,
        DEFAULT_REQUEST_TIMEOUT_S,
        DEFAULT_RETRY_TIMEOUT_S,
        DEFAULT_WORKSPACE_ROOT,
        GenseeSandboxLauncher,
    )

    def _build() -> SandboxHostLauncher:
        return GenseeSandboxLauncher(
            endpoint=endpoint,
            api_token_env=api_token_env or API_TOKEN_ENV_VAR,
            workspace_root=workspace_root or DEFAULT_WORKSPACE_ROOT,
            operation_timeout_s=operation_timeout_s or DEFAULT_OPERATION_TIMEOUT_S,
            poll_interval_s=poll_interval_s or DEFAULT_POLL_INTERVAL_S,
            request_timeout_s=request_timeout_s or DEFAULT_REQUEST_TIMEOUT_S,
            retry_timeout_s=(
                retry_timeout_s if retry_timeout_s is not None else DEFAULT_RETRY_TIMEOUT_S
            ),
            env=env,
        )

    try:
        _build()
    except ValueError as exc:
        raise ValueError(f"server config 'sandbox.gensee' is invalid: {exc}") from exc

    return _build


def _parse_e2b_template(raw: dict[str, object]) -> str | None:
    """
    Extract and validate the e2b template from the ``sandbox`` dict.

    ``sandbox.e2b.template`` names the pre-built E2B template the
    Omnigent host image was built into — NOT a registry image reference
    (the wording every other provider's ``image`` field uses), because
    E2B cannot boot an arbitrary registry image. OPTIONAL — when absent,
    the launcher resolves :data:`~omnigent.onboarding.sandboxes.e2b.TEMPLATE_ENV_VAR`
    then the default template. A present-but-malformed value fails loud.

    :param raw: The raw ``sandbox`` mapping (provider already known to
        be ``"e2b"``).
    :returns: The validated template name, or ``None`` to use the
        launcher's fallback / default.
    :raises ValueError: When ``sandbox.e2b`` is present but not a
        mapping, or ``sandbox.e2b.template`` is present but not a
        non-empty string.
    """
    section = _parse_provider_section(raw, "e2b")
    if section is None:
        return None
    template = section.get("template")
    if template is None:
        return None
    if not isinstance(template, str) or not template.strip():
        raise ValueError(
            "server config 'sandbox.e2b.template' must be the NAME of a pre-built "
            "E2B template the omnigent host image was built into (e.g. "
            "'omnigent-host'; see deploy/e2b/README.md) — NOT a registry image "
            "reference (omit it to use the default template)"
        )
    return template.strip()


def _parse_islo_idle_pause_after_s(raw: dict[str, object]) -> int | None:
    """
    Extract Islo's managed idle-pause policy.

    Omitted keeps the Islo launcher's default. Explicit YAML ``null``
    disables provider-managed idle pause for operators who want manual
    lifecycle control.
    """
    from omnigent.onboarding.sandboxes.islo import DEFAULT_IDLE_PAUSE_AFTER_S

    section = _parse_provider_section(raw, "islo")
    if section is None or "idle_pause_after_s" not in section:
        return DEFAULT_IDLE_PAUSE_AFTER_S
    value = section["idle_pause_after_s"]
    if value is None:
        return None
    if not isinstance(value, int) or isinstance(value, bool) or value <= 0:
        raise ValueError(
            "server config 'sandbox.islo.idle_pause_after_s' must be a positive integer or null"
        )
    return value


def _databricks_launcher_factory(
    *,
    sandbox_id_prefix: str | None,
    inactivity_timeout_s: int | None,
    bootstrap_command: str | None,
    proxy_bearer: bool = False,
    workspace_host: str | None = None,
    image_uri: str | None = None,
) -> Callable[[], SandboxHostLauncher]:
    """Build the launcher factory for the YAML ``provider: databricks`` path."""

    def _build() -> SandboxHostLauncher:
        from omnigent.onboarding.sandboxes.databricks_sandbox import DatabricksSandboxLauncher

        return DatabricksSandboxLauncher(
            sandbox_id_prefix=sandbox_id_prefix,
            inactivity_timeout_s=inactivity_timeout_s,
            bootstrap_command=bootstrap_command,
            proxy_bearer=proxy_bearer,
            workspace_host=workspace_host,
            image_uri=image_uri,
        )

    return _build


def _islo_launcher_factory(
    *,
    image: str | None,
    env: list[str] | None,
    base_url: str | None,
    gateway_profile: str | None,
    snapshot_name: str | None,
    workdir: str | None,
    vcpus: int | None,
    memory_mb: int | None,
    disk_gb: int | None,
    idle_pause_after_s: int | None,
) -> Callable[[], SandboxHostLauncher]:
    """
    Build the launcher factory for the YAML ``provider: islo`` path.

    :param image: Registry image reference with omnigent pre-installed,
        e.g. ``"docker.io/me/omnigent-host:latest"``, or ``None`` to
        use the official prebaked host image (env-overridable; see
        :class:`omnigent.onboarding.sandboxes.islo.IsloSandboxLauncher`).
    :param env: Names of server-process environment variables injected
        into every sandbox, e.g. ``["OPENAI_API_KEY", "GIT_TOKEN"]``,
        or ``None`` to resolve from the launcher's env-var fallback /
        inject nothing.
    :param base_url: Optional Islo API base URL override.
    :param gateway_profile: Optional Islo gateway profile name.
    :param snapshot_name: Optional Islo snapshot name.
    :param workdir: Optional sandbox working directory.
    :param vcpus: Optional vCPU count.
    :param memory_mb: Optional memory allocation in MiB.
    :param disk_gb: Optional disk allocation in GiB.
    :param idle_pause_after_s: Idle seconds before Islo pauses the sandbox,
        or ``None`` to disable provider-managed idle pause.
    :returns: A factory producing parameterized Islo launchers.
    """

    def _build() -> SandboxHostLauncher:
        """Construct the Islo launcher."""
        from omnigent.onboarding.sandboxes.islo import IsloSandboxLauncher

        return IsloSandboxLauncher(
            image=image,
            env=env,
            base_url=base_url,
            gateway_profile=gateway_profile,
            snapshot_name=snapshot_name,
            workdir=workdir,
            vcpus=vcpus,
            memory_mb=memory_mb,
            disk_gb=disk_gb,
            idle_pause_after_s=idle_pause_after_s,
        )

    return _build


def _openshell_launcher_factory(
    *,
    image: str | None,
    env: list[str] | None,
    cluster: str | None,
    workspace: str | None,
    providers: list[str] | None,
    node_selector: dict[str, str] | None,
    runtime_class: str | None,
) -> Callable[[], SandboxHostLauncher]:
    """
    Build the launcher factory for the YAML ``provider: openshell`` path.

    :param image: Registry image reference with omnigent pre-installed,
        e.g. ``"docker.io/me/omnigent-host:latest"``, or ``None`` to use
        the official prebaked host image (env-overridable).
    :param env: Names of server-process environment variables injected
        into every sandbox, e.g. ``["OPENAI_API_KEY", "GIT_TOKEN"]``, or
        ``None`` to resolve from the launcher's env-var fallback.
    :param cluster: OpenShell gateway name to connect to, or ``None`` to
        use the active gateway (``$OPENSHELL_GATEWAY`` /
        ``~/.config/openshell/active_gateway``).
    :param workspace: OpenShell workspace for sandbox lifecycle, or
        ``None`` to resolve from ``$OMNIGENT_OPENSHELL_WORKSPACE``
        then ``"default"``.
    :param providers: OpenShell credential provider names attached to
        every created sandbox.
    :returns: A factory producing parameterized OpenShell launchers.
    """

    def _build() -> SandboxHostLauncher:
        """Construct the OpenShell launcher (lazy SDK import inside)."""
        from omnigent.onboarding.sandboxes.openshell import OpenShellSandboxLauncher

        return OpenShellSandboxLauncher(
            image=image,
            env=env,
            cluster=cluster,
            workspace=workspace,
            providers=providers,
            node_selector=node_selector,
            runtime_class=runtime_class,
        )

    return _build


def _microsandbox_launcher_factory(
    *,
    image: str | None,
    env: list[str] | None,
    cpus: int | None,
    memory_mib: int | None,
    idle_timeout_s: int | None,
    network: str | None,
    host_ports: list[int],
) -> Callable[[], SandboxHostLauncher]:
    """
    Build the launcher factory for the YAML ``provider: microsandbox`` path.

    :param image: Registry image reference with omnigent pre-installed, or
        ``None`` to use the official prebaked host image (env-overridable; see
        :mod:`omnigent.onboarding.sandboxes.microsandbox`).
    :param env: Names of server-process environment variables (harness LLM
        credentials, gateway URLs, ``GIT_TOKEN``) injected into every VM, or
        ``None`` to resolve from the launcher's env-var fallback / inject
        nothing.
    :param cpus: vCPUs per VM, or ``None`` for the launcher default (2).
    :param memory_mib: Memory per VM in MiB, or ``None`` for the launcher
        default (4096).
    :param idle_timeout_s: Idle-drain timeout in seconds (``0`` disables), or
        ``None`` for the launcher default (24h).
    :param network: Network mode (``host`` / ``public-only`` / ``all``), or
        ``None`` for the launcher default (``host``).
    :param host_ports: Guest-to-host TCP port allowlist for the ``host``
        network mode - see :func:`_resolve_microsandbox_host_ports`.
    :returns: A factory producing parameterized microsandbox launchers.
    """

    def _build() -> SandboxHostLauncher:
        """Construct the microsandbox launcher (lazy SDK import inside)."""
        from omnigent.onboarding.sandboxes.microsandbox import MicrosandboxSandboxLauncher

        return MicrosandboxSandboxLauncher(
            image=image,
            env=env,
            cpus=cpus,
            memory_mib=memory_mib,
            idle_timeout_s=idle_timeout_s,
            network=network,
            host_ports=host_ports,
        )

    return _build


def _parse_microsandbox_idle_timeout_s(raw: dict[str, object]) -> int | None:
    """
    Extract the microsandbox idle-drain timeout.

    Omitted keeps the launcher's default (24h). ``0`` disables idle draining
    entirely - VMs then run until explicitly terminated.

    :param raw: The raw ``sandbox`` mapping.
    :returns: The timeout in seconds, or ``None`` when omitted.
    :raises ValueError: When the value is not a non-negative integer.
    """
    section = _parse_provider_section(raw, "microsandbox")
    if section is None:
        return None
    value = section.get("idle_timeout_s")
    if value is None:
        return None
    if not isinstance(value, int) or isinstance(value, bool) or value < 0:
        raise ValueError(
            "server config 'sandbox.microsandbox.idle_timeout_s' must be a "
            "non-negative integer (0 disables idle draining)"
        )
    return value


def _resolve_microsandbox_host_ports(raw: dict[str, object], server_url: str) -> list[int]:
    """
    Resolve the guest-to-host TCP port allowlist for managed microsandbox VMs.

    Managed VMs run untrusted agent code on the SAME machine as the server,
    so their default ``host`` network mode is scoped to explicit ports rather
    than the whole host: the port of *server_url* when it targets the host
    gateway, plus any operator-listed ``sandbox.microsandbox.host_ports``
    (e.g. a local LLM gateway). Public server URLs need only public egress and
    do not implicitly expose the same port on the host machine.

    :param raw: The raw ``sandbox`` mapping.
    :param server_url: The validated ``sandbox.server_url`` value.
    :returns: De-duplicated host port list, containing the server port only
        when the URL targets ``host.microsandbox.internal``.
    :raises ValueError: When ``host_ports`` is present but not a list of
        integers in 1-65535, or the server URL carries no resolvable port.
    """
    from urllib.parse import urlsplit

    from omnigent.onboarding.sandboxes.microsandbox import HOST_GATEWAY_NAME

    split = urlsplit(server_url.strip())
    server_port = split.port
    if server_port is None:
        server_port = {"http": 80, "https": 443}.get(split.scheme or "")
    # `not` also rejects an explicit :0, which would otherwise pass through
    # as a nonsensical allow-rule.
    if not server_port:
        raise ValueError(
            "server config 'sandbox.server_url' must carry a resolvable "
            "non-zero port for the microsandbox provider (an explicit :port, "
            "or an http/https scheme)"
        )
    ports = [server_port] if (split.hostname or "").lower() == HOST_GATEWAY_NAME else []
    section = _parse_provider_section(raw, "microsandbox")
    extra = section.get("host_ports") if section is not None else None
    if extra is not None:
        if not isinstance(extra, list) or not all(
            isinstance(p, int) and not isinstance(p, bool) and 1 <= p <= 65535 for p in extra
        ):
            raise ValueError(
                "server config 'sandbox.microsandbox.host_ports' must be a "
                "list of TCP ports (1-65535), e.g. [8317]"
            )
        ports.extend(p for p in extra if p not in ports)
    return ports


def _parse_microsandbox_network(raw: dict[str, object]) -> str | None:
    """
    Extract and validate the microsandbox network mode.

    :param raw: The raw ``sandbox`` mapping.
    :returns: The validated mode, or ``None`` when omitted (launcher defaults
        to ``host``).
    :raises ValueError: When the value is not a recognized mode.
    """
    from omnigent.onboarding.sandboxes.microsandbox import NETWORK_MODES

    value = _parse_provider_string(raw, "microsandbox", "network")
    if value is not None and value not in NETWORK_MODES:
        raise ValueError(
            "server config 'sandbox.microsandbox.network' must be one of: "
            f"{', '.join(NETWORK_MODES)} (got {value!r})"
        )
    return value


def _lambda_microvm_launcher_factory(
    *,
    region: str | None,
    image_identifier: str | None,
    image_version: str | None,
    execution_role_arn: str | None,
    env: list[str] | None,
    egress_network_connectors: list[str] | None,
) -> Callable[[], SandboxHostLauncher]:
    """
    Build the launcher factory for the YAML ``provider: lambda_microvm`` path.

    :param region: AWS region MicroVMs run in, or ``None`` for the launcher's
        env-var fallback / ambient boto3 region.
    :param image_identifier: Prebuilt MicroVM image ARN the host was
        built into via ``create-microvm-image``, or ``None`` for the launcher's
        env-var fallback (required at launch).
    :param image_version: Specific MicroVM image version, or ``None`` for the
        account's latest.
    :param execution_role_arn: IAM role the running MicroVM assumes, or ``None``
        for the launcher's env-var fallback (required at launch).
    :param env: Names of server-process environment variables (harness LLM
        credentials, gateway URLs, ``GIT_TOKEN``) injected into every MicroVM,
        e.g. ``["ANTHROPIC_API_KEY", "GIT_TOKEN"]``, or ``None``.
    :param egress_network_connectors: VPC egress network-connector ARNs attached
        at ``run-microvm`` so the MicroVM reaches a private server / private
        resources over the customer VPC, or ``None`` for the launcher's env-var
        fallback / the account default (public internet egress).
    :returns: A factory producing parameterized Lambda MicroVM launchers.
    """

    def _build() -> SandboxHostLauncher:
        """Construct the Lambda MicroVM launcher (lazy boto3 import inside)."""
        from omnigent.onboarding.sandboxes.lambda_microvm import LambdaMicroVMSandboxLauncher

        return LambdaMicroVMSandboxLauncher(
            region=region,
            image_identifier=image_identifier,
            image_version=image_version,
            execution_role_arn=execution_role_arn,
            env=env,
            egress_network_connectors=egress_network_connectors,
        )

    return _build


def _parse_provider_section(raw: dict[str, object], provider: str) -> dict[str, object] | None:
    """
    Extract a provider-specific optional config block.

    :param raw: The raw ``sandbox`` mapping.
    :param provider: Provider block name, e.g. ``"islo"``.
    :returns: The provider mapping, or ``None`` when omitted.
    :raises ValueError: When the block is present but not a mapping.
    """
    section = raw.get(provider)
    if section is None:
        return None
    if not isinstance(section, dict):
        raise ValueError(f"server config 'sandbox.{provider}' must be a mapping")
    return section


def _parse_provider_image(raw: dict[str, object], provider: str) -> str | None:
    """
    Extract and validate a provider image from the raw ``sandbox`` dict.

    :param raw: The raw ``sandbox`` mapping.
    :param provider: Provider block name, e.g. ``"islo"``.
    :returns: The validated image reference, or ``None`` to use the
        official default.
    :raises ValueError: When the provider block or image value is
        malformed.
    """
    section = _parse_provider_section(raw, provider)
    if section is None:
        return None
    image = section.get("image")
    if image is None:
        return None
    if not isinstance(image, str) or not image.strip():
        raise ValueError(
            f"server config 'sandbox.{provider}.image' must be a registry image "
            "reference with omnigent pre-installed, e.g. "
            "'docker.io/me/omnigent-host:latest' (omit it to use the "
            "official image)"
        )
    return image.strip()


def _parse_provider_env(raw: dict[str, object], provider: str) -> list[str] | None:
    """
    Extract and validate provider env passthrough names.

    :param raw: The raw ``sandbox`` mapping.
    :param provider: Provider block name, e.g. ``"islo"``.
    :returns: Validated environment variable names, or ``None`` when
        not configured.
    :raises ValueError: When the provider block or env list is
        malformed.
    """
    section = _parse_provider_section(raw, provider)
    if section is None:
        return None
    env = section.get("env")
    if env is None:
        return None
    if not isinstance(env, list) or not all(
        isinstance(name, str) and name.strip() for name in env
    ):
        raise ValueError(
            f"server config 'sandbox.{provider}.env' must be a list of server "
            "environment variable NAMES to inject, e.g. ['OPENAI_API_KEY', "
            "'GIT_TOKEN']"
        )
    return [name.strip() for name in env]


def _parse_provider_string_list(
    raw: dict[str, object], provider: str, key: str
) -> list[str] | None:
    """Extract and validate an optional provider-name list."""
    section = _parse_provider_section(raw, provider)
    if section is None:
        return None
    value = section.get(key)
    if value is None:
        return None
    if not isinstance(value, list) or not all(
        isinstance(name, str) and name.strip() for name in value
    ):
        raise ValueError(
            f"server config 'sandbox.{provider}.{key}' must be a list of non-empty strings"
        )
    return [name.strip() for name in value]


def _parse_provider_string(raw: dict[str, object], provider: str, key: str) -> str | None:
    """
    Extract and validate an optional provider string field.

    :param raw: The raw ``sandbox`` mapping.
    :param provider: Provider block name, e.g. ``"islo"``.
    :param key: Field name under the provider block.
    :returns: The stripped string, or ``None`` when omitted.
    :raises ValueError: When the field is present but not a non-empty
        string.
    """
    section = _parse_provider_section(raw, provider)
    if section is None:
        return None
    value = section.get(key)
    if value is None:
        return None
    if not isinstance(value, str) or not value.strip():
        raise ValueError(f"server config 'sandbox.{provider}.{key}' must be a non-empty string")
    return value.strip()


def _parse_provider_positive_int(raw: dict[str, object], provider: str, key: str) -> int | None:
    """
    Extract and validate an optional positive integer provider field.

    :param raw: The raw ``sandbox`` mapping.
    :param provider: Provider block name, e.g. ``"islo"``.
    :param key: Field name under the provider block.
    :returns: The integer, or ``None`` when omitted.
    :raises ValueError: When the field is present but is not a positive
        integer.
    """
    section = _parse_provider_section(raw, provider)
    if section is None:
        return None
    value = section.get(key)
    if value is None:
        return None
    if not isinstance(value, int) or isinstance(value, bool) or value <= 0:
        raise ValueError(f"server config 'sandbox.{provider}.{key}' must be a positive integer")
    return value


def _parse_provider_nonnegative_int(raw: dict[str, object], provider: str, key: str) -> int | None:
    """Extract an optional non-negative integer provider field."""
    section = _parse_provider_section(raw, provider)
    if section is None:
        return None
    value = section.get(key)
    if value is None:
        return None
    if not isinstance(value, int) or isinstance(value, bool) or value < 0:
        raise ValueError(
            f"server config 'sandbox.{provider}.{key}' must be a non-negative integer"
        )
    return value


def _parse_provider_bool(raw: dict[str, object], provider: str, key: str) -> bool | None:
    """
    Extract and validate an optional boolean provider field.

    :param raw: The raw ``sandbox`` mapping.
    :param provider: Provider block name, e.g. ``"kubernetes"``.
    :param key: Field name under the provider block, e.g. ``"in_cluster"``.
    :returns: The boolean, or ``None`` when omitted.
    :raises ValueError: When the field is present but is not a real boolean (a
        YAML ``"true"`` string or an int are rejected — a silently-coerced flag
        would change the cluster-config source).
    """
    section = _parse_provider_section(raw, provider)
    if section is None:
        return None
    value = section.get(key)
    if value is None:
        return None
    if not isinstance(value, bool):
        raise ValueError(f"server config 'sandbox.{provider}.{key}' must be a boolean")
    return value


def _parse_provider_str_mapping(
    raw: dict[str, object], provider: str, key: str
) -> dict[str, str] | None:
    """
    Extract and validate an optional provider string→string mapping field.

    :param raw: The raw ``sandbox`` mapping.
    :param provider: Provider block name, e.g. ``"kubernetes"``.
    :param key: Field name under the provider block, e.g. ``"node_selector"``.
    :returns: The validated mapping, or ``None`` when omitted.
    :raises ValueError: When the field is present but not a mapping of non-empty
        string keys to non-empty string values.
    """
    section = _parse_provider_section(raw, provider)
    if section is None:
        return None
    value = section.get(key)
    if value is None:
        return None
    if not isinstance(value, dict) or not all(
        isinstance(k, str) and k.strip() and isinstance(v, str) and v.strip()
        for k, v in value.items()
    ):
        raise ValueError(
            f"server config 'sandbox.{provider}.{key}' must be a mapping of "
            "non-empty string keys to non-empty string values, e.g. "
            "{'name': 'value'}"
        )
    return {k.strip(): v.strip() for k, v in value.items()}


# RFC 1123 / Kubernetes identifier forms for parse-time validation of
# ``sandbox.kubernetes`` names (mirrored, fixed-by-spec, in the launcher for its
# env-var overrides — see omnigent.onboarding.sandboxes.kubernetes).
_DNS1123_LABEL_RE = re.compile(r"^[a-z0-9]([-a-z0-9]*[a-z0-9])?$")
_DNS1123_SUBDOMAIN_RE = re.compile(
    r"^[a-z0-9]([-a-z0-9]*[a-z0-9])?(\.[a-z0-9]([-a-z0-9]*[a-z0-9])?)*$"
)
_K8S_LABEL_SEGMENT_RE = re.compile(r"^[A-Za-z0-9]([-A-Za-z0-9_.]*[A-Za-z0-9])?$")
# Kubernetes resource quantity, e.g. "500m", "2", "1Gi", "1.5" — a number with
# an optional binary/decimal suffix.
_K8S_QUANTITY_RE = re.compile(r"^\d+(\.\d+)?([eE][-+]?\d+)?[a-zA-Z]{0,2}i?$")
# Container resource fields ``sandbox.kubernetes.resources`` may carry per tier.
# ``ephemeral-storage`` bounds the Pod's node-local disk (emptyDirs, container
# writable layers, logs): its request lets the scheduler spread sandboxes by
# disk and its limit makes the kubelet evict only the sandbox that exceeds it.
_KUBERNETES_RESOURCE_FIELDS: frozenset[str] = frozenset({"cpu", "memory", "ephemeral-storage"})
# Default ``sizeLimit`` of the writable-HOME emptyDir when
# ``sandbox.kubernetes.home_size_limit`` is absent. Mirrors
# ``_HOME_SIZE_LIMIT_DEFAULT`` in omnigent.onboarding.sandboxes.kubernetes
# (kept in step by a test); the launcher module is imported lazily so the
# server never pays for the kubernetes SDK at config-parse time.
KUBERNETES_HOME_SIZE_LIMIT_DEFAULT: str = "8Gi"


def _validate_dns1123_label(value: str | None, field: str) -> None:
    """Reject a ``sandbox.kubernetes.<field>`` that is not a DNS-1123 label."""
    if value is None:
        return
    if len(value) > 63 or not _DNS1123_LABEL_RE.fullmatch(value):
        raise ValueError(
            f"server config 'sandbox.kubernetes.{field}' is not a valid "
            f"Kubernetes name (RFC 1123 DNS label, max 63 chars): {value!r}"
        )


def _validate_dns1123_subdomain(
    value: str | None, field: str, *, provider: str = "kubernetes"
) -> None:
    """Reject a provider resource name that is not a DNS-1123 subdomain."""
    if value is None:
        return
    if len(value) > 253 or not _DNS1123_SUBDOMAIN_RE.fullmatch(value):
        raise ValueError(
            f"server config 'sandbox.{provider}.{field}' is not a valid "
            f"Kubernetes name (RFC 1123 DNS subdomain): {value!r}"
        )


def _validate_label_key(key: str) -> bool:
    """Return whether *key* is a valid Kubernetes label key (optional prefix)."""
    prefix, slash, name = key.rpartition("/")
    if slash and (not prefix or len(prefix) > 253 or not _DNS1123_SUBDOMAIN_RE.match(prefix)):
        return False
    return bool(name) and len(name) <= 63 and bool(_K8S_LABEL_SEGMENT_RE.match(name))


def _validate_kubernetes_identifiers(
    namespace: str | None,
    secret_name: str | None,
    service_account: str | None,
    node_selector: dict[str, str] | None,
    runtime_class: str | None,
) -> None:
    """
    Validate the YAML ``sandbox.kubernetes`` identifiers at parse time.

    :raises ValueError: When a name is not an RFC 1123 DNS subdomain/label or a
        node-selector entry is not a valid Kubernetes label key/value.
    """
    _validate_dns1123_label(namespace, "namespace")
    _validate_dns1123_subdomain(secret_name, "secret_name")
    _validate_dns1123_subdomain(service_account, "service_account")
    _validate_dns1123_subdomain(runtime_class, "runtime_class")
    for key, value in (node_selector or {}).items():
        if not _validate_label_key(key):
            raise ValueError(
                f"server config 'sandbox.kubernetes.node_selector' has an "
                f"invalid label key: {key!r}"
            )
        if value and (len(value) > 63 or not _K8S_LABEL_SEGMENT_RE.match(value)):
            raise ValueError(
                f"server config 'sandbox.kubernetes.node_selector[{key}]' has "
                f"an invalid label value: {value!r}"
            )


# Kubernetes Toleration ``operator`` / ``effect`` enums for parse-time
# validation of ``sandbox.kubernetes.tolerations`` entries.
_K8S_TOLERATION_OPERATORS: frozenset[str] = frozenset({"Exists", "Equal"})
_K8S_TOLERATION_EFFECTS: frozenset[str] = frozenset(
    {"NoSchedule", "PreferNoSchedule", "NoExecute"}
)


def _parse_kubernetes_tolerations(raw: dict[str, object]) -> list[dict[str, object]] | None:
    """
    Extract and validate the optional ``sandbox.kubernetes.tolerations`` list.

    Each entry is a Kubernetes Toleration — ``{key?, operator?, value?,
    effect?, tolerationSeconds?}`` — added to every runner Pod's
    ``spec.tolerations`` verbatim. Lets an operator dedicate a tainted
    NodePool to sandbox Pods (pair with ``node_selector`` to also pin them
    there — a toleration alone only permits scheduling, it does not attract
    it). Validated at parse time so a malformed entry fails server startup
    instead of the first managed launch.

    :param raw: The raw ``sandbox`` mapping.
    :returns: Normalized entries, or ``None`` when omitted or empty.
    :raises ValueError: When the list or any entry has the wrong shape, or
        combines fields Kubernetes itself would reject (an ``Exists``
        operator with a ``value``, an empty ``key`` with an operator other
        than ``Exists``, or a ``tolerationSeconds`` without ``effect:
        NoExecute``).
    """
    section = _parse_provider_section(raw, "kubernetes")
    if section is None:
        return None
    value = section.get("tolerations")
    if value is None:
        return None
    if not isinstance(value, list):
        raise ValueError(
            "server config 'sandbox.kubernetes.tolerations' must be a list of "
            "{key?, operator?, value?, effect?, tolerationSeconds?} entries"
        )
    normalized: list[dict[str, object]] = []
    for i, entry in enumerate(value):
        path_prefix = f"sandbox.kubernetes.tolerations[{i}]"
        if not isinstance(entry, dict):
            raise ValueError(f"server config '{path_prefix}' must be a mapping")
        _reject_unknown_keys(
            entry, {"key", "operator", "value", "effect", "tolerationSeconds"}, path_prefix
        )
        key = entry.get("key")
        if key is not None and (not isinstance(key, str) or not key.strip()):
            raise ValueError(f"server config '{path_prefix}.key' must be a non-empty string")
        if key is not None and not _validate_label_key(key.strip()):
            raise ValueError(
                f"server config '{path_prefix}.key' is not a valid Kubernetes label key: {key!r}"
            )
        operator = entry.get("operator", "Equal")
        if not isinstance(operator, str) or operator not in _K8S_TOLERATION_OPERATORS:
            raise ValueError(
                f"server config '{path_prefix}.operator' must be one of: "
                f"{', '.join(sorted(_K8S_TOLERATION_OPERATORS))} (got {operator!r})"
            )
        if key is None and operator != "Exists":
            raise ValueError(
                f"server config '{path_prefix}' omits 'key' but sets operator "
                f"{operator!r} — an empty key only pairs with 'Exists' "
                "(Kubernetes' 'tolerate everything' form)"
            )
        entry_value = entry.get("value")
        if entry_value is not None and not isinstance(entry_value, str):
            raise ValueError(f"server config '{path_prefix}.value' must be a string")
        if entry_value and (len(entry_value) > 63 or not _K8S_LABEL_SEGMENT_RE.match(entry_value)):
            raise ValueError(
                f"server config '{path_prefix}.value' is not a valid Kubernetes "
                f"label value: {entry_value!r}"
            )
        if operator == "Exists" and entry_value:
            raise ValueError(
                f"server config '{path_prefix}.value' is not allowed with operator 'Exists'"
            )
        effect = entry.get("effect")
        if effect is not None and (
            not isinstance(effect, str) or effect not in _K8S_TOLERATION_EFFECTS
        ):
            raise ValueError(
                f"server config '{path_prefix}.effect' must be one of: "
                f"{', '.join(sorted(_K8S_TOLERATION_EFFECTS))} (got {effect!r})"
            )
        toleration_seconds = entry.get("tolerationSeconds")
        if toleration_seconds is not None:
            if not isinstance(toleration_seconds, int) or isinstance(toleration_seconds, bool):
                raise ValueError(
                    f"server config '{path_prefix}.tolerationSeconds' must be an integer"
                )
            if effect != "NoExecute":
                raise ValueError(
                    f"server config '{path_prefix}.tolerationSeconds' only applies "
                    "with effect 'NoExecute'"
                )
        normalized_entry: dict[str, object] = {"operator": operator}
        if key is not None:
            normalized_entry["key"] = key.strip()
        if entry_value:
            normalized_entry["value"] = entry_value
        if effect is not None:
            normalized_entry["effect"] = effect
        if toleration_seconds is not None:
            normalized_entry["tolerationSeconds"] = toleration_seconds
        normalized.append(normalized_entry)
    return normalized or None


def _parse_kubernetes_resources(raw: dict[str, object]) -> dict[str, object] | None:
    """
    Extract and validate the optional ``sandbox.kubernetes.resources`` block.

    Shape: ``{requests?: {cpu?, memory?, ephemeral-storage?}, limits?: {cpu?,
    memory?, ephemeral-storage?}}`` — every level optional, each field a
    non-empty Kubernetes quantity string. Validated at parse time so an
    operator typo fails server startup instead of the first managed launch; an
    omitted ``cpu`` / ``memory`` keeps the launcher default, an omitted
    ``ephemeral-storage`` stays unset (a namespace ``LimitRange`` may default
    it).

    :param raw: The raw ``sandbox`` mapping.
    :returns: The validated resources block, or ``None`` when omitted.
    :raises ValueError: When the block or any field has the wrong shape.
    """
    section = _parse_provider_section(raw, "kubernetes")
    if section is None:
        return None
    value = section.get("resources")
    if value is None:
        return None
    if not isinstance(value, dict):
        raise ValueError(
            "server config 'sandbox.kubernetes.resources' must be a mapping with "
            "optional 'requests' / 'limits' blocks"
        )
    normalized: dict[str, object] = {}
    for tier, tier_value in value.items():
        if tier not in ("requests", "limits"):
            raise ValueError(
                f"server config 'sandbox.kubernetes.resources' has an unknown key "
                f"{tier!r} (expected 'requests' or 'limits')"
            )
        if not isinstance(tier_value, dict):
            raise ValueError(
                f"server config 'sandbox.kubernetes.resources.{tier}' must be a "
                "mapping of 'cpu' / 'memory' / 'ephemeral-storage' to quantity strings"
            )
        norm_tier: dict[str, str] = {}
        for field, field_value in tier_value.items():
            if field not in _KUBERNETES_RESOURCE_FIELDS:
                raise ValueError(
                    f"server config 'sandbox.kubernetes.resources.{tier}' has an "
                    f"unknown key {field!r} (expected 'cpu', 'memory' or "
                    "'ephemeral-storage')"
                )
            if not isinstance(field_value, str) or not field_value.strip():
                raise ValueError(
                    f"server config 'sandbox.kubernetes.resources.{tier}.{field}' "
                    "must be a non-empty quantity string, e.g. '500m' or '2Gi'"
                )
            quantity = field_value.strip()
            if not _K8S_QUANTITY_RE.match(quantity):
                raise ValueError(
                    f"server config 'sandbox.kubernetes.resources.{tier}.{field}' "
                    f"is not a valid Kubernetes quantity: {field_value!r} "
                    "(e.g. '500m', '2', '1Gi')"
                )
            norm_tier[field] = quantity
        normalized[tier] = norm_tier
    return normalized


def _parse_kubernetes_home_size_limit(raw: dict[str, object]) -> str | None:
    """
    Extract and validate the optional ``sandbox.kubernetes.home_size_limit``.

    The ``sizeLimit`` of the writable-HOME emptyDir every runner Pod mounts.
    Three states, distinguished at parse time so the launcher receives a
    resolved value:

    - key absent → :data:`KUBERNETES_HOME_SIZE_LIMIT_DEFAULT`, so a stock
      deployment is bounded without any config;
    - explicit ``null`` → ``None``, an unbounded emptyDir (the pre-limit
      behaviour, for operators whose nodes have ample nodefs);
    - a Kubernetes quantity string (``"8Gi"``, ``"20Gi"``) → that limit.

    :param raw: The raw ``sandbox`` mapping.
    :returns: The size limit, or ``None`` for unbounded.
    :raises ValueError: When the field is present but not a quantity string.
    """
    section = _parse_provider_section(raw, "kubernetes")
    if section is None or "home_size_limit" not in section:
        return KUBERNETES_HOME_SIZE_LIMIT_DEFAULT
    value = section["home_size_limit"]
    if value is None:
        return None
    if not isinstance(value, str) or not value.strip():
        raise ValueError(
            "server config 'sandbox.kubernetes.home_size_limit' must be a Kubernetes "
            "quantity string (e.g. '8Gi') or null for an unbounded HOME emptyDir"
        )
    quantity = value.strip()
    if not _K8S_QUANTITY_RE.match(quantity):
        raise ValueError(
            "server config 'sandbox.kubernetes.home_size_limit' is not a valid "
            f"Kubernetes quantity: {value!r} (e.g. '8Gi', '20Gi')"
        )
    return quantity


# Path prefixes a pvc_mounts mount_path may not overlap — neither sitting at
# or under one, nor mounting over one from an ancestor (a PVC at /home would
# shadow the /home/omnigent mountpoint): the runner's writable-HOME emptyDir
# (mirrors the launcher's _HOME_DIR — pinned by test), Kubernetes Secret
# projections, the image's OS / scratch directories, and /opt (the host
# image's omnigent venv lives at /opt/venv).
_KUBERNETES_RESERVED_MOUNT_PREFIXES: tuple[str, ...] = (
    "/home/omnigent",
    # Secret projections live under /var/run/secrets; the Debian-based host
    # image symlinks /var/run -> /run and /var/lock -> /run/lock, so every
    # spelling is reserved in full to keep the lexical check consistent
    # across the aliases.
    "/var/run",
    "/var/lock",
    "/run",
    "/tmp",
    "/etc",
    "/usr",
    "/bin",
    "/sbin",
    "/lib",
    "/lib64",
    "/opt",
    "/proc",
    "/sys",
    "/dev",
)


def _parse_kubernetes_pvc_mounts(raw: dict[str, object]) -> list[dict[str, object]] | None:
    """
    Extract and validate the optional ``sandbox.kubernetes.pvc_mounts`` list.

    Each entry references a PersistentVolumeClaim the operator pre-created in
    the runner namespace: ``{claim_name, mount_path, read_only?}`` with
    ``read_only`` defaulting to ``True``. Validated at parse time so an
    operator typo fails server startup instead of the first managed launch.

    :param raw: The raw ``sandbox`` mapping.
    :returns: Normalized entries, or ``None`` when omitted or empty.
    :raises ValueError: When the list or any entry has the wrong shape, a name
        or path is malformed, a path is reserved, or paths collide.
    """
    section = _parse_provider_section(raw, "kubernetes")
    if section is None:
        return None
    value = section.get("pvc_mounts")
    if value is None:
        return None
    if not isinstance(value, list):
        raise ValueError(
            "server config 'sandbox.kubernetes.pvc_mounts' must be a list of "
            "{claim_name, mount_path, read_only?} entries"
        )
    normalized: list[dict[str, object]] = []
    for i, entry in enumerate(value):
        path_prefix = f"sandbox.kubernetes.pvc_mounts[{i}]"
        if not isinstance(entry, dict):
            raise ValueError(f"server config '{path_prefix}' must be a mapping")
        _reject_unknown_keys(entry, {"claim_name", "mount_path", "read_only"}, path_prefix)
        claim = entry.get("claim_name")
        if not isinstance(claim, str) or not claim.strip():
            raise ValueError(
                f"server config '{path_prefix}.claim_name' must name a "
                "PersistentVolumeClaim pre-created in the runner namespace"
            )
        claim = claim.strip()
        _validate_dns1123_subdomain(claim, f"pvc_mounts[{i}].claim_name")
        mount = entry.get("mount_path")
        if not isinstance(mount, str) or not mount.startswith("/"):
            raise ValueError(
                f"server config '{path_prefix}.mount_path' must be an absolute "
                "in-Pod path, e.g. '/mnt/datasets'"
            )
        # normpath preserves exactly two leading slashes (POSIX), but the
        # kernel collapses them at mount time — reject them explicitly so
        # '//home/omnigent' cannot slip past the reserved-prefix check.
        if mount.startswith("//") or mount != posixpath.normpath(mount):
            raise ValueError(
                f"server config '{path_prefix}.mount_path' must be a normalized "
                f"path (no '..', '.', doubled or trailing slashes): {mount!r}"
            )
        if mount == "/" or any(
            mount == p or mount.startswith(p + "/") or p.startswith(mount + "/")
            for p in _KUBERNETES_RESERVED_MOUNT_PREFIXES
        ):
            raise ValueError(
                f"server config '{path_prefix}.mount_path' overlaps a reserved "
                f"path: {mount!r} (the runner's HOME, Secret projections, and OS "
                "directories cannot be shadowed or mounted over)"
            )
        read_only = entry.get("read_only", True)
        if not isinstance(read_only, bool):
            raise ValueError(f"server config '{path_prefix}.read_only' must be a boolean")
        normalized.append({"claim_name": claim, "mount_path": mount, "read_only": read_only})
    for a, b in itertools.combinations(normalized, 2):
        pa, pb = str(a["mount_path"]), str(b["mount_path"])
        if pa == pb:
            raise ValueError(
                f"server config 'sandbox.kubernetes.pvc_mounts' has a duplicate mount_path: {pa!r}"
            )
        low, high = sorted((pa, pb), key=len)
        if high.startswith(low + "/"):
            raise ValueError(
                "server config 'sandbox.kubernetes.pvc_mounts' has nested "
                f"mount_paths: {low!r} contains {high!r}"
            )
    return normalized or None


def _parse_kubernetes_secret_mounts(raw: dict[str, object]) -> list[dict[str, object]] | None:
    """
    Extract and validate the optional ``sandbox.kubernetes.secret_mounts`` list.

    Each entry references a Kubernetes Secret the operator pre-created in the
    runner namespace and projects it as a **file volume** on the host
    container: ``{secret_name, mount_path}``. A Secret volume is refreshed in
    place by the kubelet, so a long-lived runner picks up a rotated credential
    without a restart — unlike ``envFrom``, frozen at container start. Refresh
    is eventually consistent (kubelet sync, up to ~1 min), so the consumer
    must re-read the file each use. Secret volumes are read-only, so there is
    no ``read_only`` knob. Validated at parse time so an operator typo fails
    server startup, not the first launch.

    :param raw: The raw ``sandbox`` mapping.
    :returns: Normalized entries, or ``None`` when omitted or empty.
    :raises ValueError: When the list or any entry has the wrong shape, a name
        or path is malformed, a path is reserved, or paths collide.
    """
    section = _parse_provider_section(raw, "kubernetes")
    if section is None:
        return None
    value = section.get("secret_mounts")
    if value is None:
        return None
    if not isinstance(value, list):
        raise ValueError(
            "server config 'sandbox.kubernetes.secret_mounts' must be a list of "
            "{secret_name, mount_path} entries"
        )
    normalized: list[dict[str, object]] = []
    for i, entry in enumerate(value):
        path_prefix = f"sandbox.kubernetes.secret_mounts[{i}]"
        if not isinstance(entry, dict):
            raise ValueError(f"server config '{path_prefix}' must be a mapping")
        _reject_unknown_keys(entry, {"secret_name", "mount_path"}, path_prefix)
        secret = entry.get("secret_name")
        if not isinstance(secret, str) or not secret.strip():
            raise ValueError(
                f"server config '{path_prefix}.secret_name' must name a "
                "Secret pre-created in the runner namespace"
            )
        secret = secret.strip()
        _validate_dns1123_subdomain(secret, f"secret_mounts[{i}].secret_name")
        mount = entry.get("mount_path")
        if not isinstance(mount, str) or not mount.startswith("/"):
            raise ValueError(
                f"server config '{path_prefix}.mount_path' must be an absolute "
                "in-Pod path, e.g. '/mnt/secrets/git'"
            )
        # normpath preserves exactly two leading slashes (POSIX), but the
        # kernel collapses them at mount time — reject them explicitly so
        # '//home/omnigent' cannot slip past the reserved-prefix check.
        if mount.startswith("//") or mount != posixpath.normpath(mount):
            raise ValueError(
                f"server config '{path_prefix}.mount_path' must be a normalized "
                f"path (no '..', '.', doubled or trailing slashes): {mount!r}"
            )
        if mount == "/" or any(
            mount == p or mount.startswith(p + "/") or p.startswith(mount + "/")
            for p in _KUBERNETES_RESERVED_MOUNT_PREFIXES
        ):
            raise ValueError(
                f"server config '{path_prefix}.mount_path' overlaps a reserved "
                f"path: {mount!r} (the runner's HOME, Secret projections, and OS "
                "directories cannot be shadowed or mounted over)"
            )
        normalized.append({"secret_name": secret, "mount_path": mount})
    for a, b in itertools.combinations(normalized, 2):
        pa, pb = str(a["mount_path"]), str(b["mount_path"])
        if pa == pb:
            raise ValueError(
                "server config 'sandbox.kubernetes.secret_mounts' has a "
                f"duplicate mount_path: {pa!r}"
            )
        low, high = sorted((pa, pb), key=len)
        if high.startswith(low + "/"):
            raise ValueError(
                "server config 'sandbox.kubernetes.secret_mounts' has nested "
                f"mount_paths: {low!r} contains {high!r}"
            )
    return normalized or None


def _reject_overlapping_kubernetes_mounts(
    pvc_mounts: list[dict[str, object]] | None,
    secret_mounts: list[dict[str, object]] | None,
) -> None:
    """
    Reject a ``pvc_mounts`` path that duplicates or nests with a ``secret_mounts`` path.

    Each list is already de-conflicted internally by its own parser; this
    catches a collision *across* the two mount types (e.g. a PVC at ``/mnt/x``
    and a Secret at ``/mnt/x/token``), which would otherwise produce nested
    volume mounts on the host container.

    :param pvc_mounts: Normalized PVC mounts, or ``None``.
    :param secret_mounts: Normalized Secret mounts, or ``None``.
    :raises ValueError: When a PVC and a Secret mount_path are equal or nested.
    """
    if not pvc_mounts or not secret_mounts:
        return
    for pvc in pvc_mounts:
        pa = str(pvc["mount_path"])
        for secret in secret_mounts:
            sb = str(secret["mount_path"])
            if pa == sb:
                raise ValueError(
                    "server config 'sandbox.kubernetes' uses the same mount_path "
                    f"for a PVC and a Secret: {pa!r}"
                )
            low, high = sorted((pa, sb), key=len)
            if high.startswith(low + "/"):
                raise ValueError(
                    "server config 'sandbox.kubernetes' has nested pvc_mounts / "
                    f"secret_mounts paths: {low!r} contains {high!r}"
                )


def _parse_agent_sandbox_warm_pool(raw: dict[str, object]) -> str | None:
    """Validate the optional native warm-pool selection for agent-sandbox."""
    if "agent_sandbox" in raw and raw.get("provider") != "agent_sandbox":
        raise ValueError("server config 'sandbox.agent_sandbox' requires provider: agent_sandbox")
    section = _parse_provider_section(raw, "agent_sandbox")
    if section is None:
        return None
    _reject_unknown_keys(section, {"warm_pool"}, "sandbox.agent_sandbox")
    name = _parse_provider_string(raw, "agent_sandbox", "warm_pool")
    _validate_dns1123_subdomain(name, "warm_pool", provider="agent_sandbox")
    return name


def _kubernetes_launcher_factory(
    *,
    agent_sandbox: bool = False,
    warm_pool: str | None = None,
    image: str | None,
    env: list[str] | None,
    namespace: str | None,
    secret_name: str | None,
    service_account: str | None,
    node_selector: dict[str, str] | None,
    tolerations: list[dict[str, object]] | None,
    kubeconfig: str | None,
    in_cluster: bool | None,
    resources: dict[str, object] | None,
    pvc_mounts: list[dict[str, object]] | None,
    secret_mounts: list[dict[str, object]] | None,
    pod_ready_timeout_s: int | None,
    runtime_class: str | None,
    home_size_limit: str | None,
) -> Callable[[], SandboxHostLauncher]:
    """
    Build the launcher factory for the YAML ``provider: kubernetes`` path.

    :param agent_sandbox: Launch each Pod inside an agent-sandbox ``Sandbox``
        custom resource (``provider: agent_sandbox``) rather than a ``Job``,
        which makes the sandbox reclaim itself once no runner keeps it alive.
    :param warm_pool: Operator-owned ``SandboxWarmPool`` name for new
        agent-sandbox allocations, or ``None`` for direct Sandbox creation.
    :param image: Registry image with omnigent pre-installed, or ``None`` for
        the official prebaked host image (env-overridable).
    :param env: Names of server-process environment variables injected into
        every Pod as literal ``env``, or ``None``. Prefer *secret_name* for
        credentials.
    :param namespace: Namespace to create Pods in, or ``None`` for the default.
    :param secret_name: Pre-created Secret projected into every Pod via
        ``envFrom`` (harness credentials), or ``None``.
    :param service_account: ServiceAccount the Pods run as, or ``None``.
    :param node_selector: Extra node selector labels merged with a default
        ``kubernetes.io/arch: amd64`` (an entry for that key overrides it),
        or ``None``.
    :param tolerations: Normalized Toleration entries added to every runner
        Pod's ``spec.tolerations`` verbatim, or ``None``. Permits scheduling
        onto a tainted NodePool; pair with *node_selector* to also pin the
        Pod there.
    :param kubeconfig: Explicit kubeconfig path for the out-of-cluster fallback,
        or ``None``.
    :param in_cluster: Force the cluster-config source, or ``None`` to try
        in-cluster then fall back to kubeconfig.
    :param resources: Validated ``resources`` block, or ``None`` for defaults.
    :param pvc_mounts: Normalized PVC mount entries added to every runner Pod,
        or ``None``.
    :param secret_mounts: Normalized Secret file-mount entries added to every
        runner Pod (rotation-friendly credential volumes), or ``None``.
    :param pod_ready_timeout_s: Pod-start wait budget in seconds, or ``None``
        for the launcher's built-in default.
    :param runtime_class: ``RuntimeClass`` name every runner Pod is scheduled
        under as ``spec.runtimeClassName`` (e.g. ``kata`` for micro-VM
        isolation), or ``None`` for the cluster's default runtime.
    :param home_size_limit: Resolved ``sizeLimit`` for every runner Pod's
        writable-HOME emptyDir, or ``None`` for an unbounded emptyDir.
    :returns: A factory producing parameterized Kubernetes launchers.
    :raises ValueError: When a name or node-selector label is malformed.
    """
    _validate_kubernetes_identifiers(
        namespace, secret_name, service_account, node_selector, runtime_class
    )

    def _build() -> SandboxHostLauncher:
        """Construct the Kubernetes launcher (lazy SDK import inside)."""
        from omnigent.onboarding.sandboxes.kubernetes import KubernetesSandboxLauncher

        launcher_cls: Callable[..., SandboxHostLauncher] = KubernetesSandboxLauncher
        if agent_sandbox:
            from omnigent.onboarding.sandboxes.agent_sandbox_warm_pool import (
                AgentSandboxWarmPoolLauncher,
            )

            launcher_cls = partial(AgentSandboxWarmPoolLauncher, warm_pool=warm_pool)
        return launcher_cls(
            image=image,
            env=env,
            namespace=namespace,
            secret_name=secret_name,
            service_account=service_account,
            node_selector=node_selector,
            tolerations=tolerations,
            kubeconfig=kubeconfig,
            in_cluster=in_cluster,
            resources=resources,
            pvc_mounts=pvc_mounts,
            secret_mounts=secret_mounts,
            pod_ready_timeout_s=pod_ready_timeout_s,
            runtime_class=runtime_class,
            home_size_limit=home_size_limit,
        )

    return _build


def _select_provider_config(
    deployment: ManagedSandboxDeployment,
    provider: str | None,
) -> ManagedSandboxConfig:
    """
    Narrow a deployment to the one provider config a launch runs on.

    :param deployment: The deployment's offered providers.
    :param provider: Requested provider short name, or ``None`` for the
        deployment default.
    :returns: The single-provider config to launch with.
    :raises HTTPException: 400 when *provider* is not configured.
    """
    selected = deployment.for_provider(provider)
    if selected is None:
        offered = ", ".join(deployment.launchable_providers()) or "none"
        raise HTTPException(
            status_code=400,
            detail=(
                f"sandbox provider '{provider}' is not configured on this "
                f"server — available: {offered}"
            ),
        )
    return selected


def build_owner_launcher(
    entry: ManagedSandboxConfig,
    deployment: ManagedSandboxDeployment | None,
    owner: str,
) -> SandboxHostLauncher:
    """
    Build *entry*'s launcher, bound to *owner* and, when it needs one, to
    *owner*'s credential.

    The single place a managed-host path turns a provider config into a
    launcher. The launcher is told its owner first (``bind_owner``). A launcher
    that acts as the host's owner (its ``owner_credential_provider`` names a
    connection provider, e.g. ``"databricks"``) is bound to the deployment's
    resolver for that provider, curried with *owner*. With no resolver (the
    server has no connect flow for that provider) the launcher stays unbound
    and refuses at first use with
    :class:`~omnigent.onboarding.sandboxes.base.OwnerCredentialMissingError` —
    there is never a fallback to a shared server identity.

    :param entry: The provider config to build from.
    :param deployment: The deployment whose ``owner_credentials`` to bind
        from, or ``None``.
    :param owner: The host owner (the session creator), e.g.
        ``"alice@example.com"``.
    :returns: A ready launcher.
    """
    launcher = entry.launcher_factory()
    # getattr: embedding deployments may inject duck-typed launchers.
    bind_owner = getattr(launcher, "bind_owner", None)
    if bind_owner is not None:
        bind_owner(owner)
    needed = getattr(launcher, "owner_credential_provider", None)
    if needed is not None and deployment is not None:
        resolver = deployment.owner_credentials.get(needed)
        if resolver is not None:
            launcher.bind_owner_credential(partial(resolver, owner))
    return launcher


class SandboxStageObserver(Protocol):
    """
    Progress observer for a managed-sandbox launch, e.g. one that publishes
    each stage to the session's event stream.
    """

    def __call__(self, stage: str, details: str | None = None) -> None:
        """
        Report the stage a launch just entered.

        :param stage: The stage just entered, e.g. ``"cloning"``.
        :param details: What the user needs to do when *stage* is
            ``"action_required"``, e.g. ``"Sign in on your laptop."``. ``None``
            otherwise. Once the user has acted, report another stage, or the
            web UI keeps showing the warning.
        """


async def _select_launch_profile(
    launcher: SandboxHostLauncher,
    entry: ManagedSandboxConfig,
    owner: str,
    *,
    sandbox_id: str | None = None,
    host_id: str | None = None,
) -> None:
    from omnigent.server.provider_sandbox_profiles import select_provider_profile

    snapshot = entry.profile_selection
    if snapshot is not None:
        if snapshot.get("user_id") != owner:
            raise HTTPException(
                status_code=403, detail="Sandbox profile execution identity mismatch"
            )
        await run_launcher_call(select_provider_profile, launcher, snapshot, sandbox_id=sandbox_id)
    elif getattr(launcher, "manages_profiles", False) and not (
        host_id is not None and entry.unprofiled_host_id == host_id
    ):
        raise HTTPException(status_code=422, detail="Choose a sandbox profile for this provider")


# Bounds a provider recovery-hint read; its worker thread cannot be stopped.
PROVIDER_RECOVERY_HINT_TIMEOUT_S = 1.0


async def read_provider_recovery_hint(hint: Callable[[], str | None] | None) -> str | None:
    """Read a launch's provider recovery guidance off the event loop.

    :param hint: The launch's bound :attr:`ManagedLaunch.host_online_failure_hint`.
    :returns: The guidance, or ``None`` when it is absent, empty, failing, or
        slower than :data:`PROVIDER_RECOVERY_HINT_TIMEOUT_S`.
    """
    if hint is None:
        return None
    try:
        async with asyncio.timeout(PROVIDER_RECOVERY_HINT_TIMEOUT_S):
            return await run_launcher_call(hint) or None
    except Exception:
        _logger.warning("Could not read the provider recovery hint", exc_info=True)
        return None


@contextmanager
def _provider_recovery_hint(
    launch_state: ManagedLaunch | None, launcher: SandboxHostLauncher, sandbox_id: str
) -> Iterator[None]:
    """Keep provider guidance available only while its host is registering."""
    if launch_state is not None:
        launch_state.host_online_failure_hint = partial(
            launcher.host_online_failure_hint, sandbox_id
        )
    try:
        yield
    finally:
        if launch_state is not None:
            launch_state.host_online_failure_hint = None


async def launch_managed_host(
    *,
    config: ManagedSandboxDeployment,
    owner: str,
    host_store: HostStore,
    repos: Sequence[RepoWorkspace] = (),
    provider: str | None = None,
    agent_name: str | None = None,
    on_stage: SandboxStageObserver | None = None,
    host_id: str | None = None,
    launch_state: ManagedLaunch | None = None,
) -> ManagedHostLaunch:
    """
    Provision a sandbox, start a host in it, and wait until it registers.

    Sequence: provision sandbox → pre-register the host row with its
    launch-token digest (so the credential resolves by the time the
    host dials the tunnel) → clone the requested repositories → start
    ``omnigent host`` inside the sandbox with the token + identity in its
    environment → poll the hosts table until the host is online. Any
    failure after provisioning terminates the sandbox and deletes the
    host row (which revokes the token) before re-raising.

    :param config: The deployment's offered providers (YAML-parsed or
        wrapped around a directly-constructed embedding config).
    :param owner: User the managed host acts for — the session
        creator, e.g. ``"alice@example.com"`` (or the reserved local
        user on single-user servers).
    :param host_store: Persistent host registrations — receives the
        pre-registered host row and is polled for the sandbox host
        coming online.
    :param repos: Parsed repository-URL workspaces to clone into the
        sandbox (empty for an empty workspace). One repo becomes the
        session's working directory; several are cloned as siblings and
        the working directory is the parent that holds them. Private
        repositories authenticate via the host image's git credential
        helper when the sandbox env carries ``GIT_TOKEN`` (injected
        through Modal secrets — see deploy/modal/README.md "Git
        credentials").
    :param provider: Which configured provider to launch on, e.g.
        ``"modal"``. ``None`` takes the deployment's default (first)
        provider — what a request that names none gets.
    :param agent_name: Server-resolved built-in agent name the session runs,
        stamped as the runner Pod's ``omnigent.ai/agent`` classifier by
        providers that declare ``classifies_runner_by_agent`` (Kubernetes),
        or ``None`` to leave it unstamped.
    :param on_stage: Progress observer invoked as the launch pipeline
        advances, with the stage just entered: ``"cloning"`` (when
        *repo* is set) then ``"starting"``. A deployment's own launch
        code may also report ``"action_required"``, with *details* saying
        what the user needs to do. May be called from a worker thread
        (the sandbox exec steps run via ``asyncio.to_thread``), so it
        must be thread-safe. ``None`` disables progress reporting.
    :param host_id: Id to register the host under — a create's
        ``host_id`` — or ``None`` to mint one. A requested id also makes the
        host route by it (see :func:`host_slice_key_enabled`).
    :param launch_state: In-flight state for callers with an independent
        registration deadline. Retains provider recovery guidance while launching.
    :returns: The registered host id + in-sandbox workspace path
        (the cloned repository directory when *repo* is set).
    :raises HTTPException: 400 when *provider* is not configured or the
        selected provider lacks managed-launch support; 502 when
        provisioning, cloning, host startup, or registration fails.
    """
    entry = _select_provider_config(config, provider)
    launcher = build_owner_launcher(entry, config, owner)
    await _select_launch_profile(launcher, entry, owner)
    repos = _apply_git_clone_options(launcher, repos, entry.git_clone)
    slice_key_enabled = host_id is not None
    host_id = host_id or uuid.uuid4().hex
    host_name = managed_host_name(host_id)
    try:
        await run_launcher_call(launcher.prepare_for_launch, agent_name=agent_name)
        await run_launcher_call(launcher.prepare)
        sandbox_id = await run_launcher_call(launcher.provision, host_name)
    except OwnerCredentialMissingError as exc:
        # The user must act (connect the provider); not a backend failure.
        raise HTTPException(status_code=409, detail=exc.message) from exc
    except click.ClickException as exc:
        raise HTTPException(
            status_code=502,
            detail=f"managed sandbox launch failed: {exc.message}",
        ) from exc
    with _provider_recovery_hint(launch_state, launcher, sandbox_id):
        return await _register_and_start_host(
            launcher=launcher,
            config=entry,
            host_store=host_store,
            host_id=host_id,
            host_name=host_name,
            owner=owner,
            sandbox_id=sandbox_id,
            repos=repos,
            agent_name=agent_name,
            on_stage=on_stage,
            slice_key_enabled=slice_key_enabled,
            owner_credentials=config.owner_credentials,
            launch_state=launch_state,
        )


def _lifecycle_lease_live(lease: str) -> bool:
    """Whether a held lease of kind *lease* may still be renewed, right now.

    A resume lease follows ``managed_resume_single_flight`` live; a relaunch lease always may.
    """
    return lease != MANAGED_RESUME_LEASE or managed_resume_single_flight_enabled()


@asynccontextmanager
async def _held_lifecycle_lease(
    host_store: HostStore, host_id: str, token: str, *, lease: str
) -> AsyncIterator[dict[str, str | None]]:
    """Renew a claimed host lifecycle lease while the body runs, then finish it.

    The body may record ``workspace`` and ``sandbox_id`` in the yielded result for waiting
    siblings. A crash stops the renewal, so the lease expires and another caller can claim it.
    """

    async def renew() -> None:
        while True:
            await asyncio.sleep(_MANAGED_RECOVERY_HEARTBEAT_S)
            # Turned off, a resume lease stops renewing and expires; the finish still runs.
            if not _lifecycle_lease_live(lease):
                return
            try:
                if not await asyncio.to_thread(
                    host_store.update_managed_recovery, host_id, token, lease=lease
                ):
                    return
            except Exception:
                _logger.warning("Failed to renew sandbox recovery lease", exc_info=True)

    heartbeat = asyncio.create_task(renew())
    result: dict[str, str | None] = {"workspace": None, "sandbox_id": None}
    try:
        yield result
    finally:
        heartbeat.cancel()
        try:
            await asyncio.gather(heartbeat, return_exceptions=True)
        finally:
            try:
                await asyncio.to_thread(
                    host_store.update_managed_recovery,
                    host_id,
                    token,
                    finished=True,
                    workspace=result["workspace"],
                    sandbox_id=result["sandbox_id"],
                    lease=lease,
                )
            except Exception:
                _logger.warning("Failed to finish sandbox recovery lease", exc_info=True)


async def relaunch_managed_host(
    *,
    config: ManagedSandboxDeployment,
    host: Host,
    host_store: HostStore,
    repos: Sequence[RepoWorkspace] = (),
    agent_name: str | None = None,
    on_stage: SandboxStageObserver | None = None,
    slice_key_enabled: bool = False,
    launch_state: ManagedLaunch | None = None,
) -> ManagedHostLaunch:
    """Recover shared compute once across all bound sessions and server replicas."""
    token = secrets.token_urlsafe(32)
    try:
        claimed = await asyncio.to_thread(host_store.claim_managed_recovery, host, token)
    except ValueError as exc:
        raise HTTPException(status_code=409, detail=str(exc)) from exc
    if not claimed:
        try:
            async with asyncio.timeout(MANAGED_LAUNCH_RENDEZVOUS_TIMEOUT_S):
                while True:
                    try:
                        result = await asyncio.to_thread(
                            host_store.managed_recovery_result, host.host_id
                        )
                    except ValueError as exc:
                        raise HTTPException(status_code=409, detail=str(exc)) from exc
                    if result is not None:
                        return ManagedHostLaunch(
                            host_id=host.host_id,
                            workspace=result[0],
                            sandbox_id=result[1],
                            sandbox_provider=host.sandbox_provider,
                        )
                    await asyncio.sleep(0.5)
        except TimeoutError as exc:
            raise HTTPException(
                status_code=504,
                detail="Timed out waiting for shared sandbox recovery; retry once it is ready",
            ) from exc

    async with _held_lifecycle_lease(
        host_store, host.host_id, token, lease=MANAGED_RECOVERY_LEASE
    ) as lease_result:
        result = await _relaunch_managed_host(
            config=config,
            host=host,
            host_store=host_store,
            repos=repos,
            agent_name=agent_name,
            on_stage=on_stage,
            slice_key_enabled=slice_key_enabled,
            recovery_token=token,
            launch_state=launch_state,
        )
        lease_result.update(workspace=result.workspace, sandbox_id=result.sandbox_id)
        return result


async def _relaunch_managed_host(
    *,
    config: ManagedSandboxDeployment,
    host: Host,
    host_store: HostStore,
    repos: Sequence[RepoWorkspace] = (),
    agent_name: str | None = None,
    on_stage: SandboxStageObserver | None = None,
    recovery_token: str | None = None,
    slice_key_enabled: bool = False,
    launch_state: ManagedLaunch | None = None,
) -> ManagedHostLaunch:
    """
    Provision a NEW sandbox generation for an existing managed host.

    The host identity is durable while its sandbox is not: when the
    sandbox dies (the provider's lifetime cap, a crash, a manual
    terminate), the host row and the sessions bound to it remain.
    This relaunch keeps that identity — drain recorded sandbox generations,
    provision a fresh one,
    and re-arm the SAME host row with a new token + sandbox id (which
    atomically revokes the previous generation's token).

    The new sandbox starts from the image — workspace contents of the
    dead generation are gone. Passing *repos* re-clones the session's
    repositories so the workspace is restored to its create-time state.

    Unlike a first launch, a failure here keeps the host row (only the
    new sandbox is torn down and the armed token revoked), so the
    session binding survives and a later attempt can retry.

    :param config: The deployment's offered providers.
    :param host: The existing managed host row to relaunch
        (``sandbox_provider`` set; callers guard on that).
    :param host_store: Persistent host registrations.
    :param repos: Repositories to re-clone as the workspace (empty for an
        empty workspace), matching the create-time selection.
    :param agent_name: Server-resolved built-in agent name the session runs,
        re-stamped as the new runner Pod's ``omnigent.ai/agent`` classifier
        (Kubernetes only), or ``None`` to leave it unstamped.
    :param on_stage: Progress observer forwarded to
        :func:`_register_and_start_host`; see :func:`launch_managed_host`.
        ``None`` disables progress reporting.
    :param slice_key_enabled: Whether the host routes by its own id, as at its
        first launch (see :func:`host_slice_key_enabled`).
    :param launch_state: In-flight state retaining provider guidance during registration.
    :returns: The (unchanged) host id + fresh in-sandbox workspace.
    :raises HTTPException: 400 when the host's recorded provider no
        longer matches the configured launcher; 502 when
        provisioning, cloning, host startup, or registration fails.
    """
    launcher = _launcher_for_teardown(host, config)
    if launcher is None:
        raise HTTPException(
            status_code=400,
            detail=(
                f"the '{host.sandbox_provider}' sandbox provider this host "
                "was launched with is no longer configured on this server"
            ),
        )
    # Stay on the host's provider so the new generation is armed with ITS
    # token TTL, not the deployment default's.
    entry = config.recorded(host.sandbox_provider)
    await _select_launch_profile(launcher, entry, host.user_id, host_id=host.host_id)
    repos = _apply_git_clone_options(launcher, repos, entry.git_clone)
    # ponytail: one pending cleanup slot; drain recorded generations before replacing them.
    for sandbox_id in dict.fromkeys((host.terminating_sandbox_id, host.sandbox_id)):
        if sandbox_id is None:
            continue
        try:
            await run_launcher_call(launcher.terminate, sandbox_id)
        except OwnerCredentialMissingError as exc:
            raise HTTPException(status_code=409, detail=exc.message) from exc
        except Exception as exc:
            _logger.warning(
                "Failed to clean up sandbox %s before recovery", sandbox_id, exc_info=True
            )
            raise HTTPException(
                status_code=502,
                detail="Previous managed sandbox cleanup failed; retry recovery",
            ) from exc
        if sandbox_id == host.terminating_sandbox_id:
            await asyncio.to_thread(
                host_store.mark_sandbox_terminated, host.host_id, sandbox_id=sandbox_id
            )
    try:
        await run_launcher_call(launcher.prepare_for_launch, agent_name=agent_name)
        await run_launcher_call(launcher.prepare)
        sandbox_id = await run_launcher_call(launcher.provision, host.name)
    except OwnerCredentialMissingError as exc:
        raise HTTPException(status_code=409, detail=exc.message) from exc
    except click.ClickException as exc:
        raise HTTPException(
            status_code=502,
            detail=f"managed sandbox relaunch failed: {exc.message}",
        ) from exc
    try:
        with _provider_recovery_hint(launch_state, launcher, sandbox_id):
            return await _register_and_start_host(
                launcher=launcher,
                config=entry,
                host_store=host_store,
                host_id=host.host_id,
                host_name=host.name,
                owner=host.user_id,
                sandbox_id=sandbox_id,
                repos=repos,
                agent_name=agent_name,
                on_stage=on_stage,
                launch_state=launch_state,
                keep_host_on_failure=True,
                expected_host=host,
                recovery_token=recovery_token,
                slice_key_enabled=slice_key_enabled,
            )
    except ValueError as exc:
        raise HTTPException(
            status_code=409,
            detail=f"managed sandbox relaunch conflicted with host lifecycle: {exc}",
        ) from exc


def _apply_git_clone_options(
    launcher: SandboxHostLauncher,
    repos: Sequence[RepoWorkspace],
    options: GitCloneOptions,
) -> Sequence[RepoWorkspace]:
    """Apply admin clone policy before provisioning or replacing any sandbox."""
    if options == GitCloneOptions():
        return repos
    if not launcher.capabilities.git_clone_options:
        raise HTTPException(
            status_code=400,
            detail=(
                f"sandbox provider '{launcher.provider}' does not support sandbox.git_clone "
                "options; remove the block or use a provider that supports them"
            ),
        )
    return [replace(repo, git_clone=options) for repo in repos]


class _HostStartupTimer:
    """Time one managed host start on the server's clock, from the ``starting`` stage.

    :param on_stage: The launch's progress observer, wrapped as :attr:`on_stage`.
    """

    def __init__(self, on_stage: SandboxStageObserver | None) -> None:
        self._on_stage = on_stage
        # Wall clock, comparable with ``HostConnection.connected_at``.
        self._started_at = time.time()
        self._command_returned_at = self._started_at
        # Stays None when the caller has none, so legacy launchers still receive none.
        self.on_stage: SandboxStageObserver | None = None if on_stage is None else self._observe

    def _observe(self, stage: str, *args: Any, **kwargs: Any) -> None:
        if stage == "starting":
            self._started_at = time.time()
        if self._on_stage is not None:
            # Forwarded exactly as the launcher called it; its errors propagate.
            self._on_stage(stage, *args, **kwargs)

    def command_returned(self) -> None:
        """Mark the launcher's start commands as issued and returned."""
        self._command_returned_at = time.time()

    def log_online(self, host_id: str) -> None:
        """Log where the time went, once the launch has seen the host online.

        Best effort: a timing failure must never fail a launch or a wake.
        """
        try:
            self._log_online(host_id)
        except Exception:
            _logger.debug("Could not log managed host startup timing", exc_info=True)

    def _log_online(self, host_id: str) -> None:
        # Process start and hello are None when the tunnel landed on another
        # replica; the process start is also None from an older host.
        from omnigent.server.routes._sessions.common import get_server_host_registry

        online_at = time.time()
        registry = get_server_host_registry()
        conn = registry.get(host_id) if registry is not None else None

        def offset_ms(at: float) -> int:
            return round((at - self._started_at) * 1000)

        hello_ms = offset_ms(conn.connected_at) if conn is not None else None
        age_ms = conn.hello.process_age_ms if conn is not None else None
        timings = {
            "start_command_ms": offset_ms(self._command_returned_at),
            # The sandbox reports an age, so its clock never enters this.
            "host_process_started_ms": (
                hello_ms - age_ms if hello_ms is not None and age_ms is not None else None
            ),
            "host_hello_ms": hello_ms,
            "host_online_ms": offset_ms(online_at),
        }
        _logger.info(
            "Managed host %s startup, ms after the starting stage: start command returned %s, "
            "host process started %s, host hello %s, launch saw host online %s",
            host_id,
            *timings.values(),
            extra=debug_event("managed_host_startup", host_id=host_id, **timings),
        )


async def _start_sandbox_host(
    launcher: SandboxHostLauncher,
    sandbox_id: str,
    *,
    token: str,
    host_id: str,
    host_name: str,
    server_url: str,
    repos: Sequence[RepoWorkspace],
    host_config: dict[str, object] | None,
    agent_name: str | None = None,
    on_stage: SandboxStageObserver | None = None,
) -> str:
    """Start a host without sending absent optional arguments to legacy launchers."""
    # Gated on the capability, not on the value: start_host is side-effecting and
    # non-idempotent, so we never probe the signature by passing then retrying.
    # `agent_name` is declared on the classifying launcher's `start_host` alone,
    # so the abstract signature does not carry it and the call is cast: the
    # capability is the runtime guarantee the static type cannot express. A
    # launcher declaring it is in-tree and current, so it also takes
    # `host_config`/`on_stage`, keeping the legacy-omission fan-out below
    # one-dimensional.
    if agent_name is not None and launcher.capabilities.classifies_runner_by_agent:
        start_classified = cast(Callable[..., str], launcher.start_host)
        return await run_launcher_call(
            start_classified,
            sandbox_id,
            token=token,
            host_id=host_id,
            host_name=host_name,
            server_url=server_url,
            repos=repos,
            host_config=host_config,
            on_stage=on_stage,
            agent_name=agent_name,
        )
    if host_config is None and on_stage is None:
        return await run_launcher_call(
            launcher.start_host,
            sandbox_id,
            token=token,
            host_id=host_id,
            host_name=host_name,
            server_url=server_url,
            repos=repos,
        )
    if host_config is None:
        return await run_launcher_call(
            launcher.start_host,
            sandbox_id,
            token=token,
            host_id=host_id,
            host_name=host_name,
            server_url=server_url,
            repos=repos,
            on_stage=on_stage,
        )
    if on_stage is None:
        return await run_launcher_call(
            launcher.start_host,
            sandbox_id,
            token=token,
            host_id=host_id,
            host_name=host_name,
            server_url=server_url,
            repos=repos,
            host_config=host_config,
        )
    return await run_launcher_call(
        launcher.start_host,
        sandbox_id,
        token=token,
        host_id=host_id,
        host_name=host_name,
        server_url=server_url,
        repos=repos,
        host_config=host_config,
        on_stage=on_stage,
    )


async def _register_and_start_host(
    *,
    launcher: SandboxHostLauncher,
    config: ManagedSandboxConfig,
    host_store: HostStore,
    host_id: str,
    host_name: str,
    owner: str,
    sandbox_id: str,
    repos: Sequence[RepoWorkspace] = (),
    agent_name: str | None = None,
    on_stage: SandboxStageObserver | None = None,
    keep_host_on_failure: bool = False,
    recovery_token: str | None = None,
    expected_host: Host | None = None,
    slice_key_enabled: bool = False,
    owner_credentials: Mapping[str, Callable[[str], Mapping[str, object] | None]] | None = None,
    launch_state: ManagedLaunch | None = None,
) -> ManagedHostLaunch:
    """
    Arm the credential, start the in-sandbox host, and await its
    registration — tearing the sandbox down on any failure.

    The credential is registered BEFORE the host process starts, so
    the token is resolvable by the time the host first dials the
    tunnel. A failure in any later step terminates the sandbox and
    revokes the armed token before re-raising — by deleting the host
    row (first launch: the row would otherwise be an unusable picker
    ghost) or, on a relaunch, by clearing the credential columns only
    (the durable row keeps the session binding alive for a retry).

    :param launcher: The launcher holding the provisioned sandbox.
    :param config: The deployment's sandbox config.
    :param host_store: Persistent host registrations.
    :param host_id: Server-chosen host identity, e.g.
        ``"host_a1b2c3d4..."``.
    :param host_name: Server-chosen host display name, e.g.
        ``"managed-a1b2c3d4"``.
    :param owner: User the managed host acts for, e.g.
        ``"alice@example.com"``.
    :param sandbox_id: The provisioned sandbox, e.g. ``"sb-a1b2c3"``.
    :param repos: Repositories to clone into the workspace (empty for an
        empty workspace). One repo → the agent's cwd is that clone dir;
        several → the workspace root that parents them all.
    :param agent_name: Server-resolved built-in agent name the session runs,
        forwarded to ``start_host`` only for launchers that declare
        ``classifies_runner_by_agent`` (Kubernetes stamps it as the runner
        Pod's ``omnigent.ai/agent`` classifier). ``None`` leaves it unstamped.
    :param on_stage: Progress observer forwarded to the launcher's
        ``start_host``; see :func:`launch_managed_host`. ``None``
        disables progress reporting.
    :param keep_host_on_failure: ``True`` on a relaunch — failure
        cleanup terminates the new sandbox and revokes the token but
        keeps the host row. ``False`` (first launch) deletes the row.
    :param slice_key_enabled: Whether the host routes by its own id.
    :param owner_credentials: The deployment's per-user credential resolvers
        (:attr:`ManagedSandboxDeployment.owner_credentials`), so a first
        launch's failure teardown still acts as the owner. ``None`` binds
        none.
    :param launch_state: The session's tracked launch, which records the host
        once it has started (see :attr:`ManagedLaunch.handoff_host`). ``None``
        records nothing.
    :returns: The registered host, workspace, and canonical sandbox identity.
    :raises HTTPException: 502 when cloning, host startup, or
        registration fails.
    """
    token = secrets.token_urlsafe(32)
    record = None
    # The sandbox the failure cleanup below releases. It switches to a
    # provider-assigned id as soon as start_host surfaces one, BEFORE that id is
    # persisted, so a failed write still terminates the real sandbox rather than
    # the reserved id the provider never heard of.
    cleanup_sandbox_id = sandbox_id
    if launch_state is not None:
        launch_state.started_sandbox_id = sandbox_id
    try:
        if keep_host_on_failure:
            record = await asyncio.to_thread(
                host_store.replace_managed_host_sandbox,
                expected_host=expected_host,
                recovery_token=recovery_token,
                host_id=host_id,
                user_id=owner,
                token=token,
                provider=launcher.provider,
                sandbox_id=sandbox_id,
                token_expires_at=now_epoch() + config.token_ttl_s,
            )
            if record is None:
                raise ValueError(f"managed host {host_id!r} no longer exists")
        else:
            record = await asyncio.to_thread(
                host_store.register_managed_host,
                host_id=host_id,
                name=host_name,
                user_id=owner,
                token=token,
                provider=launcher.provider,
                sandbox_id=sandbox_id,
                token_expires_at=now_epoch() + config.token_ttl_s,
            )
        # Arm the token before the host starts so its first dial-back authenticates.
        # Providers may replace the reserved sandbox ID during startup.
        startup_timer = _HostStartupTimer(on_stage)
        workspace = await _start_sandbox_host(
            launcher,
            sandbox_id,
            token=token,
            host_id=host_id,
            host_name=host_name,
            server_url=config.server_url,
            repos=repos,
            host_config=_with_host_slice_key(
                config.host_config, slice_key_enabled, config.server_url
            ),
            agent_name=agent_name,
            on_stage=startup_timer.on_stage,
        )
        startup_timer.command_returned()
        # Some providers assign the real sandbox id only at start (Lambda
        # MicroVMs' run-microvm returns a microvmId unknowable at provision
        # time). Persist it so terminate / resume hit the id the provider knows.
        # getattr: embedding deployments may inject duck-typed launchers.
        started_id = getattr(launcher, "started_sandbox_id", None)
        if started_id is not None and started_id != sandbox_id:
            cleanup_sandbox_id = started_id
            if launch_state is not None:
                launch_state.started_sandbox_id = started_id
            updated = await asyncio.to_thread(
                host_store.update_sandbox_id,
                host_id,
                expected_sandbox_id=sandbox_id,
                expected_token=token,
                sandbox_id=started_id,
            )
            if updated is None:
                raise ValueError(
                    f"managed host {host_id!r} changed while its sandbox was starting"
                )
            record = updated
        managed = ManagedHostLaunch(
            host_id=host_id,
            workspace=workspace,
            sandbox_id=record.sandbox_id,
            sandbox_provider=launcher.provider,
        )
        # The host now runs with an armed token any replica can verify, so a shutdown
        # may hand this launch to it. Only a fresh host: a relaunch keeps its binding.
        if launch_state is not None and expected_host is None:
            launch_state.handoff_host = managed
        await _wait_for_host_online(host_store, host_id)
        startup_timer.log_online(host_id)
    except Exception as exc:
        # The teardown below can be cancelled midway; the host must not be handed off.
        if launch_state is not None:
            launch_state.handoff_host = None
        # The provider allocated the sandbox before registration or startup
        # could fail, so both failures must attempt cleanup.
        if record is None:
            current = None
            try:
                current = await asyncio.to_thread(host_store.get_host, host_id)
            except Exception:
                _logger.exception("Could not inspect failed host registration")
            # A provider can reuse an ID already retained for active work or cleanup.
            if (
                current is None
                or current.sandbox_provider != launcher.provider
                or cleanup_sandbox_id
                not in (
                    current.sandbox_id,
                    current.terminating_sandbox_id,
                )
            ):
                await _terminate_sandbox_best_effort(
                    launcher, cleanup_sandbox_id, host_id=host_id, provider=launcher.provider
                )
            if isinstance(exc, ValueError):
                raise
        elif keep_host_on_failure:
            # A late connection or a replacement generation owns its credential.
            # The row holds the reserved id, or the provider-assigned one once
            # its write landed.
            armed_sandbox_id = record.sandbox_id or sandbox_id
            try:
                current = await asyncio.to_thread(host_store.get_host, host_id)
                detached = current is not None and await asyncio.to_thread(
                    host_store.detach_stale_managed_sandbox,
                    host_id,
                    sandbox_id=armed_sandbox_id,
                    expected_updated_at=current.updated_at,
                    expected_token=token,
                )
                if detached and await _terminate_sandbox_best_effort(
                    launcher,
                    armed_sandbox_id,
                    host_id=record.host_id,
                    provider=record.sandbox_provider,
                ):
                    await asyncio.to_thread(
                        host_store.mark_sandbox_terminated, host_id, sandbox_id=armed_sandbox_id
                    )
                # A provider-assigned id whose write failed is on no row, so
                # release it here.
                if cleanup_sandbox_id != armed_sandbox_id:
                    await _terminate_sandbox_best_effort(
                        launcher,
                        cleanup_sandbox_id,
                        host_id=host_id,
                        provider=launcher.provider,
                    )
            except Exception:
                _logger.exception("Could not clean up failed host relaunch")
        else:
            # The row was just armed with THIS single-provider config, so a
            # one-provider deployment tears it back down as the same owner.
            await terminate_managed_host(
                record,
                host_store,
                ManagedSandboxDeployment(
                    configs=(config,), owner_credentials=owner_credentials or {}
                ),
                keep_if_bound=True,
            )
            # terminate_managed_host releases the ids the row recorded. A
            # provider-assigned id whose write failed is on no row, so release
            # it here.
            if cleanup_sandbox_id not in (record.sandbox_id, record.terminating_sandbox_id):
                await _terminate_sandbox_best_effort(
                    launcher,
                    cleanup_sandbox_id,
                    host_id=host_id,
                    provider=launcher.provider,
                )
        if isinstance(exc, HTTPException):
            raise
        message = exc.message if isinstance(exc, click.ClickException) else str(exc)
        raise HTTPException(
            status_code=502,
            detail=f"managed sandbox host startup failed: {message}",
        ) from exc
    return managed


async def _wait_for_host_online(
    host_store: HostStore,
    host_id: str,
    *,
    observed_after: int | None = None,
    still_wanted: Callable[[], bool] | None = None,
) -> bool:
    """
    Wait for registration, backing off database checks for hosts on other replicas.

    :param host_store: Persistent host registrations.
    :param host_id: The launched host's identifier.
    :param observed_after: Require a newer heartbeat when resuming a host whose
        online status may predate suspension.
    :param still_wanted: Checked before each host read; once it returns ``False``, the
        wait ends without reading again.
    :returns: ``True`` once the host is online, or ``False`` when *still_wanted* ended
        the wait.
    :raises HTTPException: 502 when the host does not come online
        within :data:`MANAGED_HOST_ONLINE_TIMEOUT_S`.
    """
    from omnigent.server.routes._sessions.common import get_server_host_registry

    registry = get_server_host_registry()
    deadline = time.monotonic() + MANAGED_HOST_ONLINE_TIMEOUT_S
    poll_interval_s = _ONLINE_POLL_INTERVAL_S
    while time.monotonic() < deadline:
        if still_wanted is not None and not still_wanted():
            return False
        # A tunnel landing on this replica wakes the wait at once; the DB poll
        # still covers tunnels that land on another replica.
        with (
            registry.registration_signal(host_id) if registry is not None else nullcontext()
        ) as registered:
            if observed_after is None:
                if await asyncio.to_thread(host_store.is_online, host_id):
                    return True
            else:
                host = await asyncio.to_thread(host_store.get_host, host_id)
                if host is not None and host_is_live(host) and host.updated_at > observed_after:
                    return True
            remaining = deadline - time.monotonic()
            if remaining <= 0:
                break
            delay = min(poll_interval_s, remaining)
            if registered is None:
                await asyncio.sleep(delay)
            else:
                with suppress(TimeoutError):
                    async with asyncio.timeout(delay):
                        await registered.wait()
            poll_interval_s = min(poll_interval_s * 2, _ONLINE_POLL_MAX_INTERVAL_S)
    raise HTTPException(
        status_code=502,
        detail=(
            f"managed host did not come online within "
            f"{MANAGED_HOST_ONLINE_TIMEOUT_S}s — check {_HOST_LOG_PATH} "
            "inside the sandbox"
        ),
    )


def _launcher_for_teardown(
    host: Host,
    config: ManagedSandboxDeployment | None,
) -> SandboxHostLauncher | None:
    """
    Resolve the launcher that can terminate a managed host's sandbox.

    The deployment's CURRENT launcher factory is only usable when its
    provider matches the provider recorded on the host row at launch —
    a config change between launch and teardown must not aim a
    different provider's terminate at a stale sandbox id.

    The row's recorded provider picks which config to build from: a host
    must be torn down by the provider that launched it, never by
    whichever is configured first.

    :param host: The managed host being torn down.
    :param config: The deployment's current sandbox config, or ``None``
        when the ``sandbox:`` section has been removed since launch.
    :returns: A launcher whose provider matches the row, or ``None``
        when no matching launcher is available.
    """
    if config is None:
        return None
    entry = config.recorded(host.sandbox_provider)
    try:
        launcher = build_owner_launcher(entry, config, host.user_id)
    except HTTPException:
        # The YAML path's unsupported-provider factory raises; there is
        # no launcher to terminate with.
        return None
    if launcher.provider != host.sandbox_provider:
        return None
    return launcher


def host_resume_supported(
    host: Host,
    config: ManagedSandboxDeployment | None,
) -> bool:
    """
    Whether :func:`resume_managed_host` could wake this host in place.

    ``True`` iff the host is bound to a sandbox whose provider has a
    stop/resume lifecycle with a persistent volume
    (:attr:`SandboxLauncher.can_resume`) and still matches the deployment's
    current launcher. This is the SAME gate :func:`resume_managed_host`
    applies before a wake, exposed so the open-session snapshot
    (``SessionResponse.host_resumable``) can render a dormant such host as a
    wakeable "asleep" state instead of the terminal ``host_offline``
    dead-end.

    :param host: The session's bound managed host.
    :param config: The deployment's current sandbox config, or ``None``
        when the ``sandbox:`` section has been removed since launch.
    :returns: ``True`` when a wake would be attempted; ``False`` for a
        non-managed / non-resumable provider, a dropped config, or a
        host with no recorded ``sandbox_id``.
    """
    launcher = _launcher_for_teardown(host, config)
    return (
        launcher is not None
        and launcher.capabilities.resume_stopped
        and host.sandbox_id is not None
    )


def host_sandbox_is_running(
    host: Host,
    config: ManagedSandboxDeployment | None,
) -> bool | None:
    """
    Ask the matched provider whether this managed host's sandbox is running.

    ``None`` means the provider has no cheap status hook or the deployment no
    longer matches the host's provider. Callers should treat that as unknown
    and fall back to Omnigent liveness checks.
    """
    launcher = _launcher_for_teardown(host, config)
    if launcher is None or host.sandbox_id is None:
        return None
    return launcher.is_running(host.sandbox_id)


# ── Managed-host wake (resume a dormant host on demand) ─────────────────────

# Per-host resume single-flight: one in-flight resume per host_id on this
# replica, else two host processes flap the tunnel registration. Reused across a
# host's many idle-stop/resume cycles, so not reaped — a .pop() could also race
# a resume still holding it; one idle Lock per host woken is negligible.
# custom-lint: disable-next=workspace-scoped-cache -- host_id lock; collision only serializes
_resume_locks: dict[str, asyncio.Lock] = {}
# custom-lint: disable-next=workspace-scoped-cache -- host_id count; collision only adds a read
_resume_entries: dict[str, int] = {}


@dataclass(frozen=True)
class _HostResumeParameters:
    config: ManagedSandboxDeployment
    force: bool
    skip_if_running: bool
    session_id: str | None
    repos: tuple[RepoWorkspace, ...]
    # Each wake builds a closure publishing to the same session's progress stream.
    on_stage: SandboxStageObserver | None = dataclass_field(compare=False)
    agent_name: str | None
    slice_key_enabled: bool


@dataclass
class _HostResume:
    task: asyncio.Task[None]
    launch_state: ManagedLaunch
    parameters: _HostResumeParameters
    waiters: int = 0


_resume_tasks: WorkspaceScopedCache[str, _HostResume] = WorkspaceScopedCache()
# How many times a wake claims the resume lease. The shared wait deadline bounds the
# claims too, but a short online timeout would otherwise allow one claim per timeout.
_RESUME_CLAIM_ATTEMPTS = 3


async def resume_managed_host(
    host_id: str,
    host_store: HostStore,
    config: ManagedSandboxDeployment | None,
    *,
    session_id: str | None = None,
    repos: Sequence[RepoWorkspace] = (),
    force: bool = False,
    skip_if_running: bool = False,
    on_stage: SandboxStageObserver | None = None,
    agent_name: str | None = None,
    slice_key_enabled: bool = False,
    launch_state: ManagedLaunch | None = None,
) -> None:
    """
    Wake a dormant managed host so a session bound to it can run again.

    The send-message relaunch path calls this when a host-bound session has no
    live runner. If the host is a *resumable* managed host — a provider whose
    sandbox idle-stops but retains its identity
    (:attr:`SandboxLauncher.can_resume`) — and is currently offline, this
    resumes the sandbox under the SAME sandbox id, re-arms its launch token,
    re-execs ``omnigent host``, and waits for it to re-register. The caller's
    existing relaunch then spawns a fresh runner. A provider whose resume
    brings the running host back (``capabilities.resume_preserves_host``, e.g.
    Lambda MicroVMs) instead keeps the token and the host: see
    :func:`_resume_preserving_host`.

    No-op when the host is already online, is unknown, or its provider cannot
    resume (e.g. Modal — the caller falls through to its normal host-offline
    behavior, i.e. the user starts a new session). ``force=True`` is reserved
    for the route path that has already proven this server process has no live
    host tunnel even though the cross-replica DB row is still fresh.
    Concurrent callers serialize on a per-host lock. With
    ``managed_resume_single_flight`` on, local callers with matching intent and
    session setup share one task and its outcome. Other callers wait for that
    task before attempting their own resume. Each task claims the host's
    resume lease, which other replicas share. A caller that loses the claim
    waits for the host to heartbeat after the wake began and returns once it
    does, even a forced wake. If the host still hasn't heartbeated when that wait
    times out, the caller claims again, so a failed winner doesn't leave the host
    asleep. The losing waits share one :data:`MANAGED_LAUNCH_RENDEZVOUS_TIMEOUT_S`
    deadline and at most :data:`_RESUME_CLAIM_ATTEMPTS` claims, and a caller that
    runs out of either fails. A later winning claim then gets its own resume and
    registration wait, so a wake can outlast the deadline: for example, 120 s of
    losing waits, a 30 s resume and a 120 s registration wait take about 270 s. A
    cancelled winner keeps its lease until its resume, host start and
    registration wait finish. Turning the flag off stops the lease's renewals, any
    further claims and a losing caller's wait, before its next host read: that caller
    then resumes as a flag-off wake does, even once out of claims or time, and
    provider work already started drains before the lease is finished.

    Unlike a launch, a failed wake does NOT tear the sandbox down — the volume
    + workspace are the user's and must survive for a retry.

    :param host_id: The session's bound host id, e.g. ``"host_a1b2c3d4..."``.
    :param host_store: Persistent host registrations (cross-replica liveness).
    :param config: The deployment's managed-sandbox config, or ``None`` when
        the ``sandbox:`` section has been removed since launch.
    :param session_id: Session requesting the wake, when known to the caller.
    :param repos: Recorded repositories to restore when an agent-sandbox wake
        recreates its Pod with ephemeral HOME. Existing clones are kept.
    :param force: Skip the DB-liveness no-op gate when the caller has local
        evidence that the tunnel is gone. A forced wake still does nothing once the
        host heartbeats after the wake first read it: another wake has then recovered it.
    :param skip_if_running: With a provider status hook for this sandbox, an automatic
        wake may restart the host only once the provider confirms the sandbox stopped.
        Running or unknown status leaves the host and its credential alone, regardless
        of heartbeat freshness. A running sandbox with a dead host therefore needs
        explicit repair. Sandboxes without a status hook, explicit repair and
        host-preserving resumes retain their existing behavior. Ignored while
        ``managed_resume_single_flight`` is off.
    :param on_stage: Session-scoped progress observer forwarded to the launcher's
        ``start_host`` (via :func:`_start_sandbox_host`), so a wake reports the
        launch-pipeline ``"starting"`` stage to the caller's progress surface
        exactly like a fresh launch (:func:`_register_and_start_host`) — without it a
        wake shows a single frozen ``"provisioning"`` band for its whole
        duration. ``None`` disables progress reporting. With coordination enabled,
        compatible callers use the winner's observer, which must publish to shared
        session state.
    :param agent_name: Built-in agent classifier to re-stamp on the woken
        runner, or ``None`` to leave it unstamped. A wake rebuilds the runner
        from scratch, so the classifier is not carried over by the resume: the
        caller re-derives it through the same built-in gate a launch uses.
    :param slice_key_enabled: Whether the host routes by its own id, as at its
        first launch (see :func:`host_slice_key_enabled`).
    :param launch_state: The session's tracker entry, which holds the
        provider's recovery hint once the sandbox resumes and until its host
        registers, and records a running sandbox this wake left alone, or ``None``
        when no request waits on the wake.
    :raises SandboxGoneError: When the sandbox generation definitively no
        longer exists, allowing the caller to create a fresh one.
    :raises HTTPException: 502 when the resume or host restart otherwise fails, or
        when a caller that lost the claim runs out of claims or time before the host
        heartbeats while the flag is on.
    """
    if config is None:
        return
    resume = partial(
        _resume_managed_host,
        host_id,
        host_store,
        config,
        session_id=session_id,
        repos=repos,
        force=force,
        skip_if_running=skip_if_running,
        on_stage=on_stage,
        agent_name=agent_name,
        slice_key_enabled=slice_key_enabled,
    )
    if not managed_resume_single_flight_enabled():
        await resume(launch_state=launch_state, seen_at=None)
        return

    # A forced wake's view of the host before it waits on an unrelated flight, so that
    # flight's recovery shows as a newer heartbeat. Joining a compatible flight reads nothing.
    seen_at: int | None = None
    resumes = _resume_tasks
    parameters = _HostResumeParameters(
        config,
        force,
        skip_if_running,
        session_id,
        tuple(repos),
        on_stage,
        agent_name,
        slice_key_enabled,
    )

    def forget(done: asyncio.Task[None]) -> None:
        active = resumes.get(host_id)
        if active is not None and active.task is done:
            resumes.pop(host_id, None)
        if not done.cancelled():
            done.exception()

    while managed_resume_single_flight_enabled():
        flight = resumes.get(host_id)
        if flight is None or flight.task.done():
            state = launch_state if launch_state is not None else ManagedLaunch(asyncio.Event())
            task = asyncio.create_task(
                resume(launch_state=state, seen_at=seen_at), name=f"host-resume-{host_id}"
            )
            flight = _HostResume(task, state, parameters)
            resumes[host_id] = flight
            task.add_done_callback(forget)
        compatible = flight.parameters == parameters
        flight.waiters += 1
        try:
            if compatible:
                await asyncio.shield(flight.task)
                return
            if force and seen_at is None:
                seen = await asyncio.to_thread(host_store.get_host, host_id)
                seen_at = seen.updated_at if seen is not None else None
            # An unrelated attempt's failure or deferral must not consume this intent.
            await asyncio.shield(asyncio.gather(flight.task, return_exceptions=True))
        finally:
            flight.waiters -= 1
            if flight.waiters == 0 and not flight.task.done():
                # With no remaining callers, retain the existing cancellation/drain semantics.
                if resumes.get(host_id) is flight:
                    resumes.pop(host_id, None)
                flight.task.cancel()
                with suppress(Exception, asyncio.CancelledError):
                    await await_cleanup_task(flight.task)
            if compatible and launch_state is not None:
                launch_state.left_running_host = flight.launch_state.left_running_host
    await resume(launch_state=launch_state, seen_at=seen_at)


async def _resume_managed_host(
    host_id: str,
    host_store: HostStore,
    config: ManagedSandboxDeployment,
    *,
    session_id: str | None,
    repos: Sequence[RepoWorkspace],
    force: bool,
    seen_at: int | None,
    skip_if_running: bool,
    on_stage: SandboxStageObserver | None,
    agent_name: str | None,
    slice_key_enabled: bool,
    launch_state: ManagedLaunch | None,
) -> None:
    """Run one resume attempt, retaining the uncoordinated path when the gate is off.

    :param seen_at: The host row's ``updated_at`` when a forced wake first read it, or
        ``None`` to read it here, before the lock when another wake is in flight,
        otherwise from the first host read under the lock.
    """
    # Entries include unforced is_online checks, so an overlapping forced wake may need
    # one extra get_host. A released lock can still have queued wakes; locked() misses them.
    entries = _resume_entries.get(host_id, 0)
    _resume_entries[host_id] = entries + 1
    try:
        if force:
            if seen_at is None and entries > 0:
                seen = await asyncio.to_thread(host_store.get_host, host_id)
                seen_at = seen.updated_at if seen is not None else None
        # Cross-replica DB liveness (freshness-gated): never trust the per-replica
        # registry alone. Cheap gate before taking the lock.
        elif await asyncio.to_thread(host_store.is_online, host_id):
            return

        def recovered(host: Host, launcher: SandboxHostLauncher) -> bool:
            # A newer heartbeat avoids rotating another wake's token, unless this wake
            # must prepare its session's workspace or stamp its agent's runner classifier.
            return (
                force
                and seen_at is not None
                and host_is_live(host)
                and host.updated_at > seen_at
                and not (
                    (_wake_prepares_workspace(host.sandbox_provider) and bool(repos))
                    or (
                        agent_name is not None and launcher.capabilities.classifies_runner_by_agent
                    )
                )
            )

        # Single-flight per host (see _resume_locks).
        resume_lock = _resume_locks.setdefault(host_id, asyncio.Lock())
        async with resume_lock:
            # Re-check under the lock: a concurrent waker may have brought the host
            # online while we waited.
            if not force and await asyncio.to_thread(host_store.is_online, host_id):
                return
            wake = partial(
                _wake_dormant_host,
                host_store=host_store,
                config=config,
                session_id=session_id,
                repos=repos,
                on_stage=on_stage,
                agent_name=agent_name,
                slice_key_enabled=slice_key_enabled,
                launch_state=launch_state,
            )
            if not managed_resume_single_flight_enabled():
                # Off: only this process's lock keeps the resume single-flight, as before.
                target = await _resumable_host(host_store, host_id, config)
                if target is None:
                    return
                host, launcher, sandbox_id = target
                if seen_at is None:
                    seen_at = host.updated_at
                if not recovered(host, launcher):
                    await wake(launcher, host, sandbox_id=sandbox_id)
                return
            # One resume per host across replicas: a wake that loses the claim waits for the
            # host to heartbeat after the wake began, and claims again if it doesn't.
            deadline = time.monotonic() + MANAGED_LAUNCH_RENDEZVOUS_TIMEOUT_S
            observed_after: int | None = None

            async def resume_unleased() -> None:
                nonlocal seen_at
                # Turned off while this wake waited: it resumes from here as an off wake does,
                # unless the host heartbeated after the wake began.
                target = await _resumable_host(host_store, host_id, config)
                if target is None:
                    return
                fresh_host, fresh_launcher, fresh_sandbox_id = target
                if seen_at is None:
                    seen_at = fresh_host.updated_at
                if recovered(fresh_host, fresh_launcher) or (
                    observed_after is not None
                    and host_is_live(fresh_host)
                    and fresh_host.updated_at > observed_after
                ):
                    return
                if not force and await asyncio.to_thread(host_store.is_online, host_id):
                    return
                await wake(fresh_launcher, fresh_host, sandbox_id=fresh_sandbox_id)

            for attempt in range(_RESUME_CLAIM_ATTEMPTS):
                if attempt and not managed_resume_single_flight_enabled():
                    await resume_unleased()
                    return
                target = await _resumable_host(host_store, host_id, config)
                if target is None:
                    return
                host, launcher, sandbox_id = target
                if seen_at is None:
                    seen_at = host.updated_at
                if recovered(host, launcher):
                    return
                if observed_after is None:
                    observed_after = host.updated_at
                elif host_is_live(host) and host.updated_at > observed_after:
                    # The winner's host registered just after this wake's online wait gave up.
                    return
                lease_token = secrets.token_urlsafe(32)
                try:
                    claimed = await _claim_resume_lease(host_store, host, lease_token)
                except ValueError:
                    # The host was deleted or its sandbox replaced since it was read: retire the
                    # sandbox this wake targeted, as a lost generation claim does.
                    try:
                        await _settle_stale_wake(launcher, host, host_store, sandbox_id=sandbox_id)
                    except ValueError as exc:
                        raise HTTPException(
                            status_code=502, detail=f"managed host wake failed: {exc}"
                        ) from exc
                    return
                if claimed:
                    break
                _logger.info(
                    "Managed host %s is already being resumed; waiting for that resume", host_id
                )
                try:
                    async with asyncio.timeout(deadline - time.monotonic()):
                        # A row read before the claim may predate the wake, so only a newer
                        # heartbeat shows the winner woke the host. Turned off, the wait
                        # stops before its next read.
                        online = await _wait_for_host_online(
                            host_store,
                            host_id,
                            observed_after=observed_after,
                            still_wanted=managed_resume_single_flight_enabled,
                        )
                except TimeoutError:
                    if managed_resume_single_flight_enabled():
                        # The host never heartbeated after the wake began: fail rather than let
                        # the caller settle on a row that may predate the wake.
                        raise HTTPException(
                            status_code=502,
                            detail=(
                                "managed host did not come online within "
                                f"{MANAGED_LAUNCH_RENDEZVOUS_TIMEOUT_S}s of another server's "
                                f"resume — check {_HOST_LOG_PATH} inside the sandbox"
                            ),
                        ) from None
                    online = False
                except HTTPException:
                    # The host didn't register, so that resume may have failed: claim again.
                    continue
                if not online:
                    await resume_unleased()
                return
            else:
                if not managed_resume_single_flight_enabled():
                    await resume_unleased()
                    return
                raise HTTPException(
                    status_code=502,
                    detail=(
                        f"managed host did not come online after {_RESUME_CLAIM_ATTEMPTS} resume "
                        f"claims — check {_HOST_LOG_PATH} inside the sandbox"
                    ),
                )
            async with _held_lifecycle_lease(
                host_store, host_id, lease_token, lease=MANAGED_RESUME_LEASE
            ):
                # Another replica may have woken the host, and released its lease, after this
                # wake read the row but before it claimed.
                if force:
                    if seen_at is not None:
                        current = await asyncio.to_thread(host_store.get_host, host_id)
                        if current is not None and recovered(current, launcher):
                            return
                elif await asyncio.to_thread(host_store.is_online, host_id):
                    return
                if skip_if_running and launcher.reports_status(sandbox_id):
                    running = await _provider_reports_running(launcher, host_id, sandbox_id)
                    if launcher.capabilities.resume_preserves_host:
                        leave_running = running is True and await asyncio.to_thread(
                            host_store.is_online, host_id
                        )
                    else:
                        leave_running = running is not False
                    if leave_running:
                        _logger.info(
                            "Deferring automatic resume of host %s: provider running state is %s",
                            host_id,
                            running,
                        )
                        if launch_state is not None:
                            launch_state.left_running_host = True
                        return
                # A cancelled wake keeps the lease until its resume, host start and registration
                # wait finish, so another replica can't resume the same sandbox meanwhile.
                await await_joined(wake(launcher, host, sandbox_id=sandbox_id))

    finally:
        remaining = _resume_entries[host_id] - 1
        if remaining:
            _resume_entries[host_id] = remaining
        else:
            del _resume_entries[host_id]


async def _claim_resume_lease(host_store: HostStore, host: Host, token: str) -> bool:
    """Claim *host*'s resume lease, finishing it first if the caller is cancelled.

    A cancelled claim can still commit, and nothing would then renew or finish it.
    """
    try:
        return await to_thread_joined(
            host_store.claim_managed_recovery, host, token, lease=MANAGED_RESUME_LEASE
        )
    except asyncio.CancelledError:
        # The claim has finished; finishing its token is a no-op unless it committed.
        try:
            await to_thread_joined(
                host_store.update_managed_recovery,
                host.host_id,
                token,
                finished=True,
                lease=MANAGED_RESUME_LEASE,
            )
        except Exception:
            _logger.warning("Failed to finish a cancelled resume claim", exc_info=True)
        raise


async def _resumable_host(
    host_store: HostStore, host_id: str, config: ManagedSandboxDeployment
) -> tuple[Host, SandboxHostLauncher, str] | None:
    """Read the host, its provider-matched launcher and sandbox, or ``None`` if it can't resume.

    The launcher is missing when the config dropped or the provider changed; a
    non-resumable provider (e.g. Modal) falls through to a fresh relaunch.
    """
    host = await asyncio.to_thread(host_store.get_host, host_id)
    if host is None:
        return None
    launcher = _launcher_for_teardown(host, config)
    if launcher is None or not launcher.capabilities.resume_stopped or host.sandbox_id is None:
        return None
    return host, launcher, host.sandbox_id


def _wake_prepares_workspace(provider: str | None) -> bool:
    """Whether a wake of *provider*'s sandbox sets up the waking session's workspace.

    Agent-sandbox recreates its Pod and may lose HOME. Other resumable providers
    retain their filesystem and do not need workspace prep. Runner classification
    is separate: it depends on the launcher's capability, not the provider.
    """
    return provider == "agent_sandbox"


async def _wake_dormant_host(
    launcher: SandboxHostLauncher,
    host: Host,
    host_store: HostStore,
    config: ManagedSandboxDeployment,
    *,
    sandbox_id: str,
    session_id: str | None,
    repos: Sequence[RepoWorkspace],
    on_stage: SandboxStageObserver | None,
    agent_name: str | None,
    slice_key_enabled: bool,
    launch_state: ManagedLaunch | None,
) -> None:
    """Resume *host*'s sandbox, restart its host process and wait for it to register.

    The parameters are :func:`resume_managed_host`'s, for the host and launcher it read.

    :raises SandboxGoneError: When the sandbox generation no longer exists.
    :raises HTTPException: 409 when the owner's credential is missing, 502 when the
        resume or host restart otherwise fails.
    """
    set_session_id = getattr(launcher, "set_session_id", None)
    if set_session_id is not None and session_id is not None:
        set_session_id(session_id)
    workspace_repos = repos if _wake_prepares_workspace(launcher.provider) else ()
    entry = config.recorded(host.sandbox_provider)
    await _select_launch_profile(
        launcher, entry, host.user_id, sandbox_id=sandbox_id, host_id=host.host_id
    )
    workspace_repos = _apply_git_clone_options(launcher, workspace_repos, entry.git_clone)
    _logger.info(
        "Waking dormant managed host %s (sandbox %s, provider %s)",
        host.host_id,
        sandbox_id,
        launcher.provider,
    )
    try:
        await run_launcher_call(launcher.prepare_for_launch, agent_name=agent_name)
        if launcher.capabilities.resume_preserves_host:
            await _resume_preserving_host(
                launcher,
                host,
                host_store,
                sandbox_id=sandbox_id,
                launch_state=launch_state,
            )
            return
        await run_launcher_call(launcher.resume, sandbox_id)
        token = secrets.token_urlsafe(32)
        armed = await asyncio.to_thread(
            host_store.rearm_managed_host,
            host.host_id,
            sandbox_id=sandbox_id,
            expected_updated_at=host.updated_at,
            token=token,
            token_expires_at=now_epoch() + entry.token_ttl_s,
        )
        if armed is None:
            await _settle_stale_wake(launcher, host, host_store, sandbox_id=sandbox_id)
            return
        with _provider_recovery_hint(launch_state, launcher, sandbox_id):
            startup_timer = _HostStartupTimer(on_stage)
            await _start_sandbox_host(
                launcher,
                sandbox_id,
                token=token,
                host_id=host.host_id,
                host_name=host.name,
                server_url=entry.server_url,
                repos=workspace_repos,
                host_config=_with_host_slice_key(
                    entry.host_config, slice_key_enabled, entry.server_url
                ),
                on_stage=startup_timer.on_stage,
                agent_name=agent_name,
            )
            startup_timer.command_returned()
            await _wait_for_host_online(host_store, host.host_id)
            startup_timer.log_online(host.host_id)
    except SandboxGoneError:
        raise
    except Exception as exc:
        # An ordinary failed wake must NOT tear the sandbox down (the volume
        # is the user's); just surface it. Full teardown is handled above.
        if isinstance(exc, HTTPException):
            raise
        if isinstance(exc, OwnerCredentialMissingError):
            raise HTTPException(status_code=409, detail=exc.message) from exc
        message = exc.message if isinstance(exc, click.ClickException) else str(exc)
        raise HTTPException(
            status_code=502, detail=f"managed host wake failed: {message}"
        ) from exc


async def _provider_reports_running(
    launcher: SandboxHostLauncher, host_id: str, sandbox_id: str
) -> bool | None:
    """Preserve unknown status so an unreadable provider cannot authorize a restart."""
    try:
        running = await run_launcher_call(launcher.is_running, sandbox_id)
    except Exception:
        _logger.debug("Sandbox status lookup failed for host %s", host_id, exc_info=True)
        return None
    return running if isinstance(running, bool) else None


async def _resume_preserving_host(
    launcher: SandboxHostLauncher,
    host: Host,
    host_store: HostStore,
    *,
    sandbox_id: str,
    launch_state: ManagedLaunch | None = None,
) -> None:
    """Wake a sandbox whose resume brings its running host back.

    A snapshot thaw (Lambda MicroVMs) restores the ``omnigent host`` process
    still holding the launch token it started with, so this path claims the
    generation WITHOUT rotating that token, resumes the sandbox, and waits for
    the thawed host to re-register. It never calls ``start_host``: a second host
    would race the thawed one. The claim runs before the resume, so a stale
    snapshot (reaped, replaced, or deleted generation) never reaches the
    provider.

    :param launcher: The provider-matched launcher.
    :param host: The host row read under the resume lock.
    :param host_store: Persistent host registrations.
    :param sandbox_id: The active sandbox id to resume.
    :param launch_state: The session's tracker entry, which holds the
        provider's recovery hint while the resumed host registers.
    :raises ValueError: When the host row no longer exists.
    """
    claimed = await asyncio.to_thread(
        host_store.claim_managed_host_resume,
        host.host_id,
        sandbox_id=sandbox_id,
        expected_updated_at=host.updated_at,
    )
    if claimed is None:
        await _settle_stale_wake(launcher, host, host_store, sandbox_id=sandbox_id)
        return
    await run_launcher_call(launcher.resume, sandbox_id)
    with _provider_recovery_hint(launch_state, launcher, sandbox_id):
        await _wait_for_host_online(
            host_store,
            host.host_id,
            observed_after=claimed.updated_at if claimed.status == "online" else None,
        )


async def _settle_stale_wake(
    launcher: SandboxHostLauncher,
    host: Host,
    host_store: HostStore,
    *,
    sandbox_id: str,
) -> None:
    """Release a woken sandbox whose generation claim lost its race.

    The wake's compare-and-update failed, so the row moved on while the wake
    ran. A deleted host leaves the sandbox orphaned, and a replaced generation
    leaves the old sandbox unneeded: both are terminated. A row that still
    names this sandbox was claimed by a concurrent waker and is left alone.

    :param launcher: The provider-matched launcher.
    :param host: The host row the wake read.
    :param host_store: Persistent host registrations.
    :param sandbox_id: The sandbox id the wake targeted.
    :raises ValueError: When the host row no longer exists.
    """
    current = await asyncio.to_thread(host_store.get_host, host.host_id)
    if current is None:
        await _terminate_sandbox_best_effort(
            launcher,
            sandbox_id,
            host_id=host.host_id,
            provider=host.sandbox_provider,
        )
        raise ValueError(f"managed host {host.host_id!r} no longer exists")
    if current.sandbox_id != sandbox_id:
        terminated = await _terminate_sandbox_best_effort(
            launcher,
            sandbox_id,
            host_id=host.host_id,
            provider=host.sandbox_provider,
        )
        if terminated and current.terminating_sandbox_id == sandbox_id:
            await asyncio.to_thread(
                host_store.mark_sandbox_terminated,
                host.host_id,
                sandbox_id=sandbox_id,
            )


async def terminate_managed_host(
    host: Host,
    host_store: HostStore,
    config: ManagedSandboxDeployment | None,
    *,
    keep_if_bound: bool = False,
    capture_logs: bool = False,
) -> None:
    """
    Terminate a managed host's sandbox and delete its host row.

    The latest row is locked and logically deleted before provider termination.
    This removes the host from user-visible reads, revokes its token, and
    serializes teardown with generation replacement. Recorded sandbox ids remain
    on the tombstone until termination succeeds, allowing the reaper to retry
    transient provider failures.

    :param host: The managed host to tear down. Active and pending sandbox ids
        are both terminated when present.
    :param host_store: Store holding the host row.
    :param config: The deployment's current sandbox config (supplies
        the launcher for the provider-side terminate), or ``None``
        when managed hosts are no longer configured.
    :param keep_if_bound: Keep a host other sessions are still bound to.
        Explicit host teardown keeps the unconditional default.
    :param capture_logs: Log the in-sandbox host and runner log tails before
        terminating, e.g. after a client saw the session's turn fail.
    """
    tombstone = await asyncio.to_thread(
        host_store.delete_host,
        host.host_id,
        keep_if_bound=keep_if_bound,
        expected_host=host if keep_if_bound else None,
    )
    if tombstone is None:
        return
    launcher = _launcher_for_teardown(tombstone, config)
    sandbox_ids = dict.fromkeys((tombstone.sandbox_id, tombstone.terminating_sandbox_id))
    for sandbox_id in sandbox_ids:
        if sandbox_id is not None:
            if capture_logs and launcher is not None:
                await _log_sandbox_logs_best_effort(
                    launcher, sandbox_id, host_id=tombstone.host_id
                )
            terminated = await _terminate_sandbox_best_effort(
                launcher,
                sandbox_id,
                host_id=tombstone.host_id,
                provider=tombstone.sandbox_provider,
            )
            if terminated:
                await asyncio.to_thread(
                    host_store.mark_sandbox_terminated,
                    tombstone.host_id,
                    sandbox_id=sandbox_id,
                )


async def release_session_managed_host(
    host_id: str,
    host_store: HostStore,
    config: ManagedSandboxDeployment | None,
    *,
    capture_logs: bool = False,
) -> None:
    """
    Tear down a gone session's managed sandbox unless another session uses it.

    For a session row that was just deleted: a host with no sandbox provider
    (e.g. a laptop) is never touched, and a managed host another session is
    still bound to (e.g. a ``/clear`` continuation) is kept.

    :param host_id: The deleted session's host.
    :param host_store: Store holding the host row.
    :param config: The deployment's sandbox config, or ``None`` (the row is
        still deleted and its token revoked).
    :param capture_logs: Log the sandbox's log tails before terminating.
    """
    host = await asyncio.to_thread(host_store.get_host, host_id, include_deleted=True)
    if host is None or host.sandbox_provider is None:
        return
    await terminate_managed_host(
        host, host_store, config, keep_if_bound=True, capture_logs=capture_logs
    )


async def _sandbox_has_other_users(
    host_id: str, session_id: str, conversation_store: ConversationStore
) -> bool:
    """
    Whether anything but the archived *session_id* may still use *host_id*.

    Only a lone sandbox is stopped: another session bound to the host, or a side
    chat or sub-agent of the session (they run on its runner without a host
    binding), keeps it running whether archived or not. An archived sibling may
    still be inside its Undo grace or finishing its last turn, which only its own
    teardown knows. The session itself must still be archived, since an unarchive
    cannot cancel a teardown that has started.

    Fails closed: a host listing that omits *session_id* (a store that can't list
    a host's sessions) or an unknown archived state counts as in use.
    """
    host_sessions = await asyncio.to_thread(
        conversation_store.list_host_conversation_ids, host_id, limit=2
    )
    if host_sessions != [session_id]:
        return True
    if await asyncio.to_thread(conversation_store.has_runner_dependents, session_id):
        return True
    activity = await asyncio.to_thread(conversation_store.get_session_activity, [session_id])
    row = activity.get(session_id)
    return row is None or row.archived is not True


def archive_stop_policy(
    host: Host, config: ManagedSandboxDeployment
) -> tuple[SandboxHostLauncher, bool, Callable[..., bool] | None] | None:
    """Return the launcher, setting and optional hook when archive may stop this sandbox."""
    launcher = _launcher_for_teardown(host, config)
    if launcher is None or not launcher.capabilities.resume_stopped:
        return None
    configured = config.recorded(host.sandbox_provider).stop_on_archive
    decide = getattr(launcher, "stop_when_archived", None)
    if getattr(decide, "__func__", None) is SandboxLifecycle.stop_when_archived:
        decide = None
    # Only archive runs provider overrides. A restart must allow for either outcome.
    if not configured and decide is None:
        return None
    return launcher, configured, decide


async def stop_archived_session_sandbox(
    conv: Conversation,
    host_store: HostStore,
    conversation_store: ConversationStore,
    config: ManagedSandboxDeployment | None,
) -> bool:
    """
    Best-effort stop of an opted-in archived session's sandbox, keeping it resumable.

    The provider's ``stop_on_archive`` setting, passed through the launcher's
    ``stop_when_archived`` hook, decides. Only the sandbox of a session bound to
    it directly, and used by no other session (see
    :func:`_sandbox_has_other_users`), is stopped; the scheduler's own sessions
    and retained host are skipped. Any failure before the stop leaves it running.

    Nothing holds new work off while the provider stops the sandbox: a session
    unarchived and messaged during that call can start a runner the stop then
    ends. That turn fails, and the session's next message wakes the sandbox
    through the normal wake path, which restores its profile and routing.

    :param conv: The archived session, as re-read by the teardown.
    :param host_store: Store holding the session's host row.
    :param conversation_store: Store used to find other sessions on the host.
    :param config: The deployment's sandbox config, or ``None`` when managed
        hosts are not configured.
    :returns: ``True`` when the provider stopped the sandbox.
    """
    from omnigent.db.db_models import current_workspace_id
    from omnigent.server.scheduled.schedule import continued_sandbox_host_id
    from omnigent.stores.conversation_store import (
        CREATED_BY_SESSION_LABEL_KEY,
        SCHEDULED_TASK_ORIGIN_LABEL_KEY,
    )

    if config is None or conv.host_id is None:
        return False
    try:
        task_id = conv.labels.get(SCHEDULED_TASK_ORIGIN_LABEL_KEY)
        if task_id:
            # Workers inherit provenance but can own independent sandboxes.
            is_worker = bool(
                conv.parent_conversation_id or conv.labels.get(CREATED_BY_SESSION_LABEL_KEY)
            )
            if not is_worker or conv.host_id == continued_sandbox_host_id(
                task_id, current_workspace_id()
            ):
                return False
        host = await asyncio.to_thread(host_store.get_host, conv.host_id)
        if host is None or host.sandbox_id is None:
            return False
        policy = archive_stop_policy(host, config)
        if policy is None:
            return False
        launcher, configured, decide = policy
        set_session_id = getattr(launcher, "set_session_id", None)
        if set_session_id is not None:
            set_session_id(conv.id)
        wanted = (
            configured
            if decide is None
            else await run_launcher_call(decide, owner=host.user_id, configured=configured)
        )
        if not wanted:
            return False
        # After the hook, which may be slow: an unarchive can't cancel a started
        # teardown.
        if await _sandbox_has_other_users(host.host_id, conv.id, conversation_store):
            return False
        try:
            await run_launcher_call(launcher.stop, host.sandbox_id)
        except SandboxCapabilityError:
            _logger.debug(
                "Managed sandbox provider cannot stop sandboxes; leaving archived "
                "session %s's sandbox running",
                conv.id,
                extra={"session_id": conv.id},
            )
            return False
    except Exception:
        _logger.warning(
            "Failed to stop the managed sandbox of archived session %s",
            conv.id,
            exc_info=True,
            extra={"session_id": conv.id},
        )
        return False
    _logger.info(
        "Stopped managed sandbox %s of archived session %s",
        host.sandbox_id,
        conv.id,
        extra={"session_id": conv.id},
    )
    return True


async def _log_sandbox_logs_best_effort(
    launcher: SandboxHostLauncher, sandbox_id: str, *, host_id: str
) -> None:
    """Log a sandbox's host and runner log tails; never raises."""
    try:
        logs = await asyncio.wait_for(
            run_launcher_call(launcher.capture_logs, sandbox_id),
            timeout=SANDBOX_LOG_CAPTURE_TIMEOUT_S,
        )
    except TimeoutError:
        _logger.warning(
            "Timed out after %ss capturing logs from managed sandbox %s for host %s",
            SANDBOX_LOG_CAPTURE_TIMEOUT_S,
            sandbox_id,
            host_id,
        )
        return
    except Exception:  # diagnostics must not block teardown.
        _logger.warning(
            "Failed to capture logs from managed sandbox %s for host %s",
            sandbox_id,
            host_id,
            exc_info=True,
        )
        return
    _logger.error(
        "Managed sandbox %s logs before teardown (host %s):\n%s",
        sandbox_id,
        host_id,
        logs or "<no logs captured>",
    )


async def _terminate_sandbox_best_effort(
    launcher: SandboxHostLauncher | None,
    sandbox_id: str,
    *,
    host_id: str,
    provider: str | None,
) -> bool:
    """Terminate one provider sandbox id without touching its host row."""
    if launcher is None:
        _logger.warning(
            "No launcher available for managed sandbox provider %s; "
            "sandbox %s must be deleted with the provider's own tooling",
            provider,
            sandbox_id,
        )
        return False
    try:
        await run_launcher_call(launcher.terminate, sandbox_id)
        return True
    except Exception:  # provider cleanup must remain best-effort.
        _logger.warning(
            "Failed to terminate managed sandbox %s (provider=%s) for host %s",
            sandbox_id,
            provider,
            host_id,
            exc_info=True,
        )
        return False
