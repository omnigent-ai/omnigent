"""
Daytona sandbox launcher.

Implements the managed-launch subset of
:class:`~omnigent.onboarding.sandboxes.base.SandboxLauncher` for
`Daytona <https://www.daytona.io>`_ sandboxes on the Daytona v2 platform.
This module ships in the OSS build; the Daytona SDK itself is an optional
dependency (``pip install 'omnigent[daytona]'``) imported lazily, so the
provider can be listed and the module probed without it.

Supports both server-managed hosts (``host_type="managed"`` sessions —
``prepare`` / ``provision`` / ``run`` / ``terminate``) and the CLI
bootstrap flow (``omnigent sandbox create`` / ``connect`` — file
shipping via the SDK's filesystem API, foreground attach via a PTY).
The one unimplemented primitive is ``stream_exec``: its only
consumer is the in-sandbox App OAuth login, which requires
local-to-sandbox port forwarding that Daytona doesn't have — the flow
fails fast on :attr:`SandboxLauncher.supports_local_port_forward`
before ``stream_exec`` would ever run.

Platform notes that shape this launcher:

- **A lifetime timer that keepalives push back.** Every v2 sandbox has a
  wall-clock timeout that cannot be disabled (24 hours at most on the
  base plan). Sandboxes are persistent and stop, keeping their disk, when
  it fires: after ``sandbox.daytona.auto_stop_minutes``, or 24 hours when
  that is unset. :meth:`DaytonaSandboxLauncher.keep_alive` re-anchors the
  timer while the runner works, and an idle ``delete`` action
  (``sandbox.daytona.auto_delete_interval``) removes sandboxes that stay
  stopped. Stopped sandboxes start in place; the dead-sandbox relaunch
  path replaces one that was deleted.
- **Creates and starts can wait for capacity.** When no host has room,
  Daytona queues a create or a start, for up to a day by default. Both get
  a shorter limit here, so no sandbox starts long after its caller gave up,
  and a start that is already pending is followed rather than sent again.
- **Registry images are registered first.** v2 creates sandboxes only
  from registered images, so :meth:`DaytonaSandboxLauncher.provision`
  imports the host image under a name derived from its reference; an
  identical import returns the existing image.
- **Workload env rides sandbox creation.** Plaintext values are injected
  as literal ``env``, resolved BY NAME from the server process
  environment (``sandbox.daytona.env`` config /
  :data:`SANDBOX_ENV_PASSTHROUGH_ENV_VAR`) so values never live in the
  server config file. ``sandbox.daytona.secrets`` is the alternative for
  credentials that must not be readable as plaintext in the sandbox:
  Daytona injects placeholders, and its egress proxy substitutes the values
  in HTTPS requests to the secret's allowed domains. Runners also receive
  the proxy and CA settings that clients need for that.
- **No inbound port forwarding.** Daytona preview links expose sandbox
  ports publicly but provide no local→sandbox path, so
  ``supports_local_port_forward`` stays ``False``.
"""

from __future__ import annotations

import codecs
import contextlib
import hashlib
import math
import os
import re
import time
import uuid
from collections.abc import Sequence
from typing import TYPE_CHECKING, Any, ClassVar
from urllib.parse import urlsplit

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

if TYPE_CHECKING:
    from pathlib import Path

    from daytona import DaytonaV2Client
    from daytona.v2 import (
        LifecyclePolicyOptions,
        NetworkPolicyInput,
        PtyConnection,
        SandboxSecretAttachment,
        SandboxWaitState,
    )
    from daytona.v2 import Sandbox as DaytonaSandbox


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
"""Server-process environment variable holding the forward proxy that created
sandboxes send their web traffic through, e.g. ``https://proxy.example.com:3128``.
Daytona v2 refuses credentials in the URL; name a project secret holding them
with :data:`OUTBOUND_PROXY_CREDENTIALS_SECRET_ENV_VAR`. The proxy must be
publicly reachable. It is part of the sandbox's network policy, set at creation;
a resumed sandbox keeps the proxy it was created with."""

OUTBOUND_PROXY_CREDENTIALS_SECRET_ENV_VAR: str = "DAYTONA_OUTBOUND_PROXY_CREDENTIALS_SECRET"
"""Server-process environment variable naming the Daytona project secret that
holds the outbound proxy's ``username:password``. The proxy URL must use
``https`` and the secret's allowed domains must include the proxy host. Unset
uses the proxy without credentials."""

_REGION_ENV_VAR: str = "DAYTONA_TARGET"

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
# workload that builds or tests in-sandbox needs more (units: CPU cores, GiB).
_SANDBOX_CPU: int = 2
_SANDBOX_MEMORY_GIB: int = 4

# Budget for registering the image and creating the sandbox. The first
# import of the ~4 GB host image takes about a minute; later launches find
# the image registered and boot in seconds.
_CREATE_TIMEOUT_S: float = 900.0

# Starting a stopped sandbox restores its persistent disk first, so allow more
# than the SDK's 60-second default.
_RESUME_TIMEOUT_S: float = 900.0

