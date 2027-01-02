"""
Azure Container Apps Sandboxes launcher.

Runs managed ``omnigent host`` processes in Azure Container Apps Sandboxes:
microVMs in a *sandbox group* that start from a disk image, run shell commands
over a REST data plane, and suspend and resume from a memory snapshot.

Platform notes that shape this launcher:

- **REST over httpx.** The data plane lives at
  ``https://management.<region>.azuredevcompute.io``. The preview Python SDK
  needs a newer Python than Omnigent supports, so the launcher calls the REST
  API directly and only takes ``azure-identity`` (the ``omnigent[aca]`` extra)
  for tokens.
- **Managed identity.** Tokens come from ``DefaultAzureCredential``, meant for a
  managed identity holding the "Container Apps SandboxGroup Data Owner" role on
  one sandbox group. Omnigent never creates Azure resources; the sandbox group
  is created beforehand (``deploy/aca/README.md``).
- **Disk images.** A sandbox boots from a disk image imported from a container
  image. Unless ``disk_image_id`` is configured, :meth:`prepare` finds or
  imports one for the configured image reference.
- **Idle suspend ignores outbound traffic.** The host's tunnel is outbound, so
  ACA would suspend a busy sandbox. :meth:`keep_alive` runs a trivial exec,
  which counts as activity, and the auto-suspend interval must exceed twice the
  server's keepalive cadence.
- **Memory-preserving resume.** A resumed sandbox may still run the old host,
  holding a stale token. :meth:`start_host` stops it before starting a new one.
- **Environment is readable.** A sandbox's create-time environment can be read
  back, so the launch token travels only in the exec that starts the host.
- **Default-off gate.** New Azure work (launch, resume, exec, keepalive) runs only
  while the ``aca_sandboxes`` release feature is on, read live on each call.
  Stopping, inspecting and deleting sandboxes work either way.
"""

from __future__ import annotations

import hashlib
import json
import math
import os
import re
import shlex
import threading
import time
from collections.abc import Callable, Iterator, Mapping, Sequence
from typing import TYPE_CHECKING, Annotated, Any, ClassVar
from urllib.parse import quote

import click
import httpx
from pydantic import BaseModel, ConfigDict, Field, StringConstraints

from omnigent.host.identity import HOST_ID_ENV_VAR, HOST_NAME_ENV_VAR, HOST_TOKEN_ENV_VAR
from omnigent.onboarding.sandboxes.base import (
    DEFAULT_HOST_IMAGE,
    STOP_PRESERVED_HOST_SCRIPT,
    ExecModelHostLauncher,
    RemoteCommandResult,
    SandboxGoneError,
    resolve_managed_keepalive_interval_s,
)
from omnigent.onboarding.sandboxes.types import SandboxCapabilities
from omnigent.server.feature_flags import Feature, aca_sandboxes_enabled

if TYPE_CHECKING:
    from pathlib import Path

    from omnigent.onboarding.sandboxes.types import RepoWorkspace

PROVIDER: str = "aca"

API_VERSION: str = "2026-09-01-preview"
"""Data-plane API version sent on every request."""

TOKEN_SCOPE: str = "https://dynamicsessions.io/.default"
"""Default OAuth scope of the sandbox data plane, as the 1.0 preview SDK requests.
The published REST spec names ``https://management.azuredevcompute.io/.default``;
``sandbox.aca.token_scope`` overrides it."""

DATA_OWNER_ROLE: str = "Container Apps SandboxGroup Data Owner"
"""Azure role the server's identity needs on the sandbox group."""

DEFAULT_AUTO_SUSPEND_S: int = 1800
"""Idle seconds before ACA suspends a sandbox to a memory snapshot."""

MANAGED_TOKEN_TTL_S: int = 7 * 24 * 3600
"""Launch-token lifetime. Sandboxes have no lifetime cap, so this is policy."""

# Environment fallbacks for every optional config field.
SUBSCRIPTION_ENV_VAR: str = "OMNIGENT_ACA_SUBSCRIPTION_ID"
RESOURCE_GROUP_ENV_VAR: str = "OMNIGENT_ACA_RESOURCE_GROUP"
SANDBOX_GROUP_ENV_VAR: str = "OMNIGENT_ACA_SANDBOX_GROUP"
REGION_ENV_VAR: str = "OMNIGENT_ACA_REGION"
ENDPOINT_ENV_VAR: str = "OMNIGENT_ACA_ENDPOINT"
HOST_IMAGE_ENV_VAR: str = "OMNIGENT_ACA_HOST_IMAGE"
DISK_IMAGE_ID_ENV_VAR: str = "OMNIGENT_ACA_DISK_IMAGE_ID"
SANDBOX_ENV_PASSTHROUGH_ENV_VAR: str = "OMNIGENT_ACA_SANDBOX_ENV"
IDENTITY_CLIENT_ID_ENV_VAR: str = "OMNIGENT_ACA_IDENTITY_CLIENT_ID"
TOKEN_SCOPE_ENV_VAR: str = "OMNIGENT_ACA_TOKEN_SCOPE"

