"""Administrator-configured MCP services using the shared per-user credential store."""

from __future__ import annotations

import asyncio
import base64
import contextlib
import functools
import hashlib
import logging
import math
import os
import secrets
import ssl
import time
from builtins import ExceptionGroup
from pathlib import Path
from typing import Any, Literal
from urllib.parse import urlencode, urlsplit
from weakref import WeakValueDictionary

import httpx
import yaml
from mcp import ClientSession
from mcp.client.streamable_http import streamable_http_client
from pydantic import BaseModel, ConfigDict, Field, model_validator

from omnigent.entities import ProviderConnection
from omnigent.server.feature_flags import Feature
from omnigent.server.routes.connections_base import ConnectionError, ConnectStart
from omnigent.stores.credential_store.secret_cipher import SecretTooLargeError, build_secret_cipher
from omnigent.stores.credential_store.sqlalchemy_store import CredentialStore

_logger = logging.getLogger(__name__)


@functools.cache
def _bundled_tls_context() -> ssl.SSLContext:
    """The bundled CA store changes only with the package, so one context serves every client."""
    return httpx.create_ssl_context()


async def _tls_context() -> ssl.SSLContext:
    """A verifying context; an operator CA override is reread per client, off the event loop."""
    if os.environ.get("SSL_CERT_FILE") or os.environ.get("SSL_CERT_DIR"):
        return await asyncio.to_thread(httpx.create_ssl_context)
    return _bundled_tls_context()


class McpUpstreamError(ConnectionError):
    """Credential-safe diagnosis of an upstream request failure."""

    def __init__(self, message: str, *, kind: str, status_code: int | None = None) -> None:
        super().__init__(message + " The operation was not retried.")
        self.kind = kind
        self.status_code = status_code


class McpGrantRejectedError(ConnectionError):
    """The provider refused a stored grant, so reconnecting is the only way forward."""


class McpSignInExpiredError(ConnectionError):
    """The user's stored grant was refused and marked signed out; they must sign in again."""

    def __init__(self) -> None:
        super().__init__("MCP sign-in expired; reconnect this account in Settings > MCP")


# A status read waits this long for a refresh, which keeps running if it takes longer.
CONNECTION_CHECK_TIMEOUT_SECONDS = 5.0

# Metadata key of a replica's claim on refreshing a grant, and how long a claim lasts:
# longer than one token exchange, so only a crashed replica's claim ever expires.
REFRESH_CLAIM_KEY = "refresh_claim"
REFRESH_CLAIM_SECONDS = 60.0
# How long a replica waits for another one's refresh, and how often it re-reads.
REFRESH_WAIT_SECONDS = 25.0
REFRESH_POLL_SECONDS = 0.5
# Overall bound on one token exchange, well inside the 60-second refresh claim.
EXCHANGE_TIMEOUT_SECONDS = 30.0
# Metadata keys: a fresh id per grant generation, and the signed-out marker a
# refused grant keeps instead of being deleted.
GRANT_ID_KEY = "grant_id"
SIGNED_OUT_KEY = "signed_out_at"
# Metadata key of the last real use of a grant (connect or execute, never a
# background probe); the grant sweep only refreshes expired grants used lately.
LAST_USED_KEY = "last_used_at"
# A fresher stamp than this is left alone, so real use writes at most hourly.
LAST_USED_STAMP_INTERVAL_SECONDS = 3600.0


def refresh_claim_active(metadata: dict[str, Any]) -> bool:
    """Whether some replica is refreshing the grant with this metadata now."""
    claim = metadata.get(REFRESH_CLAIM_KEY)
    if not isinstance(claim, dict):
        return False
    until = claim.get("until")
    return isinstance(until, int | float) and until > time.time()


def _grant_rejected(response: httpx.Response) -> bool:
    # RFC 6749 section 5.2: only an explicit ``invalid_grant`` proves the grant is
    # dead; a bare 400/401 may be a proxy or provider fault, so the grant is kept.
    if response.status_code not in {400, 401}:
        return False
    try:
        body = response.json()
    except ValueError:
        return False
    return isinstance(body, dict) and body.get("error") == "invalid_grant"


