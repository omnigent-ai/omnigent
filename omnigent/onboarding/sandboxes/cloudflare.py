"""Cloudflare Containers managed sandbox launcher.

Cloudflare Containers are started from inside a Worker, through a Durable
Object, and have no control-plane SDK for Python. The server therefore talks
HTTPS to a small authenticated Worker (the *controller*, deployed from
``deploy/cloudflare-sandbox``), which owns one container per managed host. The
container boots straight into ``omnigent host`` and dials back to the server.

This is a managed-only, entrypoint-as-host launcher: it exposes no remote exec
and none of the ``omnigent sandbox create`` CLI bootstrap primitives, and it
needs no provider SDK extra.

The controller credential is read from the server process environment. The
launch token and any configured environment values travel in the body of the
start request and are handed to the container; the controller does not store
them.
"""

from __future__ import annotations

import json
import logging
import os
import re
import uuid
from collections.abc import Callable, Sequence
from typing import Any, ClassVar
from urllib.parse import urlsplit

import click
import httpx

from omnigent.onboarding.sandboxes.base import SandboxHostLauncher
from omnigent.onboarding.sandboxes.types import RepoWorkspace, SandboxCapabilities

_logger = logging.getLogger(__name__)

API_TOKEN_ENV_VAR: str = "CLOUDFLARE_SANDBOX_API_TOKEN"
"""Environment variable containing the controller's bearer token."""

CONTROLLER_URL_ENV_VAR: str = "CLOUDFLARE_SANDBOX_CONTROLLER_URL"
"""Controller URL used when the launcher is built without one."""

DEFAULT_REQUEST_TIMEOUT_S: int = 60
# The container stops itself when keepalives stop arriving, so the token only
# has to outlive one continuous run of a host.
MANAGED_TOKEN_TTL_S: int = 7 * 24 * 3600

# Cloudflare's edge refuses some default client signatures before a request
# reaches the Worker, so every call names this client.
_USER_AGENT = "omnigent-cloudflare-sandbox"
# Omnigent gives a failure hint about a second; ask the controller with less.
_HINT_TIMEOUT_S = 0.8
_ENV_NAME_RE = re.compile(r"[A-Za-z_][A-Za-z0-9_]*")
_SANDBOX_ID_RE = re.compile(r"cf-[0-9a-f]{32}")
_LOOPBACK_HOSTS = frozenset({"localhost", "127.0.0.1", "::1"})
_MAX_ERROR_DETAIL_CHARS = 512

_HINTS: dict[str, str] = {
    "reserved": "The Cloudflare container has not been started yet.",
    "starting": (
        "The Cloudflare container is still starting; a first start after a "
        "deploy pulls the image and can take a minute."
    ),
    "running": (
        "The Cloudflare container is running but its host has not connected. "
        "Check that the container can reach sandbox.server_url."
    ),
    "stopped": "The Cloudflare container stopped before its host connected{reason}.",
    "failed": "The Cloudflare container failed before its host connected{reason}.",
    "terminated": "The Cloudflare container for this host has been released.",
    "absent": "The Cloudflare controller has no record of this host.",
}


class CloudflareControlError(click.ClickException):
    """A request to the Cloudflare sandbox controller failed."""

    def __init__(self, message: str, *, status_code: int | None = None) -> None:
        super().__init__(message)
        self.status_code = status_code