_DEFAULT_CPU_MILLICORES = 2000
_DEFAULT_MEMORY_MIB = 4096
_DEFAULT_DISK_GIB = 40
_REQUEST_TIMEOUT_S = 30.0
# A clone or dependency install runs inside one exec call.
_EXEC_TIMEOUT_S = 15 * 60.0
_CREATE_TIMEOUT_S = 5 * 60.0
_RESUME_TIMEOUT_S = 5 * 60.0
_DISK_IMAGE_TIMEOUT_S = 30 * 60.0
# The import POST answers only once the image is pulled (over a minute for the host image).
_DISK_IMAGE_IMPORT_REQUEST_TIMEOUT_S = 15 * 60.0
_POLL_INITIAL_S = 1.0
_POLL_MAX_S = 10.0
_RETRY_STATUSES = frozenset({429, 502, 503, 504})
_MAX_RETRIES = 3
_ERROR_SNIPPET_CHARS = 1024
# Bounds the disk-image search a launch may do before asking for disk_image_id.
_MAX_DISK_IMAGE_PAGES = 5
_MAX_DISK_IMAGES_SCANNED = 500

_RUNNING_STATES = frozenset({"running"})
# Idle is the auto-suspended state; Stopped is an explicit stop.
_SUSPENDED_STATES = frozenset({"stopped", "idle"})
_TRANSITIONAL_STATES = frozenset({"creating", "stopping"})
_FAILED_STATES = frozenset({"stopfailed", "failed"})

_IMAGE_LABEL = "omnigent-image"
_HOST_LABEL = "omnigent-host"
_LABEL_VALUE_RE = re.compile(r"[^a-z0-9-]+")

# Env names the launcher owns: a passthrough naming one would leak into the
# readable create-time environment or clobber the per-launch identity.
_RESERVED_ENV_NAMES: frozenset[str] = frozenset(
    {HOST_ID_ENV_VAR, HOST_NAME_ENV_VAR, HOST_TOKEN_ENV_VAR, "OMNIGENT_SERVER"}
)

_INSTALL_HINT = (
    "The 'aca' sandbox provider needs azure-identity. Install it with "
    "`pip install 'omnigent[aca]'`."
)

# Serializes find-or-import so concurrent first launches import an image once.
_disk_image_lock = threading.Lock()
# (endpoint, sandbox-group path, image ref) -> disk image id found or imported.
_resolved_disk_images: dict[tuple[str, str, str], str] = {}

# Process-wide credentials and connection pools, reused by every launcher the
# server builds; they live as long as the process.
_shared_lock = threading.Lock()
_shared_credentials: dict[str | None, Any] = {}
_shared_http_clients: dict[str, httpx.Client] = {}

_EnvName = Annotated[str, StringConstraints(pattern=r"^[A-Za-z_][A-Za-z0-9_]*$")]


class AcaSandboxConfig(BaseModel):
    """
    The ``sandbox.aca`` server config block.

    Every field is optional; an unset field falls back to its ``OMNIGENT_ACA_*``
    environment variable, then to a default where one exists.

    :param subscription_id: Azure subscription holding the sandbox group.
    :param resource_group: Resource group holding the sandbox group.
    :param sandbox_group: Sandbox group name.
    :param region: Azure region of the sandbox group, e.g. ``"westus3"``.
    :param endpoint: Data-plane base URL override; defaults to
        ``https://management.<region>.azuredevcompute.io``.
    :param image: Container image imported as the disk image; defaults to the
        official host image.
    :param disk_image_id: An existing disk image to boot from; skips the import.
    :param image_pull_identity: ``"system"`` or a user-assigned identity client
        id the sandbox group uses to pull a private image.
    :param identity_client_id: Client id of the user-assigned managed identity
        the server authenticates as.
    :param token_scope: OAuth scope requested for the data plane.
    :param cpu_millicores: vCPU per sandbox in millicores.
    :param memory_mib: Memory per sandbox in MiB.
    :param disk_gib: Disk per sandbox in GiB.
    :param auto_suspend_s: Idle seconds before ACA suspends the sandbox.
    :param env: Server environment variable names copied into each sandbox.
    :param egress_policy: Raw ``egressPolicy`` object passed to sandbox create.
    :param vnet_connection: Name of the sandbox group's VNet connection.
    """

    model_config = ConfigDict(extra="forbid", frozen=True)

    subscription_id: str | None = Field(default=None, min_length=1)
    resource_group: str | None = Field(default=None, min_length=1)
    sandbox_group: str | None = Field(default=None, min_length=1)
    region: str | None = Field(default=None, min_length=1)
    endpoint: str | None = Field(default=None, min_length=1)
    image: str | None = Field(default=None, min_length=1)
    disk_image_id: str | None = Field(default=None, min_length=1)
    image_pull_identity: str | None = Field(default=None, min_length=1)
    identity_client_id: str | None = Field(default=None, min_length=1)
    token_scope: str | None = Field(default=None, min_length=1)
    cpu_millicores: int | None = Field(default=None, gt=0)
    memory_mib: int | None = Field(default=None, gt=0)
    disk_gib: int | None = Field(default=None, gt=0)
    auto_suspend_s: int | None = Field(default=None, gt=0)
    env: tuple[_EnvName, ...] | None = None
    egress_policy: dict[str, Any] | None = None
    vnet_connection: str | None = Field(default=None, min_length=1)