def _upstream_error(exc: Exception) -> McpUpstreamError:
    # MCP's task groups wrap HTTP failures, sometimes alongside closed-stream errors.
    errors = [exc]
    for error in errors:
        if isinstance(error, ExceptionGroup):
            errors.extend(error.exceptions)
    for error in errors:
        if isinstance(error, httpx.HTTPStatusError):
            status = error.response.status_code
            detail = {
                401: "MCP service rejected the credential (HTTP 401). Reconnect the account.",
                403: (
                    "MCP service denied access (HTTP 403). Check the account's scopes, app "
                    "permissions, and organization access; reconnect if the grant changes."
                ),
                429: "MCP service rate limit reached (HTTP 429). Wait before trying again.",
            }.get(
                status,
                f"MCP service returned HTTP {status}. "
                "Check service configuration and availability.",
            )
            return McpUpstreamError(detail, kind="http", status_code=status)
    if any(isinstance(error, (TimeoutError, httpx.TimeoutException)) for error in errors):
        return McpUpstreamError("MCP request timed out; completion is unknown.", kind="timeout")
    if any(isinstance(error, httpx.RequestError) for error in errors):
        return McpUpstreamError(
            "MCP transport failed; completion is unknown. Check service connectivity.",
            kind="transport",
        )
    return McpUpstreamError(
        "MCP request failed. Ask the server operator to check diagnostics.", kind="unexpected"
    )


class OAuthConfig(BaseModel):
    """Explicit OAuth configuration for an approved MCP resource."""

    model_config = ConfigDict(extra="forbid")
    authorize_url: str
    token_url: str
    client_id: str
    client_secret_env: str | None = None
    scopes: list[str] = Field(default_factory=list)
    resource: str | None = None


class McpService(BaseModel):
    """A catalog entry. Only the server operator can choose upstream destinations."""

    model_config = ConfigDict(extra="forbid")
    id: str = Field(pattern=r"^[a-z][a-z0-9_-]{0,39}$")
    title: str
    description: str = ""
    url: str
    auth: Literal["none", "bearer", "oauth", "github", "databricks"] = "bearer"
    oauth: OAuthConfig | None = None
    allowed_users: list[str] | None = None
    tools: list[str] = Field(min_length=1)
    allow_http: bool = False
    timeout: int = Field(default=60, ge=1, le=300)

    @model_validator(mode="after")
    def validate_service(self) -> McpService:
        if "__" in self.id:
            raise ValueError("MCP service ids cannot contain the tool namespace separator '__'")
        if (self.auth == "oauth") != (self.oauth is not None):
            raise ValueError("oauth configuration is required only for auth=oauth")
        urls = [self.url]
        if self.oauth:
            urls += [self.oauth.authorize_url, self.oauth.token_url]
        for url in urls:
            parsed = urlsplit(url)
            if (
                parsed.scheme not in ({"http", "https"} if self.allow_http else {"https"})
                or not parsed.hostname
                or parsed.username
                or parsed.password
                or parsed.fragment
            ):
                raise ValueError(
                    "MCP/OAuth URLs require HTTPS (allow_http is for local development)"
                )
        return self

    def permits(self, user_id: str) -> bool:
        return self.allowed_users is None or user_id in self.allowed_users

    def allowed_tool_names(self, selected: list[str] | None = None) -> set[str]:
        """Index the current allowlist, optionally narrowed by the session's selection."""
        allowed = set(self.tools)
        if selected is not None:
            allowed.intersection_update(selected)
        return allowed