# How long a start may wait for free capacity before Daytona gives up and leaves
# the sandbox stopped. The rest of _RESUME_TIMEOUT_S covers the restore and boot.
_START_QUEUE_TIMEOUT_S: int = 600

# How often to check whether a start sent by another request has ended.
_PENDING_START_CHECK_S: float = 30.0

# The lifetime timer cannot be disabled; 24 hours is the base plan's maximum.
# Used when `auto_stop_minutes` is unset, so an idle sandbox stops a day after
# its last keepalive.
_LIFETIME_MAX_S: int = 24 * 3600

# Delete waits until Daytona reports the sandbox destroyed.
_TERMINATE_TIMEOUT_S: float = 120.0

# Terminate retries when Daytona reports a state-change conflict (e.g.
# a deletion another cleanup path already started). 3 attempts × 2 s
# covers the observed settle time without stalling best-effort
# teardown callers.
_TERMINATE_CONFLICT_RETRIES: int = 3
_TERMINATE_CONFLICT_BACKOFF_S: float = 2.0

# Daytona image names allow letters, digits, ".", "_" and "-", up to 128 characters.
_IMAGE_NAME_UNSAFE_CHARS = re.compile(r"[^A-Za-z0-9._-]+")
_IMAGE_NAME_REF_MAX_CHARS: int = 100

_STARTING_STATES: frozenset[str] = frozenset({"queued", "creating", "starting"})
_SETTLING_STATES: frozenset[str] = frozenset({"stopping", "pausing"})
_PARKED_STATES: frozenset[str] = frozenset({"stopped", "paused"})
_PARKED_WAIT_TARGETS: tuple[SandboxWaitState, ...] = ("stopped", "paused")


def minimum_auto_stop_minutes() -> int:
    """Return twice the managed keepalive interval, rounded up to whole minutes."""
    return math.ceil(2 * resolve_managed_keepalive_interval_s("daytona") / 60)


def _ensure_sdk() -> None:
    """
    Verify a Daytona SDK with the v2 calls this launcher uses is importable.

    Called at the top of every launcher entry point because the SDK is
    an optional dependency — the base ``omnigent`` install does not
    pull it in. SDK 0.x has no ``daytona.v2``, and SDK 2.x before 2.20
    cannot limit or recognize a queued start, so either gets the install hint.

    :raises click.ClickException: When Daytona SDK 2.20 or later is not installed.
    """
    try:
        from daytona.v2 import QueueTimeoutError  # noqa: F401  # presence probe only
    except ImportError as exc:
        raise click.ClickException(
            "The Daytona SDK 2.20 or later is required for the 'daytona' sandbox "
            "provider. Install it with `pip install 'omnigent[daytona]'`, then set "
            "DAYTONA_API_KEY (create a key at https://app.daytona.com)."
        ) from exc


def _with_runner_proxy_passthrough(env_vars: dict[str, str]) -> dict[str, str]:
    """
    Return *env_vars* with the sandbox proxy and CA variables added to the runner
    env passthrough.

    The in-sandbox host drops ``HTTP(S)_PROXY`` from runner environments
    unless ``OMNIGENT_RUNNER_ENV_PASSTHROUGH`` names them. Daytona sets them
    with an outbound proxy, for traffic its transparent web interception
    does not cover. Harnesses that filter their own environment also need
    the Daytona proxy's CA. Names already configured there keep their order.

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


def _outbound_proxy_policy() -> NetworkPolicyInput | None:
    """
    Build the network policy for the configured outbound proxy.

    :returns: ``{"outbound_proxy": {...}}``, or ``None`` when no proxy is configured.
    :raises click.ClickException: When the proxy URL embeds credentials, or a
        credentials secret is named without a proxy URL.
    """
    url = os.environ.get(OUTBOUND_PROXY_URL_ENV_VAR, "").strip()
    credentials_secret = os.environ.get(OUTBOUND_PROXY_CREDENTIALS_SECRET_ENV_VAR, "").strip()
    if not url:
        if credentials_secret:
            raise click.ClickException(
                f"{OUTBOUND_PROXY_CREDENTIALS_SECRET_ENV_VAR} is set, but "
                f"{OUTBOUND_PROXY_URL_ENV_VAR} is not. Set the proxy URL, or unset both."
            )
        return None
    try:
        parts = urlsplit(url)
        has_credentials = parts.username is not None or parts.password is not None
    except ValueError as exc:
        raise click.ClickException(f"{OUTBOUND_PROXY_URL_ENV_VAR} is not a valid URL.") from exc
    if has_credentials:
        raise click.ClickException(
            f"{OUTBOUND_PROXY_URL_ENV_VAR} embeds credentials, which Daytona v2 refuses. "
            "Store `username:password` in a Daytona project secret whose allowed domains "
            "include the proxy host, set "
            f"{OUTBOUND_PROXY_CREDENTIALS_SECRET_ENV_VAR} to the secret's name, and "
            "remove the credentials from the URL."
        )
    if credentials_secret:
        return {"outbound_proxy": {"url": url, "credentials_secret": credentials_secret}}
    return {"outbound_proxy": {"url": url}}


def registered_image_name(image_ref: str, region: str | None) -> str:
    """
    Return the Daytona image name a registry reference is registered under.

    The readable part keeps the dashboard legible; the hash separates
    references and regions that sanitize to the same text.

    :param image_ref: Registry image reference, e.g.
        ``"ghcr.io/omnigent-ai/omnigent-host:v0.27.0"``.
    :param region: Region the image is registered in, or ``None`` for the
        project default.
    :returns: A name such as
        ``"omnigent-ghcr.io-omnigent-ai-omnigent-host-v0.27.0-1a2b3c4d5e6f"``.
    """
    digest = hashlib.sha256(f"{region or ''}\n{image_ref}".encode()).hexdigest()[:12]
    readable = _IMAGE_NAME_UNSAFE_CHARS.sub("-", image_ref).strip(".-")
    return f"omnigent-{readable[:_IMAGE_NAME_REF_MAX_CHARS]}-{digest}"


def _unusable_state_error(
    handle: DaytonaSandbox, sandbox_id: str, transition: str
) -> click.ClickException:
    """Explain why a sandbox's state blocks it from being ``transition`` (e.g. ``"stopped"``)."""
    if handle.state == "destroying":
        return click.ClickException(
            f"Daytona sandbox '{sandbox_id}' is being deleted; retry later."
        )
    if handle.state == "destroyed":
        return SandboxGoneError(f"Daytona sandbox '{sandbox_id}' no longer exists")
    reason = handle.error
    reason_suffix = f": {reason}" if reason else ""
    return click.ClickException(
        f"Daytona sandbox '{sandbox_id}' is in state {handle.state!r}{reason_suffix}; "
        f"it cannot be safely {transition}."
    )