class CloudflareSandboxLauncher(SandboxHostLauncher):
    """Launch one Cloudflare container per managed Omnigent host."""

    provider: ClassVar[str] = "cloudflare"

    def __init__(
        self,
        *,
        controller_url: str | None = None,
        api_token_env: str = API_TOKEN_ENV_VAR,
        request_timeout_s: float = DEFAULT_REQUEST_TIMEOUT_S,
        env: Sequence[str] | None = None,
        _transport: httpx.BaseTransport | None = None,
    ) -> None:
        configured = controller_url or os.environ.get(CONTROLLER_URL_ENV_VAR)
        # Unset is reported on first use, so the registry can still build the
        # launcher to read its capabilities.
        self.controller_url = _normalize_controller_url(configured) if configured else None
        self.api_token_env = _validate_env_name(api_token_env, field="api_token_env")
        if (
            isinstance(request_timeout_s, bool)
            or not isinstance(request_timeout_s, (int, float))
            or request_timeout_s <= 0
        ):
            raise ValueError("Cloudflare request_timeout_s must be a positive number")
        self.request_timeout_s = float(request_timeout_s)
        self.env = _validate_env_names(env or ())
        self._transport = _transport
        self._secret_values: set[str] = set()

    @property
    def capabilities(self) -> SandboxCapabilities:
        return SandboxCapabilities(
            managed_launch=True,
            programmatic_terminate=True,
        )

    def prepare(self) -> None:
        """Verify the credential and that the controller answers."""
        response = self._request("GET", "/healthz")
        if response.get("ok") is not True:
            raise CloudflareControlError("Cloudflare sandbox controller is not ready")

    def provision(self, name: str) -> str:
        """Reserve an ID; the container is created by :meth:`start_host`.

        The ID is chosen here, so repeating the reservation is harmless, and
        the server can register the launch token against it before any
        container exists.
        """
        del name
        sandbox_id = f"cf-{uuid.uuid4().hex}"
        self._request("POST", "/v1/sandboxes", {"sandbox_id": sandbox_id})
        return sandbox_id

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
        """Start the container; its entrypoint clones the repo and runs the host."""
        if len(repos) > 1:
            raise CloudflareControlError(
                "The 'cloudflare' provider supports at most one repository per session"
            )
        repo = repos[0] if repos else None
        missing_env = [name for name in self.env if name not in os.environ]
        if missing_env:
            names = ", ".join(missing_env)
            raise CloudflareControlError(
                f"configured Cloudflare environment variables are not set: {names}"
            )
        environment = {name: os.environ[name] for name in self.env}
        self._secret_values.update((token, *environment.values()))
        if on_stage is not None:
            on_stage("cloning" if repo is not None else "starting")
        payload: dict[str, object] = {
            "host_id": host_id,
            "host_name": host_name,
            "server_url": server_url,
            "launch_token": token,
            "env": environment,
        }
        if host_config:
            payload["host_config"] = host_config
        if repo is not None:
            payload["repo"] = {"url": repo.url, "branch": repo.branch, "name": repo.repo_name}
        response = self._request(
            "POST", f"/v1/sandboxes/{_checked_sandbox_id(sandbox_id)}/start", payload
        )
        if repo is not None and on_stage is not None:
            on_stage("starting")
        workspace = response.get("workspace")
        if not isinstance(workspace, str) or not workspace:
            raise CloudflareControlError(
                "Cloudflare sandbox controller response is missing string 'workspace'"
            )
        return workspace

    def is_running(self, sandbox_id: str) -> bool | None:
        """Return whether the container runs; ``None`` when the controller cannot say."""
        try:
            running = self._request("GET", f"/v1/sandboxes/{_checked_sandbox_id(sandbox_id)}").get(
                "running"
            )
        except CloudflareControlError:
            return None
        return running if isinstance(running, bool) else None

    def keep_alive(self, sandbox_id: str) -> bool | None:
        """Push the container's idle deadline forward.

        A Cloudflare container stops once its Durable Object has been idle for
        the controller's idle timeout, and the host's outbound tunnel does not
        count as activity. The server's periodic keepalive is what keeps a
        working host up; when it stops, the container is reclaimed.

        :returns: ``True`` when the deadline moved, ``False`` when it did not;
            the reason is logged here, as the keepalive contract asks.
        """
        try:
            running = self._request(
                "POST", f"/v1/sandboxes/{_checked_sandbox_id(sandbox_id)}/keepalive", {}
            ).get("running")
        except CloudflareControlError as error:
            _logger.warning(
                "could not keep Cloudflare sandbox %s alive: %s", sandbox_id, error.message
            )
            return False
        if running is not True:
            _logger.warning(
                "could not keep Cloudflare sandbox %s alive: its container is not running",
                sandbox_id,
            )
            return False
        return True

    def terminate(self, sandbox_id: str) -> None:
        """Release the container; an absent sandbox is success."""
        try:
            self._request("DELETE", f"/v1/sandboxes/{_checked_sandbox_id(sandbox_id)}")
        except CloudflareControlError as error:
            if error.status_code != 404:
                raise

    def host_online_failure_hint(self, sandbox_id: str) -> str | None:
        """Say what the controller knows about a host that has not registered."""
        try:
            record = self._request(
                "GET",
                f"/v1/sandboxes/{_checked_sandbox_id(sandbox_id)}",
                timeout=_HINT_TIMEOUT_S,
            )
        except CloudflareControlError:
            return None
        status = record.get("status")
        template = _HINTS.get(status) if isinstance(status, str) else None
        if template is None:
            return None
        reason = record.get("reason")
        detail = f" ({self._safe_detail(reason)})" if isinstance(reason, str) and reason else ""
        return template.format(reason=detail)

    def _request(
        self,
        method: str,
        path: str,
        payload: dict[str, object] | None = None,
        *,
        timeout: float | None = None,
    ) -> dict[str, Any]:
        if self.controller_url is None:
            raise CloudflareControlError(
                "the Cloudflare sandbox controller URL is not configured; set "
                f"'sandbox.cloudflare.controller_url' or {CONTROLLER_URL_ENV_VAR}"
            )
        headers = {
            "Accept": "application/json",
            "Authorization": f"Bearer {self._api_token()}",
            "User-Agent": _USER_AGENT,
        }
        try:
            # Redirects are not followed, so the token never reaches another origin.
            with httpx.Client(
                base_url=f"{self.controller_url}/",
                timeout=timeout if timeout is not None else self.request_timeout_s,
                transport=self._transport,
                follow_redirects=False,
            ) as client:
                response = client.request(method, path.lstrip("/"), json=payload, headers=headers)
        except (httpx.HTTPError, OSError) as error:
            detail = self._safe_detail(str(error)) or type(error).__name__
            raise CloudflareControlError(
                f"Cloudflare sandbox controller request failed: {detail}"
            ) from None
        try:
            body = response.json()
        except (UnicodeDecodeError, json.JSONDecodeError):
            body = None
        if response.status_code >= 300:
            error_text = body.get("error") if isinstance(body, dict) else None
            detail = self._safe_detail(error_text) if isinstance(error_text, str) else ""
            raise CloudflareControlError(
                f"Cloudflare sandbox controller returned HTTP {response.status_code}"
                + (f": {detail}" if detail else ""),
                status_code=response.status_code,
            )
        if not isinstance(body, dict):
            raise CloudflareControlError(
                "Cloudflare sandbox controller response must be a JSON object"
            )
        return body

    def _safe_detail(self, message: str) -> str:
        for secret in sorted(self._secret_values, key=len, reverse=True):
            if secret:
                message = message.replace(secret, "[redacted]")
                message = message.replace(json.dumps(secret)[1:-1], "[redacted]")
        return message[:_MAX_ERROR_DETAIL_CHARS]

    def _api_token(self) -> str:
        token = (os.environ.get(self.api_token_env) or "").strip()
        if not token:
            raise CloudflareControlError(
                f"environment variable {self.api_token_env!r} must contain the "
                "Cloudflare sandbox controller token"
            )
        self._secret_values.add(token)
        return token