class McpRegistryConfig(BaseModel):
    model_config = ConfigDict(extra="forbid")
    public_url: str | None = None
    # Seconds between grant sweeps, when the mcp_grant_sweep feature is on.
    grant_sweep_interval_s: int = Field(default=900, ge=60)
    # Days since last real use within which the sweep may refresh an expired
    # grant; 0 never refreshes an expired grant in the background.
    grant_sweep_active_window_days: int = Field(default=7, ge=0)
    services: list[McpService]

    @model_validator(mode="after")
    def validate_catalog(self) -> McpRegistryConfig:
        if len({s.id for s in self.services}) != len(self.services):
            raise ValueError("MCP service ids must be unique")
        from omnigent.mcp_selection import FACTORY_MCP_SERVICE

        if any(s.id == FACTORY_MCP_SERVICE for s in self.services):
            raise ValueError(f"MCP service id {FACTORY_MCP_SERVICE!r} is reserved")
        if any(s.oauth for s in self.services) and not self.public_url:
            raise ValueError("public_url is required for OAuth callbacks")
        if self.public_url:
            parsed = urlsplit(self.public_url)
            if (
                parsed.scheme not in {"http", "https"}
                or not parsed.hostname
                or parsed.username
                or parsed.password
                or parsed.query
                or parsed.fragment
                or (parsed.scheme == "http" and parsed.hostname not in {"localhost", "127.0.0.1"})
            ):
                raise ValueError("public_url must be an HTTPS base URL (HTTP only on localhost)")
        return self

    @classmethod
    def from_env(cls) -> McpRegistryConfig | None:
        path = os.environ.get("OMNIGENT_MCP_REGISTRY")
        return cls.model_validate(yaml.safe_load(Path(path).read_text())) if path else None


class McpConnectionStore:
    """Typed facade sharing the existing encrypted connections table."""

    def __init__(self, store: CredentialStore, service_id: str) -> None:
        self._store = store
        self.provider = f"mcp:{service_id}"

    def get(self, user_id: str, *, with_tokens: bool = False) -> ProviderConnection | None:
        return self._store.get(user_id, self.provider, with_secret=with_tokens)

    def delete(self, user_id: str) -> bool:
        return self._store.delete(user_id, self.provider)