def _no_capacity_error(sandbox_id: str) -> click.ClickException:
    """Explain a start that found no free capacity before its queue timeout."""
    return click.ClickException(
        f"Daytona had no free capacity to start sandbox '{sandbox_id}' in time. "
        "Its files are kept; try again later."
    )


def _lifecycle_error(exc: Exception, sandbox_id: str, action: str) -> click.ClickException:
    """
    Map a Daytona error from a lifecycle call to the launcher contract.

    :param exc: The SDK error.
    :param sandbox_id: The sandbox the call acted on.
    :param action: The failed action, e.g. ``"resume"``.
    :returns: :class:`SandboxGoneError` when the sandbox no longer exists,
        else a :class:`click.ClickException` carrying Daytona's reason.
    """
    from daytona import v2

    if isinstance(exc, v2.NotFoundError) or (
        isinstance(exc, v2.SandboxTerminalStateError) and exc.state == "destroyed"
    ):
        return SandboxGoneError(f"Daytona sandbox '{sandbox_id}' no longer exists")
    return click.ClickException(f"Could not {action} Daytona sandbox '{sandbox_id}': {exc}")


def _drive_foreground_pty(connection: PtyConnection, sandbox_id: str) -> int:
    """
    Echo a PTY's output to the local terminal until its command exits.

    :param connection: Connection to a just-started PTY running the command.
    :param sandbox_id: Sandbox the PTY runs in, for error messages.
    :returns: The remote command's exit code.
    :raises click.ClickException: When the connection drops or the command
        ends without reporting an exit code.
    :raises KeyboardInterrupt: Re-raised after stopping the remote
        process when the user detaches with Ctrl-C.
    """
    from daytona import v2

    decoder = codecs.getincrementaldecoder("utf-8")(errors="replace")
    try:
        for chunk in connection:
            click.echo(decoder.decode(chunk), nl=False)
        click.echo(decoder.decode(b"", final=True), nl=False)
        result = connection.handle.wait()
    except KeyboardInterrupt:
        click.echo("\n  → detaching; stopping the remote process")
        connection.handle.kill(signal="TERM", escalate_after=5)
        raise
    except v2.DaytonaError as exc:
        raise click.ClickException(
            f"The PTY session on sandbox '{sandbox_id}' ended without an exit code: {exc}"
        ) from exc
    finally:
        connection.close()
    if result.exit_code is None:
        # A killed or lost process reports no exit code; fail loud
        # rather than inventing a status.
        raise click.ClickException(
            f"The PTY session on sandbox '{sandbox_id}' ended without an exit code "
            f"({result.reason})."
        )
    return int(result.exit_code)