class _AcaAPIError(RuntimeError):
    """A data-plane call failed; the message is safe to show."""

    def __init__(self, message: str, *, status_code: int | None = None) -> None:
        super().__init__(message)
        self.status_code = status_code


class _AcaNotFoundError(_AcaAPIError):
    """The data plane reports that the resource does not exist."""


def _load_credential(client_id: str | None) -> Any:
    """Build ``DefaultAzureCredential``, importing azure-identity lazily."""
    try:
        from azure.identity import DefaultAzureCredential
    except ImportError as exc:
        raise click.ClickException(_INSTALL_HINT) from exc
    if client_id:
        return DefaultAzureCredential(managed_identity_client_id=client_id)
    return DefaultAzureCredential()


def _shared_credential(client_id: str | None) -> Any:
    """One credential per identity, so its token cache survives new launchers."""
    with _shared_lock:
        credential = _shared_credentials.get(client_id)
        if credential is None:
            credential = _shared_credentials[client_id] = _load_credential(client_id)
        return credential


def _shared_http_client(base_url: str) -> httpx.Client:
    """One connection pool per data-plane endpoint, owned by this module."""
    with _shared_lock:
        client = _shared_http_clients.get(base_url)
        if client is None:
            client = _shared_http_clients[base_url] = httpx.Client(
                base_url=base_url, timeout=_REQUEST_TIMEOUT_S
            )
        return client


def _require_workload(action: str) -> None:
    """Refuse new Azure work while the ``aca_sandboxes`` feature is off."""
    if not aca_sandboxes_enabled():
        raise click.ClickException(
            f"Cannot {action}: ACA sandboxes are turned off. Add "
            f"'{Feature.ACA_SANDBOXES.value}' to OMNIGENT_FEATURES to turn them on."
        )


class _AcaClient:
    """Synchronous client for one sandbox group's data plane."""

    def __init__(
        self,
        *,
        http: httpx.Client,
        prefix: str,
        credential: Any,
        scope: str = TOKEN_SCOPE,
    ) -> None:
        self.prefix = prefix
        self._http = http
        self._credential = credential
        self._scope = scope

    def request(
        self,
        method: str,
        path: str,
        *,
        json: object = None,
        content: bytes | None = None,
        params: Mapping[str, str] | None = None,
        timeout: float | None = None,
        retry: bool = True,
        redact: Sequence[str] = (),
    ) -> Any:
        """
        Send one data-plane request and return its decoded JSON body.

        :param method: HTTP method.
        :param path: Path under the sandbox-group prefix, e.g. ``"/sandboxes"``.
        :param json: JSON body, or ``None``.
        :param content: Raw body sent as ``application/octet-stream``.
        :param params: Extra query parameters.
        :param timeout: Read timeout override in seconds.
        :param retry: Retry throttling and gateway errors; leave off for calls
            that are not safe to repeat.
        :param redact: Values the request sent that an error must not echo.
        :returns: The decoded body, or ``None`` when empty.
        :raises _AcaNotFoundError: On HTTP 404.
        :raises _AcaAPIError: On any other failure.
        """
        url = f"{self.prefix}{path}"
        query = {"api-version": API_VERSION, **(params or {})}
        headers = {"Authorization": f"Bearer {self._token()}"}
        if content is not None:
            headers["Content-Type"] = "application/octet-stream"
        attempts = _MAX_RETRIES if retry else 1
        delay = _POLL_INITIAL_S
        for attempt in range(1, attempts + 1):
            try:
                response = self._http.request(
                    method,
                    url,
                    params=query,
                    json=json,
                    content=content,
                    headers=headers,
                    timeout=timeout if timeout is not None else _REQUEST_TIMEOUT_S,
                )
            except httpx.HTTPError as exc:
                if attempt < attempts:
                    time.sleep(delay)
                    delay = min(delay * 2, _POLL_MAX_S)
                    continue
                raise _AcaAPIError(f"aca {method} {path} failed: {exc}") from exc
            if response.status_code in _RETRY_STATUSES and attempt < attempts:
                time.sleep(_retry_after_s(response, delay))
                delay = min(delay * 2, _POLL_MAX_S)
                continue
            return _decode(method, path, response, redact)
        raise AssertionError("unreachable")

    def _token(self) -> str:
        try:
            return str(self._credential.get_token(self._scope).token)
        except Exception as exc:
            raise _AcaAPIError(
                f"could not get an Azure token for {self._scope}: {exc}. The server's "
                f"identity needs the '{DATA_OWNER_ROLE}' role on the sandbox group."
            ) from exc