class McpRegistry:
    """Resolve credentials and execute approved catalog tools on the server."""

    def __init__(self, config: McpRegistryConfig, store: CredentialStore | None) -> None:
        self.config = config
        self.services = {service.id: service for service in config.services}
        self.store = store
        self._locks: WeakValueDictionary[tuple[int, str, str], asyncio.Lock] = (
            WeakValueDictionary()
        )
        self._background_refreshes: set[asyncio.Task[str | None]] = set()
        if any(s.auth in {"oauth", "bearer"} for s in config.services) and store is None:
            raise ValueError("MCP account connections require the existing KMS or Vault cipher")
        self.state_secret = os.environ.get("OMNIGENT_MCP_OAUTH_STATE_SECRET", "")
        if any(s.oauth for s in config.services) and len(self.state_secret) < 32:
            raise ValueError(
                "Set OMNIGENT_MCP_OAUTH_STATE_SECRET to at least 32 random characters"
            )

    def service(self, service_id: str, user_id: str) -> McpService:
        service = self.services.get(service_id)
        if service is None or not service.permits(user_id):
            raise ConnectionError("MCP service is unavailable for this user")
        return service

    def connected(self, service: McpService, user_id: str, app_state: Any) -> bool:
        """Whether *user_id* has the account *service* needs; blocking store read."""
        if service.auth in {"github", "databricks"}:
            store = getattr(app_state, f"{service.auth}_store", None)
            return store is not None and store.get(user_id) is not None
        if service.auth in {"oauth", "bearer"}:
            if self.store is None:
                return False
            connection = self.store.get(user_id, f"mcp:{service.id}")
            return connection is not None and SIGNED_OUT_KEY not in connection.metadata
        return service.auth == "none"

    @staticmethod
    def _grant_status_check_enabled(app_state: Any) -> bool:
        # Read live so a deployment can toggle it; no flags object means off,
        # the flag's default, so embedded apps add no catalog load.
        flags = getattr(app_state, "feature_flags", None)
        if flags is None:
            return False
        try:
            return bool(flags.enabled(Feature.MCP_GRANT_STATUS_CHECK))
        except Exception:  # noqa: BLE001 — a live provider fails closed
            _logger.warning("Couldn't read the MCP grant status flag; treating it as off")
            return False

    async def check_connection(self, service: McpService, user_id: str, app_state: Any) -> bool:
        """Whether *user_id* is connected, refreshing an expired OAuth grant to find out.

        Behind the default-off ``mcp_grant_status_check`` flag: off, this is a
        metadata-only read. On, only a grant whose refresh is due is decrypted
        and refreshed; a refused grant is marked signed out, so this and later
        reads report the account as signed out.
        """
        if not service.oauth:
            return await asyncio.to_thread(self.connected, service, user_id, app_state)
        assert self.store is not None
        connection = await asyncio.to_thread(self.store.get, user_id, f"mcp:{service.id}")
        if connection is None or SIGNED_OUT_KEY in connection.metadata:
            return False
        if not self._grant_status_check_enabled(app_state):
            return True
        metadata = connection.metadata
        if refresh_claim_active(metadata):
            # Another replica is refreshing; its result lands in the metadata.
            return True
        try:
            expiry = metadata.get("expires_at")
            if expiry is None or float(expiry) > time.time() + 30:
                return True
        except (TypeError, ValueError):
            pass  # Unreadable expiry: let the refresh path decide below.
        refresh = asyncio.create_task(self.token(service, user_id, app_state))
        self._background_refreshes.add(refresh)
        refresh.add_done_callback(self._background_refreshes.discard)
        try:
            # Shielded: cancelling mid-refresh could lose a rotated refresh token.
            await asyncio.wait_for(asyncio.shield(refresh), CONNECTION_CHECK_TIMEOUT_SECONDS)
        except McpSignInExpiredError:
            return False
        except (ConnectionError, TimeoutError):
            pass
        except Exception as exc:  # noqa: BLE001 — a cipher failure must not fail the catalog
            _logger.warning(
                "MCP grant status check failed service=%s error=%s",
                service.id,
                type(exc).__name__,
            )
        return await asyncio.to_thread(self.connected, service, user_id, app_state)

    async def _stamp_last_used(self, service: McpService, user_id: str) -> None:
        """Record real use of an OAuth grant, best-effort; never fails the caller."""
        if self.store is None:
            return
        try:
            await asyncio.to_thread(self._stamp_last_used_blocking, service, user_id)
        except Exception as exc:  # noqa: BLE001 — a stamp must not fail real use
            _logger.warning(
                "Couldn't stamp MCP grant last use service=%s error=%s",
                service.id,
                type(exc).__name__,
            )

    def _stamp_last_used_blocking(self, service: McpService, user_id: str) -> None:
        assert self.store is not None
        provider = f"mcp:{service.id}"
        connection = self.store.get(user_id, provider)  # metadata only
        if connection is None:
            return
        metadata = dict(connection.metadata)
        # Touching metadata under a refresh claim would break the claimant's
        # conditional save and could lose a rotated refresh token.
        if SIGNED_OUT_KEY in metadata or refresh_claim_active(metadata):
            return
        now = time.time()
        last_used = metadata.get(LAST_USED_KEY)
        if (
            isinstance(last_used, int | float)
            and not isinstance(last_used, bool)
            and now - last_used < LAST_USED_STAMP_INTERVAL_SECONDS
        ):
            return
        # Conditional on the metadata read: a concurrent change wins and the
        # stamp is skipped rather than overwriting it.
        self.store.replace_if_metadata(
            user_id,
            provider,
            expected_metadata=metadata,
            metadata={**metadata, LAST_USED_KEY: now},
        )

    async def token(
        self,
        service: McpService,
        user_id: str,
        app_state: Any,
        *,
        rejected_access_token: str | None = None,
    ) -> str | None:
        """Return the user's access token, refreshing it when expired or rejected.

        *rejected_access_token* is one the MCP server refused before its expiry. It is
        refreshed only while still stored, so concurrent rejections refresh once.
        """
        if service.auth == "none":
            return None
        if service.auth in {"github", "databricks"}:
            from omnigent.server.connections_registry import connection_providers

            provider = next(p for p in connection_providers() if p.name == service.auth)
            store = getattr(app_state, f"{provider.name}_store", None)
            client = getattr(app_state, f"{provider.name}_client", None)
            if store is None or provider.credential_resolver is None:
                raise ConnectionError(f"Connect {provider.name} in Sandbox Integrations")
            payload = await provider.credential_resolver(user_id, store=store, client=client)
            if not payload or not isinstance(payload.get("token"), str):
                raise ConnectionError(f"Reconnect {provider.name} in Sandbox Integrations")
            return payload["token"]
        from omnigent.db.db_models import current_workspace_id

        assert self.store is not None
        key = (current_workspace_id(), user_id, service.id)
        lock = self._locks.setdefault(key, asyncio.Lock())
        async with lock:
            return await self._current_token(service, user_id, rejected_access_token)

    async def _current_token(
        self, service: McpService, user_id: str, rejected_access_token: str | None
    ) -> str:
        """The stored access token, refreshed when expired or rejected.

        Replicas coordinate through a claim in the grant's metadata: one replica
        refreshes, and the others wait for its result instead of spending the same
        rotating refresh token.
        """
        assert self.store is not None
        provider = f"mcp:{service.id}"
        deadline = time.monotonic() + REFRESH_WAIT_SECONDS
        waited = False
        while True:
            # Metadata first: waiting on another replica's claim never decrypts.
            stored = await asyncio.to_thread(self.store.get, user_id, provider)
            if stored is None:
                if waited:
                    raise McpSignInExpiredError()
                raise ConnectionError("Connect this MCP account in Settings > MCP")
            if SIGNED_OUT_KEY in stored.metadata:
                raise McpSignInExpiredError()
            expiry = stored.metadata.get("expires_at")
            refresh_due = service.oauth and (
                rejected_access_token is not None
                or (expiry is not None and float(expiry) <= time.time() + 30)
            )
            if refresh_due and refresh_claim_active(stored.metadata):
                if time.monotonic() >= deadline:
                    raise ConnectionError("MCP sign-in is being refreshed; try again")
                waited = True
                await asyncio.sleep(REFRESH_POLL_SECONDS)
                continue
            conn = await asyncio.to_thread(self.store.get, user_id, provider, with_secret=True)
            if conn is None or not conn.secret or not conn.secret.get("access_token"):
                if waited:
                    raise McpSignInExpiredError()
                raise ConnectionError("Connect this MCP account in Settings > MCP")
            # The grant may have changed between the two reads; decide on the newer one.
            if SIGNED_OUT_KEY in conn.metadata:
                raise McpSignInExpiredError()
            access_token = str(conn.secret["access_token"])
            metadata = dict(conn.metadata)
            expiry = metadata.get("expires_at")
            expired = expiry is not None and float(expiry) <= time.time() + 30
            if not service.oauth or not (expired or rejected_access_token == access_token):
                return access_token
            if refresh_claim_active(metadata):
                if time.monotonic() >= deadline:
                    raise ConnectionError("MCP sign-in is being refreshed; try again")
                waited = True
                await asyncio.sleep(REFRESH_POLL_SECONDS)
                continue
            refreshed = await self._refresh(service, user_id, conn.secret, metadata)
            if refreshed is not None:
                return refreshed
            # Another replica claimed the grant first; wait for its result.
            waited = True
            if time.monotonic() >= deadline:
                raise ConnectionError("MCP sign-in is being refreshed; try again")

    async def _refresh(
        self,
        service: McpService,
        user_id: str,
        secret: dict[str, Any],
        metadata: dict[str, Any],
    ) -> str | None:
        """Refresh under a claim; ``None`` when another replica claimed the grant first."""
        assert self.store is not None
        provider = f"mcp:{service.id}"
        refresh = secret.get("refresh_token")
        if not refresh:
            raise ConnectionError("Reconnect this MCP account in Settings > MCP")
        unclaimed = {key: value for key, value in metadata.items() if key != REFRESH_CLAIM_KEY}
        claimed = {
            **unclaimed,
            REFRESH_CLAIM_KEY: {
                "id": secrets.token_hex(8),
                "until": time.time() + REFRESH_CLAIM_SECONDS,
            },
        }
        if not await asyncio.to_thread(
            self.store.replace_if_metadata,
            user_id,
            provider,
            expected_metadata=metadata,
            metadata=claimed,
        ):
            return None

        async def release() -> None:
            try:
                await asyncio.to_thread(
                    self.store.replace_if_metadata,
                    user_id,
                    provider,
                    expected_metadata=claimed,
                    metadata=unclaimed,
                )
            except Exception:  # noqa: BLE001 — the claim expires; keep the real error
                _logger.warning("Couldn't release an MCP refresh claim service=%s", service.id)

        async def refresh_claimed() -> str:
            settled = False
            try:
                try:
                    tokens = await self.exchange(
                        service, {"grant_type": "refresh_token", "refresh_token": refresh}
                    )
                except McpGrantRejectedError:
                    # Mark signed out rather than delete: an older replica's refresh
                    # overwrites the metadata wholesale, clearing the marker. A
                    # reconnect that raced us keeps its grant; this caller still
                    # hears the sign-in expired.
                    marked = await asyncio.to_thread(
                        self.store.replace_if_metadata,
                        user_id,
                        provider,
                        expected_metadata=claimed,
                        metadata={**unclaimed, SIGNED_OUT_KEY: time.time()},
                    )
                    settled = True
                    if marked:
                        _logger.info(
                            "Marked a rejected MCP grant signed out",
                            extra={"mcp_service": service.id},
                        )
                    raise McpSignInExpiredError() from None
                if tokens.get("refresh_token") is None:
                    tokens["refresh_token"] = refresh
                fresh = {key: value for key, value in unclaimed.items() if key != SIGNED_OUT_KEY}
                fresh.update(self.metadata(tokens))
                try:
                    saved = await asyncio.to_thread(
                        self.store.replace_if_metadata,
                        user_id,
                        provider,
                        expected_metadata=claimed,
                        metadata=fresh,
                        secret=tokens,
                    )
                except SecretTooLargeError as exc:
                    raise ConnectionError(str(exc)) from None
                settled = True
                if not saved:
                    # Disconnected or reconnected while refreshing: keep what is stored now.
                    raise ConnectionError("MCP account disconnected")
                return str(tokens["access_token"])
            finally:
                if not settled:
                    await release()

        # Shielded from caller cancellation: abandoning the exchange could lose
        # a rotated refresh token, so it runs to completion and saves first.
        task = asyncio.create_task(refresh_claimed())
        try:
            return await asyncio.shield(task)
        except asyncio.CancelledError:
            with contextlib.suppress(Exception):
                await asyncio.shield(task)
            raise

    @staticmethod
    def metadata(tokens: dict[str, Any]) -> dict[str, Any]:
        # A fresh grant id each save: a reconnect's metadata never equals the
        # grant it replaced, so a stale refresh claim cannot land on it.
        expiry = tokens.get("expires_in")
        if expiry is None:
            return {"expires_at": None, GRANT_ID_KEY: secrets.token_hex(16)}
        try:
            seconds = float(expiry)
            if isinstance(expiry, bool) or not math.isfinite(seconds) or seconds < 0:
                raise ValueError
        except (TypeError, ValueError, OverflowError):
            raise ConnectionError("MCP provider returned an invalid token expiry") from None
        return {"expires_at": time.time() + seconds, GRANT_ID_KEY: secrets.token_hex(16)}

    async def exchange(self, service: McpService, data: dict[str, Any]) -> dict[str, Any]:
        oauth = service.oauth
        assert oauth is not None
        data = {**data, "client_id": oauth.client_id}
        if oauth.client_secret_env:
            secret = os.environ.get(oauth.client_secret_env)
            if not secret:
                raise ConnectionError("MCP OAuth client secret is not configured")
            data["client_secret"] = secret
        if oauth.resource:
            data["resource"] = oauth.resource
        try:
            async with (
                asyncio.timeout(EXCHANGE_TIMEOUT_SECONDS),
                httpx.AsyncClient(follow_redirects=False, timeout=20) as client,
            ):
                response = await client.post(
                    oauth.token_url, data=data, headers={"Accept": "application/json"}
                )
        except (TimeoutError, httpx.RequestError):
            raise ConnectionError(
                "MCP authorization could not reach the provider; try again"
            ) from None
        if response.status_code != 200:
            if data.get("grant_type") == "refresh_token" and _grant_rejected(response):
                raise McpGrantRejectedError("MCP authorization failed; reconnect the account")
            raise ConnectionError("MCP authorization failed; reconnect the account")
        try:
            tokens = response.json()
        except ValueError:
            raise ConnectionError("MCP provider returned an invalid token response") from None
        if not isinstance(tokens, dict):
            raise ConnectionError("MCP provider returned an invalid token response")
        access_token = tokens.get("access_token")
        token_type = tokens.get("token_type", "Bearer")
        refresh_token = tokens.get("refresh_token")
        if (
            not isinstance(access_token, str)
            or not access_token
            or any(c.isspace() for c in access_token)
            or not isinstance(token_type, str)
            or token_type.lower() != "bearer"
            or (
                refresh_token is not None
                and (not isinstance(refresh_token, str) or not refresh_token)
            )
        ):
            raise ConnectionError("MCP provider did not return a valid bearer grant")
        self.metadata(tokens)
        return tokens

    async def execute(
        self,
        service_id: str,
        user_id: str,
        app_state: Any,
        *,
        tool: str | None = None,
        arguments: dict[str, Any] | None = None,
        initialize_only: bool = False,
    ) -> Any:
        """Call *tool*, list the approved tools, or with *initialize_only* just check access."""
        service = self.service(service_id, user_id)
        if tool is not None and tool not in service.tools:
            raise ConnectionError("Tool is not allowed by the MCP registry")
        token = await self.token(service, user_id, app_state)
        if not initialize_only and service.oauth:
            # Real use, unlike a sweep probe: keep the grant in the active window.
            await self._stamp_last_used(service, user_id)
        headers = {"Authorization": f"Bearer {token}"} if token else {}
        try:
            async with asyncio.timeout(service.timeout):
                tls = await _tls_context()
                async with (
                    httpx.AsyncClient(
                        headers=headers,
                        follow_redirects=False,
                        timeout=service.timeout,
                        verify=tls,
                    ) as client,
                    streamable_http_client(service.url, http_client=client) as (
                        read,
                        write,
                        _,
                    ),
                    ClientSession(read, write) as session,
                ):
                    await session.initialize()
                    if initialize_only:
                        return None
                    if tool is not None:
                        return await session.call_tool(tool, arguments or {})
                    allowed = service.allowed_tool_names()
                    tools = []
                    cursor = None
                    for _ in range(100):
                        result = await session.list_tools(cursor=cursor)
                        tools.extend(t for t in result.tools if t.name in allowed)
                        cursor = result.nextCursor
                        if not cursor:
                            return tools
                    raise ConnectionError("MCP tool catalog exceeded the pagination limit")
        except ConnectionError:
            raise
        except Exception as exc:  # noqa: BLE001 — transport errors may contain credentials
            failure = _upstream_error(exc)
            _logger.warning(
                "Registry MCP request failed service=%s tool=%s failure=%s http_status=%s",
                service.id,
                tool or "tools/list",
                failure.kind,
                failure.status_code,
            )
            if failure.status_code == 401 and service.oauth and token:
                await self._refresh_rejected(service, user_id, app_state, token)
            raise failure from None

    async def _refresh_rejected(
        self, service: McpService, user_id: str, app_state: Any, access_token: str
    ) -> None:
        """Refresh a token the server refused early; raise if the user must sign in again."""
        try:
            await self.token(service, user_id, app_state, rejected_access_token=access_token)
        except McpSignInExpiredError:
            # Raised while handling a transport error, which may carry credentials.
            raise McpSignInExpiredError() from None
        except ConnectionError:
            # Only a refused grant changes what the user must do; report the 401 itself.
            pass