class DaytonaSandboxLauncher(SandboxLauncher):
    """
    :class:`SandboxLauncher` for Daytona v2 sandboxes.

    All transport rides the Daytona SDK's v2 client: ``process.run`` for
    commands, ``fs`` for file shipping, a PTY for the foreground attach,
    and ``create`` / ``delete`` plus ``Sandbox.start`` / ``stop`` and the
    lifecycle policy for lifecycle. Handles are cached per sandbox id to
    avoid a server round-trip on every primitive.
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
        :param snapshot: Name of an image already registered in the Daytona
            project (``sandbox.daytona.snapshot``), used instead of importing
            a registry image.
        :param env: Optional names of server-process environment
            variables to inject into every sandbox, e.g.
            ``["OPENAI_API_KEY", "GIT_TOKEN"]`` — the server's
            managed-host ``sandbox.daytona.env`` config. ``None``
            resolves :data:`SANDBOX_ENV_PASSTHROUGH_ENV_VAR`
            (comma-separated) and falls back to no injected env.
        :param cpu: Optional CPU cores — the server's
            ``sandbox.daytona.cpu`` config. ``None`` uses
            :data:`_SANDBOX_CPU`.
        :param memory: Optional memory in GiB —
            ``sandbox.daytona.memory``. ``None`` uses
            :data:`_SANDBOX_MEMORY_GIB`.
        :param disk: Optional disk in GiB — ``sandbox.daytona.disk``.
            ``None`` leaves Daytona's default.
        :param auto_stop_minutes: Optional minutes without a keepalive
            before Daytona stops a sandbox —
            ``sandbox.daytona.auto_stop_minutes``. ``None`` or ``0`` uses
            the 24-hour lifetime maximum.
        :param auto_delete_interval: Optional minutes a stopped sandbox
            lingers before Daytona deletes it —
            ``sandbox.daytona.auto_delete_interval``. ``None`` never
            deletes; ``0`` deletes when the sandbox stops.
        :param secrets: Optional mapping from sandbox environment variable
            names to existing Daytona project secrets created outside
            Omnigent, e.g. ``{"MY_API_KEY": "MY_API_KEY"}``. The sandbox
            receives only placeholders; Daytona's egress proxy substitutes
            the real values in HTTPS requests to each secret's allowed
            domains, and :meth:`provision` has the host forward the proxy's
            CA variables to runners.
        """
        self._image_ref = image
        self._snapshot = snapshot
        self._env_names = tuple(env) if env is not None else None
        self._cpu = cpu if cpu is not None else _SANDBOX_CPU
        self._memory = memory if memory is not None else _SANDBOX_MEMORY_GIB
        self._disk = disk
        self._auto_stop_minutes = auto_stop_minutes or 0
        self._auto_delete_interval = auto_delete_interval
        self._secrets = dict(secrets) if secrets is not None else None
        self._client: DaytonaV2Client | None = None
        self._sandboxes: dict[str, DaytonaSandbox] = {}

    def _daytona(self) -> DaytonaV2Client:
        """
        Return the (lazily created) Daytona v2 API client.

        The client reads ``DAYTONA_API_KEY`` from the process environment —
        the same 12-factor posture as the Modal launcher's credentials.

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
                    f"{url_var} points at a Daytona other than Daytona Cloud, but "
                    "Omnigent's Daytona provider runs on Daytona Cloud's v2 platform. "
                    "For a self-hosted Daytona, use Omnigent 0.25, the last release on "
                    "Daytona SDK 0.x."
                )
            self._client = daytona.Daytona().v2
        return self._client

    def _resolve(self, sandbox_id: str, *, refresh: bool = False) -> DaytonaSandbox:
        """
        Return the cached handle for *sandbox_id*, looking it up on
        first use.

        :param sandbox_id: Daytona sandbox id.
        :param refresh: Fetch the current provider state even for a cached handle.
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
            from daytona import v2

            try:
                handle = self._daytona().get(sandbox_id)
            except v2.NotFoundError as exc:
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

        :returns: Name → value mapping for ``env`` at creation.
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

    def _stop_after_s(self) -> int:
        """Seconds without a keepalive before Daytona stops a sandbox."""
        return self._auto_stop_minutes * 60 if self._auto_stop_minutes else _LIFETIME_MAX_S

    def _lifecycle_policy(self) -> LifecyclePolicyOptions:
        """
        Build the lifecycle policy for new sandboxes.

        The timeout stops the sandbox once keepalives stop re-anchoring it.
        Daytona's activity clock freezes while a sandbox is stopped, so an
        idle ``delete`` deadline ``auto_delete_interval`` minutes past the
        stop deadline deletes a sandbox that has stayed stopped that long.

        :returns: The ``lifecycle_policy`` create option.
        """
        stop_after_s = self._stop_after_s()
        if self._auto_delete_interval is None:
            # Opt out of an idle action inherited from the project defaults.
            from daytona import v2

            return {
                "timeout_seconds": stop_after_s,
                "on_timeout": "stop",
                "idle_expiry_seconds": v2.DISABLED,
            }
        return {
            "timeout_seconds": stop_after_s,
            "on_timeout": "stop",
            "idle_expiry_seconds": stop_after_s + self._auto_delete_interval * 60,
            "on_idle_timeout": "delete",
        }

    def _secret_attachments(self) -> list[SandboxSecretAttachment] | None:
        """
        Return the configured secrets as v2 attachments, each under its env var name.

        A secret under a variable of its own name is attached by name alone;
        any other variable is sent as the attachment's ``env``.
        """
        if not self._secrets:
            return None
        return [
            {"name": secret_name}
            if env_name == secret_name
            else {"name": secret_name, "env": env_name}
            for env_name, secret_name in self._secrets.items()
        ]

    def _register_image(self, region: str | None) -> str:
        """
        Register the configured registry image and return its Daytona name.

        :param region: Region to register the image in, or ``None`` for the
            project default.
        :returns: The registered image name to create sandboxes from.
        """
        image_ref = self._image_ref or os.environ.get(HOST_IMAGE_ENV_VAR) or DEFAULT_HOST_IMAGE
        name = registered_image_name(image_ref, region)
        click.echo(f"▸ Registering {image_ref} as Daytona image '{name}'")
        # An identical import returns the existing image; a new one
        # waits for Daytona to pull it (about a minute for the host image).
        self._daytona().images.pull(image_ref, name=name, region=region, timeout=_CREATE_TIMEOUT_S)
        return name

    def prepare(self) -> None:
        """
        Local preflight: the Daytona SDK must be installed, an API key
        available, and any outbound proxy setting valid.

        :raises click.ClickException: When the SDK is missing,
            ``DAYTONA_API_KEY`` is not set, or the proxy setting is invalid.
        """
        _ensure_sdk()
        if not os.environ.get("DAYTONA_API_KEY"):
            raise click.ClickException(
                "No Daytona credentials found. Create an API key at "
                "https://app.daytona.com and set DAYTONA_API_KEY."
            )
        _outbound_proxy_policy()

    def provision(self, name: str) -> str:
        """
        Create a new persistent Daytona sandbox from the host image.

        Registers the configured registry image first (an identical import
        returns the existing image), unless ``snapshot`` names an image
        already registered. The lifecycle policy stops the sandbox after
        ``auto_stop_minutes`` (24 hours when unset) without a keepalive and
        deletes it ``auto_delete_interval`` minutes later, if configured.
        With secrets or an outbound proxy configured, runners inherit the
        sandbox's proxy and CA variables.

        :param name: Human-readable label, e.g. ``"managed-a1b2c3d4"``.
            Recorded as a label; the returned id is the canonical
            reference.
        :returns: The sandbox id.
        :raises click.ClickException: When the configuration is invalid or
            Daytona refuses or fails the creation.
        """
        _ensure_sdk()
        from daytona import v2

        network_policy = _outbound_proxy_policy()
        env_vars = self._resolve_sandbox_env()
        if self._secrets or network_policy:
            env_vars = _with_runner_proxy_passthrough(env_vars)
        region = os.environ.get(_REGION_ENV_VAR) or None
        # Omitted rather than None, which would send an explicit "no policy".
        network_options: dict[str, Any] = (
            {"network_policy": network_policy} if network_policy else {}
        )
        deadline = time.monotonic() + _CREATE_TIMEOUT_S
        client = self._daytona()
        try:
            image = self._snapshot or self._register_image(region)
            click.echo(f"▸ Creating Daytona sandbox '{name}' from image '{image}'")
            wait_s = max(1, int(deadline - time.monotonic()))
            handle = client.create(
                image,
                env=env_vars or None,
                labels={"omnigent-name": name},
                resources=v2.Resources(
                    cpu=self._cpu,
                    memory_mib=self._memory * 1024,
                    disk_mib=self._disk * 1024 if self._disk is not None else None,
                ),
                secrets=self._secret_attachments(),
                persistent=True,
                lifecycle_policy=self._lifecycle_policy(),
                region=region,
                wait_seconds=wait_s,
                # Covers the wait for free capacity and the boot.
                create_timeout_seconds=wait_s,
                **network_options,
            )
        except v2.DaytonaError as exc:
            if isinstance(exc, v2.SandboxTerminalStateError):
                self._discard_unstarted(exc.sandbox_id)
            if isinstance(exc, v2.QueueTimeoutError):
                raise click.ClickException(
                    "Daytona had no free capacity for a new sandbox in time; try again later."
                ) from exc
            # SDK boundary: surface the provider's reason (quota, image
            # pull failure, missing secret, …) as the launcher-contract
            # error type so the managed-launch 502 — and a waiting message
            # POST — carries it verbatim instead of a generic "internal error".
            raise click.ClickException(f"Daytona sandbox creation failed: {exc}") from exc
        sandbox_id = str(handle.id)
        if handle.state != "started":
            # Create returns when its wait ends, with the sandbox possibly still queued.
            self._discard_unstarted(sandbox_id)
            raise click.ClickException(
                f"Daytona sandbox '{sandbox_id}' did not start within "
                f"{int(_CREATE_TIMEOUT_S)} seconds (state: {handle.state}). Daytona may "
                "have no free capacity; try again later."
            )
        self._sandboxes[sandbox_id] = handle
        click.echo(f"  → created {sandbox_id}")
        return sandbox_id

    def _discard_unstarted(self, sandbox_id: str) -> None:
        """
        Delete a sandbox whose creation failed, warning if that fails too.

        The caller never learns its id, so nothing else would delete it if it
        started later, and a retry creates another sandbox.

        :param sandbox_id: The sandbox that did not start.
        """
        from daytona import v2

        try:
            self.terminate(sandbox_id)
        except v2.DaytonaError as exc:
            ui.console.print(
                f"  → warning: could not delete sandbox '{sandbox_id}', which did not "
                f"start ({exc}); delete it from the Daytona dashboard.",
                style="omni.warning",
                markup=False,
            )

    def _follow_start(self, handle: DaytonaSandbox, sandbox_id: str) -> bool:
        """
        Wait out a pending start, sent here or by another request; Daytona refuses a second one.

        This waits for longer than :data:`_START_QUEUE_TIMEOUT_S`, so a start sent
        here has left Daytona's queue by the end.

        :param handle: The sandbox handle.
        :param sandbox_id: The sandbox's id, for error messages.
        :returns: ``True`` once the sandbox runs, or ``False`` when the start
            ended without running it, e.g. because a stop cancelled it.
        :raises click.ClickException: When the start found no free capacity, or
            is still pending after :data:`_RESUME_TIMEOUT_S`.
        """
        from daytona import v2

        click.echo("  → waiting for a start that is already pending")
        deadline = time.monotonic() + _RESUME_TIMEOUT_S
        while True:
            with contextlib.suppress(v2.RequestTimeoutError):
                handle.wait(until="started", timeout=_PENDING_START_CHECK_S)
                if not handle.start_pending:
                    return True
            try:
                # The wait only sees the sandbox start; a read also shows a start that ended.
                handle.refresh_data()
            except v2.DaytonaError:
                pass  # The next wait retries it, or raises it if it lasts.
            else:
                if not handle.start_pending:
                    break
            if time.monotonic() >= deadline:
                raise click.ClickException(
                    f"Daytona sandbox '{sandbox_id}' did not start in time and may still be "
                    "starting; try again later."
                )
        if handle.last_error == "QUEUE_TIMEOUT":
            raise _no_capacity_error(sandbox_id)
        return handle.state == "started"

    def _start_existing(self, handle: DaytonaSandbox, sandbox_id: str) -> None:
        """
        Bring a persisted sandbox to ``started`` without conflicting transitions.

        A paused sandbox cold-starts too: its saved processes would include a
        stale host, and the managed resume path starts a fresh one.

        :raises click.ClickException: When the sandbox cannot be started, or
            Daytona has no free capacity for it in time.
        """
        from daytona import v2

        # Checked before the state: a sandbox whose start waits for capacity reads as stopped.
        if handle.start_pending and self._follow_start(handle, sandbox_id):
            handle.reset_idle_timer()
            return
        state = handle.state
        if state == "started":
            return
        if state in _STARTING_STATES:
            click.echo(f"  → waiting for sandbox (state: {state})")
            handle.wait(until="started", timeout=_RESUME_TIMEOUT_S)
            return
        if state in _SETTLING_STATES:
            click.echo(f"  → waiting for sandbox (state: {state})")
            handle.wait(until=_PARKED_WAIT_TARGETS, timeout=_RESUME_TIMEOUT_S)
        elif state not in _PARKED_STATES:
            raise _unusable_state_error(handle, sandbox_id, "resumed in place")
        click.echo(f"  → starting sandbox (state: {state})")
        try:
            handle.start(timeout=_RESUME_TIMEOUT_S, queue_timeout_seconds=_START_QUEUE_TIMEOUT_S)
        except v2.QueueTimeoutError as exc:
            raise _no_capacity_error(sandbox_id) from exc
        except v2.RequestTimeoutError as exc:
            # Refused attempts shorten this wait but not the queue, so the start can outlive
            # it. Follow it: a stop could hit a sandbox that is already booting.
            if not self._follow_start(handle, sandbox_id):
                raise v2.SandboxTerminalStateError(
                    sandbox_id, handle.state, operation="start"
                ) from exc
        except v2.SandboxTerminalStateError:
            raise
        except v2.ConflictError:
            # Another request's start may have been accepted since the read above.
            if not self._follow_start(handle, sandbox_id):
                raise
        # The idle-delete clock froze while stopped; restart it so a resumed
        # sandbox is not deleted before its first keepalive.
        handle.reset_idle_timer()

    def _stop_existing(self, handle: DaytonaSandbox, sandbox_id: str) -> None:
        """Bring a persisted sandbox to a stopped state without deleting it."""
        if handle.start_pending:
            # A stop cancels the start, which would otherwise run the sandbox later.
            click.echo("  → cancelling a pending start")
            handle.stop(timeout=_RESUME_TIMEOUT_S)
            return
        state = handle.state
        if state in _PARKED_STATES:
            return
        if state in _SETTLING_STATES:
            click.echo(f"  → waiting for sandbox (state: {state})")
            handle.wait(until=_PARKED_WAIT_TARGETS, timeout=_RESUME_TIMEOUT_S)
            return
        if state in _STARTING_STATES:
            # Still being created: let that finish first.
            click.echo(f"  → waiting for sandbox (state: {state})")
            handle.wait(until="started", timeout=_RESUME_TIMEOUT_S)
        elif state != "started":
            raise _unusable_state_error(handle, sandbox_id, "stopped")
        handle.stop(timeout=_RESUME_TIMEOUT_S)

    def _extend_lifetime(self, handle: DaytonaSandbox) -> int:
        """
        Restart the stop timer with the sandbox's own length, and the idle-delete clock.

        The idle-delete length was derived from the stop length at creation, so
        a stop length from a since-changed config could outlast it and let Daytona
        delete a running sandbox before it stops. The one exception is a timer
        shorter than twice the current keepalive interval, which would fire
        between keepalives: it is raised to that, and an armed idle timer moves
        by the same amount so it still follows the stop.

        :param handle: A freshly read sandbox handle.
        :returns: The stop timer's length in seconds.
        """
        policy = handle.lifecycle_policy
        own_stop_s = (
            policy.timeout_seconds
            if policy is not None and policy.timeout_seconds
            else self._stop_after_s()
        )
        stop_after_s = max(own_stop_s, minimum_auto_stop_minutes() * 60)
        if stop_after_s > own_stop_s and policy is not None and policy.idle_expiry_seconds:
            handle.update_lifecycle_policy(
                timeout_seconds=stop_after_s,
                idle_expiry_seconds=policy.idle_expiry_seconds + stop_after_s - own_stop_s,
            )
        else:
            handle.update_lifecycle_policy(timeout_seconds=stop_after_s)
        handle.reset_idle_timer()
        return stop_after_s

    def attach(self, sandbox_id: str) -> None:
        """
        Validate access to an existing sandbox, starting it if stopped.

        Unlike Modal (whose terminated sandboxes are gone for good),
        a stopped Daytona sandbox can be restarted — e.g. one whose
        lifetime timer fired — so attach starts it rather than rejecting it.

        :param sandbox_id: The sandbox to attach to.
        :raises click.ClickException: When the sandbox does not exist
            or cannot be started.
        """
        click.echo(f"▸ Reusing existing Daytona sandbox '{sandbox_id}'")
        # _resolve runs first and owns the missing-SDK preflight, so the
        # function-local import below can only succeed.
        handle = self._resolve(sandbox_id, refresh=True)
        from daytona import v2

        try:
            self._start_existing(handle, sandbox_id)
        except v2.DaytonaError as exc:
            # SDK boundary: surface the provider's reason (e.g. a
            # sandbox stuck in the error state) through the launcher
            # contract instead of a raw SDK traceback.
            raise click.ClickException(
                f"Could not attach to Daytona sandbox '{sandbox_id}': {exc}"
            ) from exc

    def prepare_connect(self, sandbox_id: str) -> None:
        """
        Start a sandbox its lifetime timer stopped and restart the timer.

        ``connect`` runs commands in the sandbox (the host-name edit, then
        ``omnigent host``), which Daytona refuses while it is stopped.
        Reconnecting a CLI sandbox also gives it another full lifetime.

        :param sandbox_id: The sandbox ``connect`` targets.
        :raises click.ClickException: When the sandbox does not exist or
            cannot be started.
        """
        # _resolve runs first and owns the missing-SDK preflight, so the
        # function-local import below can only succeed.
        handle = self._resolve(sandbox_id, refresh=True)
        from daytona import v2

        try:
            self._start_existing(handle, sandbox_id)
        except v2.DaytonaError as exc:
            raise click.ClickException(
                f"Could not start Daytona sandbox '{sandbox_id}': {exc}"
            ) from exc
        self.keep_alive(sandbox_id)

    def resume(self, sandbox_id: str) -> None:
        """Start a stopped sandbox without replacing its filesystem."""
        _ensure_sdk()
        from daytona import v2

        try:
            # Always resolve from the provider: managed wake constructs a new
            # launcher, and a cached handle could predate a provider-side delete.
            handle = self._daytona().get(sandbox_id)
            self._sandboxes[sandbox_id] = handle
            click.echo(f"▸ Resuming Daytona sandbox '{sandbox_id}'")
            self._start_existing(handle, sandbox_id)
        except v2.DaytonaError as exc:
            if isinstance(exc, v2.NotFoundError):
                self._sandboxes.pop(sandbox_id, None)
            raise _lifecycle_error(exc, sandbox_id, "resume") from exc

    def stop(self, sandbox_id: str) -> None:
        """Stop a sandbox's compute and keep its filesystem for a later :meth:`resume`."""
        _ensure_sdk()
        from daytona import v2

        try:
            handle = self._daytona().get(sandbox_id)
            self._sandboxes[sandbox_id] = handle
            click.echo(f"▸ Stopping Daytona sandbox '{sandbox_id}'")
            self._stop_existing(handle, sandbox_id)
        except v2.DaytonaError as exc:
            if isinstance(exc, v2.NotFoundError):
                self._sandboxes.pop(sandbox_id, None)
            raise _lifecycle_error(exc, sandbox_id, "stop") from exc

    def keep_alive(self, sandbox_id: str) -> bool | None:
        """
        Keep the host alive across idle gaps between turns.

        Restarts the sandbox's stop timer with the length it was created with
        (``auto_stop_minutes``, 24 hours when unset) and its idle-delete clock,
        so a later config change applies only to new sandboxes. A timer shorter
        than twice the keepalive interval is raised to that. Soft-fail per
        the launcher contract: a rejected call warns rather than aborting.

        :param sandbox_id: The sandbox to extend.
        :returns: ``False`` when the provider rejected the call, else ``None``.
        """
        # _resolve runs first and owns the missing-SDK preflight, so the
        # function-local import below can only succeed.
        handle = self._resolve(sandbox_id, refresh=True)
        from daytona import v2

        try:
            stop_after_s = self._extend_lifetime(handle)
        except v2.DaytonaError as exc:
            ui.console.print(
                f"  → warning: could not keep sandbox '{sandbox_id}' alive ({exc}); "
                "the sandbox may stop before the next keepalive.",
                style="omni.warning",
                markup=False,
            )
            return False
        click.echo(f"  → sandbox stops {stop_after_s // 60} minutes after this keepalive")
        return None

    def run(self, sandbox_id: str, command: str, *, check: bool = True) -> RemoteCommandResult:
        """
        Run a shell command in the sandbox and capture its output.

        :param sandbox_id: Target sandbox.
        :param command: Shell command to execute remotely.
        :param check: When ``True``, raise on a non-zero or missing exit code.
        :returns: Exit code (``-1`` when the process reported none, e.g.
            killed by a signal) plus captured stdout and stderr.
        :raises click.ClickException: If the command cannot run, or *check*
            is ``True`` and it fails.
        """
        handle = self._resolve(sandbox_id)
        from daytona import v2

        try:
            result = handle.process.run(command)
        except v2.DaytonaError as exc:
            # SDK boundary: a stopped/deleted sandbox or toolbox outage
            # must surface its provider reason through the launcher
            # contract, not as a raw SDK exception the managed flow
            # reports as "internal error".
            raise click.ClickException(
                f"Remote command failed to execute on sandbox '{sandbox_id}': {exc}"
            ) from exc
        for line in (result.output or "").splitlines():
            if line.strip():
                click.echo(line)
        returncode = result.exit_code if result.exit_code is not None else -1
        if check and returncode != 0:
            status = f"exit {returncode}" if result.exit_code is not None else result.reason
            raise click.ClickException(
                f"Remote command failed on sandbox '{sandbox_id}' ({status}): {command}"
            )
        return RemoteCommandResult(
            returncode=returncode, stdout=result.stdout, stderr=result.stderr
        )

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
        from daytona import v2

        try:
            handle.fs.upload_file(str(local_path), remote_path)
        except v2.DaytonaError as exc:
            # SDK boundary: a stopped sandbox or toolbox outage must
            # surface its provider reason through the launcher contract.
            raise click.ClickException(
                f"File upload to sandbox '{sandbox_id}' failed: {exc}"
            ) from exc

    def exec_foreground(self, sandbox_id: str, command: str) -> int:
        """
        Run *command* in the sandbox over a PTY, echoing its output to
        the local terminal until it exits; Ctrl-C stops the remote
        process and re-raises.

        ``connect`` starts a stopped sandbox first, through
        :meth:`prepare_connect`. The PTY sets ``TERM=xterm-256color``, which
        native harnesses that spawn tmux need.

        :param sandbox_id: Target sandbox.
        :param command: Shell command to execute remotely, e.g.
            ``"omnigent host --server https://…"``.
        :returns: The remote command's exit code.
        :raises click.ClickException: When the PTY cannot be opened or it
            ends without an exit code.
        :raises KeyboardInterrupt: Re-raised after stopping the remote
            process when the user detaches with Ctrl-C.
        """
        # _resolve runs first and owns the missing-SDK preflight, so the
        # function-local import below can only succeed.
        handle = self._resolve(sandbox_id)
        from daytona import v2

        try:
            # A fresh name per call lets connect be re-run after a detach.
            connection = handle.pty.attach(
                command,
                name=f"oa-foreground-{uuid.uuid4().hex[:8]}",
                keep_logs="on_exit_ttl",
            )
        except v2.DaytonaError as exc:
            raise click.ClickException(
                f"Could not open a PTY session on sandbox '{sandbox_id}': {exc}"
            ) from exc
        return _drive_foreground_pty(connection, sandbox_id)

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
        Delete a sandbox, releasing its compute and disk.

        Idempotent from the caller's perspective: a sandbox that no
        longer exists is treated as success — the desired end state
        holds. A delete that races another state change (Daytona
        reports a conflict when two cleanup paths overlap) is retried
        briefly; a deletion already in flight resolves to not-found on
        a later attempt.

        :param sandbox_id: The sandbox to delete.
        :raises daytona.v2.DaytonaError: When the delete still conflicts
            after the retries or fails otherwise (callers in the managed
            teardown path are best-effort and log it).
        """
        _ensure_sdk()
        from daytona import v2

        # Hand-rolled bounded retry on purpose: the retry condition is
        # one provider-specific exception in one place, and tenacity is
        # not an omnigent dependency — pulling it in for a 3-iteration
        # loop fails the cost/benefit test.
        for attempt in range(_TERMINATE_CONFLICT_RETRIES):
            try:
                self._daytona().delete(sandbox_id, timeout=_TERMINATE_TIMEOUT_S)
                break
            except v2.NotFoundError:
                break
            except v2.ConflictError:
                if attempt == _TERMINATE_CONFLICT_RETRIES - 1:
                    raise
                time.sleep(_TERMINATE_CONFLICT_BACKOFF_S)
        self._sandboxes.pop(sandbox_id, None)