def _retry_after_s(response: httpx.Response, fallback: float) -> float:
    raw = response.headers.get("Retry-After", "")
    try:
        return min(max(float(raw), 0.0), _POLL_MAX_S)
    except ValueError:
        return fallback


def _error_detail(response: httpx.Response, redact: Sequence[str]) -> str:
    """
    The safe part of an error body: ACA's ``error.code`` and ``error.message``
    when it sends them, else the text. Redacted in full before it is shortened,
    so a cut cannot leave part of a secret behind.
    """
    text = response.text.strip()
    try:
        body = json.loads(text) if text else None
    except ValueError:
        body = None
    error = body.get("error") if isinstance(body, dict) else None
    if isinstance(error, dict):
        text = ": ".join(
            str(error[key]) for key in ("code", "message") if error.get(key) is not None
        )
    for value in redact:
        if value:
            # Also the JSON-escaped form, as a raw body would carry it.
            for form in {value, json.dumps(value)[1:-1]}:
                text = text.replace(form, "[redacted]")
    return text[:_ERROR_SNIPPET_CHARS]


def _decode(method: str, path: str, response: httpx.Response, redact: Sequence[str]) -> Any:
    if response.status_code >= 400:
        snippet = _error_detail(response, redact)
        detail = f": {snippet}" if snippet else ""
        message = f"aca {method} {path} failed with HTTP {response.status_code}{detail}"
        if response.status_code in {401, 403}:
            message += f" (the server's identity needs the '{DATA_OWNER_ROLE}' role)"
        error_cls = _AcaNotFoundError if response.status_code == 404 else _AcaAPIError
        raise error_cls(message, status_code=response.status_code)
    if not response.content:
        return None
    try:
        return response.json()
    except ValueError:
        return None


def _state(sandbox: object) -> str:
    """Lower-cased sandbox state, tolerating a nested ``properties`` object."""
    if not isinstance(sandbox, dict):
        return ""
    value = sandbox.get("state")
    if value is None and isinstance(sandbox.get("properties"), dict):
        value = sandbox["properties"].get("state")
    return str(value or "").lower()


def _disk_image_state(image: Mapping[str, Any]) -> tuple[str, str]:
    """Return a disk image's lower-cased state and error message."""
    status = image.get("status")
    if not isinstance(status, dict):
        status = {}
    return str(status.get("state") or "").lower(), str(status.get("errorMessage") or "")


def _label_value(text: str) -> str:
    value = _LABEL_VALUE_RE.sub("-", text.lower()).strip("-")
    return re.sub(r"-+", "-", value)[:63] or "host"


def _image_label(image_ref: str) -> str:
    return hashlib.sha256(image_ref.encode()).hexdigest()[:32]


def _env_or(value: str | None, env_var: str) -> str | None:
    if value is not None:
        return value
    return os.environ.get(env_var, "").strip() or None


def _sleep_backoff(delay: float, deadline: float) -> float:
    time.sleep(max(min(delay, deadline - time.monotonic()), 0.0))
    return min(delay * 2, _POLL_MAX_S)