def build_mcp_registry_from_env(db_uri: str) -> McpRegistry | None:
    """Build the operator catalog named by ``OMNIGENT_MCP_REGISTRY``, or ``None`` when unset.

    Invalid catalogs and missing ciphers raise so every server entrypoint fails at startup.
    """
    config = McpRegistryConfig.from_env()
    if config is None:
        return None
    cipher = build_secret_cipher()
    return McpRegistry(config, CredentialStore(db_uri, cipher) if cipher else None)


class McpOAuthHooks:
    """Reuse the existing user-bound OAuth connect/callback/disconnect routes."""

    def __init__(self, registry: McpRegistry, service: McpService) -> None:
        assert registry.store is not None
        self.registry = registry
        self.service = service
        self.provider = f"mcp-{service.id}"
        self.store = McpConnectionStore(registry.store, service.id)

    def signing_key(self) -> str:
        return self.registry.state_secret

    def status_fields(self, connection: ProviderConnection | None) -> dict[str, Any]:
        # A refused grant keeps its row, marked signed out; report it as such.
        if connection is None or SIGNED_OUT_KEY in connection.metadata:
            return {"connected": False, "connected_at": None}
        return {"connected": True}

    def begin(self, request: Any, build_state: Any) -> ConnectStart:
        oauth = self.service.oauth
        assert oauth is not None
        from omnigent.server.auth import RESERVED_USER_LOCAL
        from omnigent.server.routes._auth_helpers import require_user

        user_id = require_user(request, request.app.state.mcp_registry_auth) or RESERVED_USER_LOCAL
        self.registry.service(self.service.id, user_id)
        verifier = secrets.token_urlsafe(48)
        nonce = secrets.token_urlsafe(32)
        assert self.registry.store is not None
        try:
            self.registry.store.upsert(
                user_id,
                f"mcp-pending:{self.service.id}",
                secret={"verifier": verifier, "nonce": nonce},
                metadata={},
            )
        except SecretTooLargeError as exc:
            raise ConnectionError(str(exc)) from None
        params = {
            "client_id": oauth.client_id,
            "response_type": "code",
            "redirect_uri": self.redirect_uri(),
            "scope": " ".join(oauth.scopes),
            "state": build_state({"nonce": nonce, "service": self.service.id}),
            "code_challenge": base64.urlsafe_b64encode(hashlib.sha256(verifier.encode()).digest())
            .rstrip(b"=")
            .decode(),
            "code_challenge_method": "S256",
        }
        if oauth.resource:
            params["resource"] = oauth.resource
        separator = "&" if "?" in oauth.authorize_url else "?"
        return ConnectStart(authorize_url=oauth.authorize_url + separator + urlencode(params))

    def redirect_uri(self) -> str:
        base = str(self.registry.config.public_url).rstrip("/")
        return f"{base}/v1/connections/{self.provider}/callback"

    async def complete(self, user_id: str, code: str, claims: dict[str, Any]) -> None:
        self.registry.service(self.service.id, user_id)
        store = self.registry.store
        assert store is not None
        pending = await asyncio.to_thread(
            store.get, user_id, f"mcp-pending:{self.service.id}", with_secret=True
        )
        if (
            not pending
            or not pending.secret
            or claims.get("service") != self.service.id
            or not secrets.compare_digest(
                str(pending.secret.get("nonce", "")), str(claims.get("nonce", ""))
            )
        ):
            raise ConnectionError("MCP authorization expired; try connecting again")
        await asyncio.to_thread(store.delete, user_id, f"mcp-pending:{self.service.id}")
        tokens = await self.registry.exchange(
            self.service,
            {
                "grant_type": "authorization_code",
                "code": code,
                "redirect_uri": self.redirect_uri(),
                "code_verifier": pending.secret["verifier"],
            },
        )
        try:
            await asyncio.to_thread(
                store.upsert,
                user_id,
                f"mcp:{self.service.id}",
                secret=tokens,
                metadata={**self.registry.metadata(tokens), LAST_USED_KEY: time.time()},
            )
        except SecretTooLargeError as exc:
            raise ConnectionError(str(exc)) from None