def _normalize_controller_url(value: str) -> str:
    url = value.strip().rstrip("/")
    try:
        parsed = urlsplit(url)
        hostname = parsed.hostname
        _ = parsed.port  # raises ValueError for a port out of range
    except ValueError as error:
        raise ValueError(f"invalid Cloudflare controller_url: {error}") from error
    # Plain HTTP only for a controller on this machine (`wrangler dev`).
    scheme_ok = parsed.scheme == "https" or (
        parsed.scheme == "http" and hostname in _LOOPBACK_HOSTS
    )
    if (
        not scheme_ok
        or not hostname
        or parsed.username is not None
        or parsed.password is not None
        or parsed.query
        or parsed.fragment
    ):
        raise ValueError(
            "Cloudflare controller_url must be an HTTPS URL without credentials, "
            "a query, or a fragment"
        )
    return url


def _validate_env_name(value: str, *, field: str) -> str:
    if not isinstance(value, str) or not _ENV_NAME_RE.fullmatch(value):
        raise ValueError(f"Cloudflare {field} must be an environment variable name")
    return value


def _validate_env_names(values: Sequence[str]) -> tuple[str, ...]:
    result = tuple(_validate_env_name(value, field="env entry") for value in values)
    if len(result) != len(set(result)):
        raise ValueError("Cloudflare env must not contain duplicate names")
    reserved = [name for name in result if name.startswith("OMNIGENT_")]
    if reserved:
        raise ValueError(
            "Cloudflare env must not contain OMNIGENT_ names, which the host "
            f"launch sets itself: {', '.join(reserved)}"
        )
    return result


def _checked_sandbox_id(sandbox_id: str) -> str:
    if not _SANDBOX_ID_RE.fullmatch(sandbox_id):
        raise CloudflareControlError(f"invalid Cloudflare sandbox ID: {sandbox_id!r}")
    return sandbox_id