class AcaSandboxLauncher(ExecModelHostLauncher):
    """
    Managed-launch :class:`ExecModelHostLauncher` for Azure Container Apps
    Sandboxes.

    :param config: The validated ``sandbox.aca`` block, or ``None`` to read
        everything from the ``OMNIGENT_ACA_*`` environment.
    :param credential: Token credential override; defaults to
        ``DefaultAzureCredential``.
    :param transport: HTTP transport override for tests.
    """

    provider: ClassVar[str] = PROVIDER
    supports_cli_bootstrap: ClassVar[bool] = False
    can_resume: ClassVar[bool] = True

    def __init__(
        self,
        *,
        config: AcaSandboxConfig | None = None,
        credential: Any = None,
        transport: httpx.BaseTransport | None = None,
    ) -> None:
        self._config = config or AcaSandboxConfig()
        self._credential = credential
        self._transport = transport
        self._client: _AcaClient | None = None
        self._disk_image_id: str | None = None

    @property
    def capabilities(self) -> SandboxCapabilities:
        """Managed launch with suspend/resume; no CLI bootstrap in this version."""
        return SandboxCapabilities(
            cli_bootstrap=False,
            managed_launch=True,
            resume_stopped=True,
            programmatic_terminate=True,
            file_copy=True,
            snapshot_restore=True,
            # start_host delegates to the default clone path.
            git_clone_options=True,
        )

    # ── configuration ───────────────────────────────────────

    def _required(self, value: str | None, env_var: str, key: str) -> str:
        resolved = _env_or(value, env_var)
        if not resolved:
            raise click.ClickException(
                f"The 'aca' sandbox provider needs sandbox.aca.{key} (or {env_var})."
            )
        return resolved

    def _auto_suspend_s(self) -> int:
        return self._config.auto_suspend_s or DEFAULT_AUTO_SUSPEND_S

    def _image_ref(self) -> str:
        return _env_or(self._config.image, HOST_IMAGE_ENV_VAR) or DEFAULT_HOST_IMAGE

    def _resolve_sandbox_env(self) -> dict[str, str]:
        """Copy the configured server environment variables, failing loud on gaps."""
        if self._config.env is not None:
            names: Sequence[str] = self._config.env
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
                    f"sandbox env passthrough names '{name}', which is reserved for the "
                    f"launch identity; remove it from sandbox.aca.env / "
                    f"{SANDBOX_ENV_PASSTHROUGH_ENV_VAR}."
                )
            value = os.environ.get(name)
            if value is None:
                raise click.ClickException(
                    f"sandbox env passthrough names '{name}' but it is not set in the "
                    f"server's environment; set it or remove it from sandbox.aca.env / "
                    f"{SANDBOX_ENV_PASSTHROUGH_ENV_VAR}."
                )
            resolved[name] = value
        return resolved

    def _aca(self) -> _AcaClient:
        if self._client is None:
            subscription = self._required(
                self._config.subscription_id, SUBSCRIPTION_ENV_VAR, "subscription_id"
            )
            resource_group = self._required(
                self._config.resource_group, RESOURCE_GROUP_ENV_VAR, "resource_group"
            )
            group = self._required(
                self._config.sandbox_group, SANDBOX_GROUP_ENV_VAR, "sandbox_group"
            )
            endpoint = _env_or(self._config.endpoint, ENDPOINT_ENV_VAR)
            if endpoint is None:
                region = self._required(self._config.region, REGION_ENV_VAR, "region")
                endpoint = f"https://management.{region}.azuredevcompute.io"
            endpoint = endpoint.rstrip("/")
            credential = self._credential
            if credential is None:
                credential = _shared_credential(
                    _env_or(self._config.identity_client_id, IDENTITY_CLIENT_ID_ENV_VAR)
                )
            if self._transport is not None:
                http = httpx.Client(
                    base_url=endpoint, timeout=_REQUEST_TIMEOUT_S, transport=self._transport
                )
            else:
                http = _shared_http_client(endpoint)
            prefix = (
                f"/subscriptions/{quote(subscription, safe='')}"
                f"/resourceGroups/{quote(resource_group, safe='')}"
                f"/sandboxGroups/{quote(group, safe='')}"
            )
            self._client = _AcaClient(
                http=http,
                prefix=prefix,
                credential=credential,
                scope=_env_or(self._config.token_scope, TOKEN_SCOPE_ENV_VAR) or TOKEN_SCOPE,
            )
        return self._client

    # ── lifecycle ───────────────────────────────────────────

    def prepare(self) -> None:
        """
        Validate config and credentials and resolve the disk image to boot from.

        :raises click.ClickException: When config is missing or invalid, the
            extra is not installed, the ``aca_sandboxes`` feature is off, or the
            disk image cannot be made ready.
        """
        _require_workload("launch an ACA sandbox")
        floor = math.ceil(2 * resolve_managed_keepalive_interval_s(PROVIDER))
        if self._auto_suspend_s() < floor:
            raise click.ClickException(
                f"sandbox.aca.auto_suspend_s ({self._auto_suspend_s()}) must be at least "
                f"{floor}s, twice the managed keepalive interval: ACA ignores the host's "
                "outbound tunnel when it decides a sandbox is idle."
            )
        self._resolve_sandbox_env()
        self._aca()
        self._disk_image_id = self._resolve_disk_image()

    def _resolve_disk_image(self) -> str:
        configured = _env_or(self._config.disk_image_id, DISK_IMAGE_ID_ENV_VAR)
        if configured:
            return configured
        client = self._aca()
        image_ref = self._image_ref()
        key = (str(client._http.base_url), client.prefix, image_ref)
        with _disk_image_lock:
            cached = _resolved_disk_images.get(key)
            if cached is not None:
                try:
                    return self._wait_for_disk_image(client, cached, image_ref)
                except click.ClickException:
                    # Deleted (ACA expires imported images) or failed: look again.
                    _resolved_disk_images.pop(key, None)
            image_id = self._find_or_import_disk_image(client, image_ref)
            _resolved_disk_images[key] = image_id
            return image_id

    def _find_or_import_disk_image(self, client: _AcaClient, image_ref: str) -> str:
        label = _image_label(image_ref)
        try:
            for image in self._list_disk_images(client, image_ref):
                labels = image.get("labels") or {}
                if labels.get(_IMAGE_LABEL) != label:
                    continue
                state, _ = _disk_image_state(image)
                if state == "failed":
                    continue
                image_id = str(image["id"])
                click.echo(f"▸ Using ACA disk image '{image_id}' for {image_ref}")
                return self._wait_for_disk_image(client, image_id, image_ref)
            click.echo(f"▸ Importing {image_ref} as an ACA disk image (one-time)")
            source: dict[str, Any] = {"kind": "registry", "imageUrl": image_ref}
            if self._config.image_pull_identity:
                source["managedIdentityClientId"] = self._config.image_pull_identity
            created = client.request(
                "POST",
                "/diskimages",
                json={"source": source, "labels": {_IMAGE_LABEL: label}},
                timeout=_DISK_IMAGE_IMPORT_REQUEST_TIMEOUT_S,
                retry=False,
            )
        except _AcaAPIError as exc:
            raise click.ClickException(f"Could not prepare an ACA disk image: {exc}") from exc
        if not isinstance(created, dict) or not created.get("id"):
            raise click.ClickException("ACA disk image import returned no id")
        return self._wait_for_disk_image(client, str(created["id"]), image_ref)

    def _list_disk_images(self, client: _AcaClient, image_ref: str) -> Iterator[dict[str, Any]]:
        """Yield the group's disk images, up to a fixed budget of pages and images."""
        page = client.request("GET", "/diskimages")
        pages = scanned = 0
        while True:
            pages += 1
            items = page if isinstance(page, list) else (page or {}).get("value", [])
            for item in items:
                scanned += 1
                if isinstance(item, dict) and item.get("id"):
                    yield item
            next_link = page.get("nextLink") if isinstance(page, dict) else None
            if not next_link:
                return
            if pages >= _MAX_DISK_IMAGE_PAGES or scanned >= _MAX_DISK_IMAGES_SCANNED:
                raise click.ClickException(
                    f"Searched {scanned} ACA disk images without finding one for "
                    f"{image_ref}; set sandbox.aca.disk_image_id (or "
                    f"{DISK_IMAGE_ID_ENV_VAR}) to the disk image to boot from."
                )
            # nextLink is absolute; only its query (the continuation) is reused.
            next_url = httpx.URL(next_link)
            page = client.request(
                "GET",
                "/diskimages",
                params={k: v for k, v in next_url.params.items() if k != "api-version"},
            )

    def _wait_for_disk_image(self, client: _AcaClient, image_id: str, image_ref: str) -> str:
        deadline = time.monotonic() + _DISK_IMAGE_TIMEOUT_S
        delay = _POLL_INITIAL_S
        while True:
            try:
                image = client.request("GET", f"/diskimages/{quote(image_id, safe='')}")
            except _AcaAPIError as exc:
                raise click.ClickException(
                    f"Could not read ACA disk image '{image_id}': {exc}"
                ) from exc
            state, error = _disk_image_state(image or {})
            if state == "ready":
                return image_id
            if state == "failed":
                raise click.ClickException(
                    f"ACA disk image import of {image_ref} failed: {error or 'no detail'}"
                )
            if time.monotonic() >= deadline:
                raise click.ClickException(
                    f"ACA disk image '{image_id}' for {image_ref} was not ready after "
                    f"{int(_DISK_IMAGE_TIMEOUT_S)}s (state {state or 'unknown'}); set "
                    "sandbox.aca.disk_image_id once it finishes."
                )
            delay = _sleep_backoff(delay, deadline)

    def provision(self, name: str) -> str:
        """
        Create a sandbox from the disk image and wait until it runs.

        :param name: Label for the sandbox, e.g. ``"managed-a1b2c3d4"``.
        :returns: The ACA sandbox id.
        :raises click.ClickException: When creation fails or times out, or the
            ``aca_sandboxes`` feature is off.
        """
        _require_workload("create an ACA sandbox")
        if self._disk_image_id is None:
            self._disk_image_id = self._resolve_disk_image()
        cpu = self._config.cpu_millicores or _DEFAULT_CPU_MILLICORES
        memory = self._config.memory_mib or _DEFAULT_MEMORY_MIB
        disk = self._config.disk_gib or _DEFAULT_DISK_GIB
        body: dict[str, Any] = {
            "sourcesRef": {"diskImage": {"id": self._disk_image_id}},
            "resources": {"cpu": f"{cpu}m", "memory": f"{memory}Mi", "disk": f"{disk}Gi"},
            "lifecycle": {
                "autoSuspendPolicy": {
                    "enabled": True,
                    "interval": self._auto_suspend_s(),
                    "mode": "Memory",
                }
            },
            "labels": {_HOST_LABEL: _label_value(name)},
        }
        env = self._resolve_sandbox_env()
        if env:
            body["environment"] = env
        if self._config.egress_policy is not None:
            body["egressPolicy"] = self._config.egress_policy
        if self._config.vnet_connection:
            body["vnetConnectionName"] = self._config.vnet_connection
        click.echo(f"▸ Creating ACA sandbox for '{name}'")
        try:
            created = self._aca().request(
                "POST", "/sandboxes", json=body, retry=False, redact=tuple(env.values())
            )
        except _AcaAPIError as exc:
            raise click.ClickException(f"ACA sandbox creation failed: {exc}") from exc
        sandbox_id = created.get("id") if isinstance(created, dict) else None
        if not isinstance(sandbox_id, str) or not sandbox_id:
            raise click.ClickException("ACA sandbox creation returned no sandbox id")
        try:
            self._wait_for_running(sandbox_id, _CREATE_TIMEOUT_S)
        except click.ClickException:
            self._delete_quietly(sandbox_id)
            raise
        click.echo(f"  → created {sandbox_id}")
        return sandbox_id

    def _get(self, sandbox_id: str) -> dict[str, Any]:
        sandbox = self._aca().request("GET", f"/sandboxes/{quote(sandbox_id, safe='')}")
        return sandbox if isinstance(sandbox, dict) else {}

    def _wait_for_running(self, sandbox_id: str, timeout_s: float) -> None:
        deadline = time.monotonic() + timeout_s
        delay = _POLL_INITIAL_S
        state = ""
        while True:
            try:
                state = _state(self._get(sandbox_id))
            except _AcaNotFoundError as exc:
                raise SandboxGoneError(f"ACA sandbox '{sandbox_id}' no longer exists") from exc
            except _AcaAPIError as exc:
                raise click.ClickException(
                    f"Could not read ACA sandbox '{sandbox_id}': {exc}"
                ) from exc
            if state in _RUNNING_STATES:
                return
            if state in _FAILED_STATES:
                raise click.ClickException(f"ACA sandbox '{sandbox_id}' is {state}")
            if time.monotonic() >= deadline:
                raise click.ClickException(
                    f"ACA sandbox '{sandbox_id}' did not reach Running within "
                    f"{int(timeout_s)}s (state {state or 'unknown'})"
                )
            delay = _sleep_backoff(delay, deadline)

    def _delete_quietly(self, sandbox_id: str) -> None:
        try:
            self.terminate(sandbox_id)
        except click.ClickException as exc:
            click.echo(
                f"  → warning: could not delete ACA sandbox '{sandbox_id}': {exc}", err=True
            )

    def terminate(self, sandbox_id: str) -> None:
        """Delete the sandbox; an already-absent sandbox counts as deleted."""
        try:
            self._aca().request("DELETE", f"/sandboxes/{quote(sandbox_id, safe='')}")
        except _AcaNotFoundError:
            return
        except _AcaAPIError as exc:
            raise click.ClickException(
                f"Could not delete ACA sandbox '{sandbox_id}': {exc}"
            ) from exc

    def stop(self, sandbox_id: str) -> None:
        """Stop the sandbox, keeping it for :meth:`resume`."""
        try:
            if _state(self._get(sandbox_id)) in _SUSPENDED_STATES | {"stopping"}:
                return
            self._aca().request("POST", f"/sandboxes/{quote(sandbox_id, safe='')}/stop")
        except _AcaNotFoundError as exc:
            raise SandboxGoneError(f"ACA sandbox '{sandbox_id}' no longer exists") from exc
        except _AcaAPIError as exc:
            raise click.ClickException(
                f"Could not stop ACA sandbox '{sandbox_id}': {exc}"
            ) from exc

    def resume(self, sandbox_id: str) -> None:
        """Resume a stopped or suspended sandbox under the same id."""
        _require_workload("resume an ACA sandbox")
        click.echo(f"▸ Resuming ACA sandbox '{sandbox_id}'")
        quoted = quote(sandbox_id, safe="")
        deadline = time.monotonic() + _RESUME_TIMEOUT_S
        delay = _POLL_INITIAL_S
        try:
            while True:
                state = _state(self._get(sandbox_id))
                if state in _RUNNING_STATES:
                    return
                if state not in _TRANSITIONAL_STATES or time.monotonic() >= deadline:
                    break
                delay = _sleep_backoff(delay, deadline)
            if state in _FAILED_STATES:
                raise click.ClickException(
                    f"ACA sandbox '{sandbox_id}' is {state}; it cannot be resumed in place."
                )
            if state not in _SUSPENDED_STATES:
                raise click.ClickException(
                    f"ACA sandbox '{sandbox_id}' is in state {state or 'unknown'!r}; "
                    "it cannot be safely resumed in place."
                )
            self._aca().request("POST", f"/sandboxes/{quoted}/resume", retry=False)
        except _AcaNotFoundError as exc:
            raise SandboxGoneError(f"ACA sandbox '{sandbox_id}' no longer exists") from exc
        except _AcaAPIError as exc:
            raise click.ClickException(
                f"Could not resume ACA sandbox '{sandbox_id}': {exc}"
            ) from exc
        self._wait_for_running(sandbox_id, _RESUME_TIMEOUT_S)
        click.echo(f"  → resumed {sandbox_id}")

    def is_running(self, sandbox_id: str) -> bool | None:
        """Report ACA's view of the sandbox: running, suspended, or unknown."""
        try:
            state = _state(self._get(sandbox_id))
        except _AcaNotFoundError:
            return False
        except _AcaAPIError as exc:
            raise click.ClickException(
                f"Could not inspect ACA sandbox '{sandbox_id}': {exc}"
            ) from exc
        if state in _RUNNING_STATES:
            return True
        if state in _SUSPENDED_STATES or state == "stopping":
            return False
        return None

    def keep_alive(self, sandbox_id: str) -> bool:
        """
        Count as activity so ACA does not suspend a sandbox whose host is busy.

        ACA ignores the outbound tunnel when it measures idleness; an exec is
        inbound activity. Soft-fails with a warning. While the ``aca_sandboxes``
        feature is off it makes no call at all.

        :returns: ``True`` when the exec succeeded, else ``False``.
        """
        if not aca_sandboxes_enabled():
            return False
        try:
            result = self.run(sandbox_id, "true", check=False)
        except click.ClickException as exc:
            click.echo(f"  → warning: ACA keepalive for '{sandbox_id}' failed: {exc}", err=True)
            return False
        return result.returncode == 0

    # ── transport ───────────────────────────────────────────

    def run(self, sandbox_id: str, command: str, *, check: bool = True) -> RemoteCommandResult:
        """Run *command* under ``bash -lc`` in the sandbox and capture its output."""
        _require_workload("run a command in an ACA sandbox")
        try:
            result = self._aca().request(
                "POST",
                f"/sandboxes/{quote(sandbox_id, safe='')}/executeShellCommand",
                json={"command": f"bash -lc {shlex.quote(command)}"},
                timeout=_EXEC_TIMEOUT_S,
                retry=False,
            )
        except _AcaNotFoundError as exc:
            raise SandboxGoneError(f"ACA sandbox '{sandbox_id}' no longer exists") from exc
        except _AcaAPIError as exc:
            raise click.ClickException(
                f"Remote command failed to execute on ACA sandbox '{sandbox_id}': {exc}"
            ) from exc
        result = result if isinstance(result, dict) else {}
        exit_code = result.get("exitCode")
        returncode = exit_code if isinstance(exit_code, int) else -1
        stdout = str(result.get("stdout") or "")
        stderr = str(result.get("stderr") or "")
        if check and returncode != 0:
            raise click.ClickException(
                f"Remote command failed on ACA sandbox '{sandbox_id}' (exit {returncode}): "
                f"{command}\n{stderr.strip()[-_ERROR_SNIPPET_CHARS:]}"
            )
        return RemoteCommandResult(returncode=returncode, stdout=stdout, stderr=stderr)

    def put(self, sandbox_id: str, local_path: Path, remote_path: str) -> None:
        """Write a local file to *remote_path*, creating parent directories."""
        _require_workload("upload to an ACA sandbox")
        try:
            written = self._aca().request(
                "POST",
                f"/sandboxes/{quote(sandbox_id, safe='')}/files",
                params={"path": remote_path, "createDirs": "true"},
                content=local_path.read_bytes(),
                timeout=_EXEC_TIMEOUT_S,
            )
        except _AcaNotFoundError as exc:
            raise SandboxGoneError(f"ACA sandbox '{sandbox_id}' no longer exists") from exc
        except _AcaAPIError as exc:
            raise click.ClickException(
                f"File upload to ACA sandbox '{sandbox_id}' failed: {exc}"
            ) from exc
        if isinstance(written, dict) and written.get("success") is False:
            raise click.ClickException(
                f"File upload to ACA sandbox '{sandbox_id}' failed: "
                f"{written.get('error') or 'no detail'}"
            )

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
        """Stop a host a memory-preserving resume kept alive, then start a fresh one."""
        _require_workload("start a host in an ACA sandbox")
        try:
            self.run(
                sandbox_id,
                f"python3 -c {shlex.quote(STOP_PRESERVED_HOST_SCRIPT)}",
                check=False,
            )
        except SandboxGoneError:
            raise
        except click.ClickException as exc:
            click.echo(f"  → warning: could not stop a preserved omnigent host: {exc}", err=True)
        return super().start_host(
            sandbox_id,
            token=token,
            host_id=host_id,
            host_name=host_name,
            server_url=server_url,
            repos=repos,
            host_config=host_config,
            on_stage=on_stage,
        )
