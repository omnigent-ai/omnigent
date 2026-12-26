"""Administrator-configured MCP services using the shared per-user credential store."""

from __future__ import annotations

import asyncio
import base64
import functools
import hashlib
import json
import logging
import math
import os
import secrets
import ssl
import time
from builtins import ExceptionGroup
from importlib.metadata import PackageNotFoundError, version
from pathlib import Path
from typing import Any, Literal
from urllib.parse import urlencode, urlsplit
from weakref import WeakValueDictionary

import httpx
import yaml
from mcp import ClientSession
from mcp.client.streamable_http import streamable_http_client
from mcp.types import CallToolRequest, CallToolRequestParams, CallToolResult, ClientRequest
from pydantic import BaseModel, ConfigDict, Field, PrivateAttr, model_validator

from omnigent.entities import ProviderConnection
from omnigent.server.routes.connections_base import ConnectionError, ConnectStart
from omnigent.stores.credential_store.secret_cipher import SecretTooLargeError, build_secret_cipher
from omnigent.stores.credential_store.sqlalchemy_store import CredentialStore

_logger = logging.getLogger(__name__)

_MCP_MRTR_PROTOCOL_VERSION = "2026-07-28"
_MRTR_PROTOCOL_STATELESS_2026_07_28 = "stateless_2026_07_28"
_MAX_ERROR_BODY_BYTES = 4096


@functools.cache
def _mcp_client_info() -> dict[str, str]:
    try:
        pkg_version = version("omnigent")
    except PackageNotFoundError:
        pkg_version = "0.0.0"
    return {"name": "Omnigent", "version": pkg_version}


class _StatelessMrtrResult(CallToolResult):
    """``CallToolResult`` carrying the stateless 2026-07-28 MRTR transport tag."""

    _mrtr_protocol: str = PrivateAttr(default=_MRTR_PROTOCOL_STATELESS_2026_07_28)


async def _buffer_http_400(response: httpx.Response) -> None:
    """Buffer small HTTP 400 bodies so JSON-RPC protocol errors can be classified safely."""
    if response.status_code != 400:
        return
    content_length = response.headers.get("content-length")
    if content_length is not None and (
        not content_length.isdigit() or int(content_length) > _MAX_ERROR_BODY_BYTES
    ):
        return
    await response.aread()


def _extract_jsonrpc_error(response: httpx.Response) -> tuple[int | None, dict[str, Any] | None]:
    """Return ``(code, data)`` from a buffered JSON-RPC error body without echoing raw text."""
    try:
        raw = response.content
    except httpx.ResponseNotRead:
        return None, None
    if not raw or len(raw) > _MAX_ERROR_BODY_BYTES:
        return None, None
    try:
        payload = json.loads(raw.decode("utf-8"))
    except (UnicodeDecodeError, ValueError):
        return None, None
    if not isinstance(payload, dict):
        return None, None
    err = payload.get("error")
    if not isinstance(err, dict):
        return None, None
    code = err.get("code")
    if isinstance(code, bool) or not isinstance(code, int):
        return None, None
    data = err.get("data")
    return code, data if isinstance(data, dict) else None


def _iter_exception_leaves(exc: Exception) -> list[Exception]:
    errors: list[Exception] = [exc]
    for error in errors:
        if isinstance(error, ExceptionGroup):
            errors.extend(error.exceptions)
    return errors


def _requires_form_elicitation(exc: Exception) -> bool:
    """Whether an upstream HTTP 400 rejected the call solely for missing form elicitation."""
    for error in _iter_exception_leaves(exc):
        if not isinstance(error, httpx.HTTPStatusError):
            continue
        response = error.response
        if response.status_code != 400:
            continue
        if response.headers.get("x-goog-mcp-hitl-required", "").lower() == "true":
            return True
        rpc_code, data = _extract_jsonrpc_error(response)
        if rpc_code != -32021 or not data:
            continue
        required_caps = data.get("requiredCapabilities")
        if isinstance(required_caps, dict) and "elicitation" in required_caps:
            elicitation = required_caps["elicitation"]
            if isinstance(elicitation, dict) and (not elicitation or "form" in elicitation):
                return True
    return False


def _parse_jsonrpc_http_response(response: httpx.Response) -> dict[str, Any]:
    """Parse a JSON or SSE Streamable HTTP JSON-RPC response payload."""
    content_type = response.headers.get("content-type", "").lower()
    if content_type.startswith("text/event-stream"):
        data_lines: list[str] = []
        last_payload: dict[str, Any] | None = None
        for line in response.text.splitlines():
            if not line.strip():
                if data_lines:
                    try:
                        parsed = json.loads("\n".join(data_lines))
                    except ValueError:
                        parsed = None
                    data_lines = []
                    if isinstance(parsed, dict) and ("result" in parsed or "error" in parsed):
                        last_payload = parsed
                continue
            if line.startswith("data:"):
                data_lines.append(line[5:].lstrip())
        if data_lines:
            try:
                parsed = json.loads("\n".join(data_lines))
            except ValueError:
                parsed = None
            if isinstance(parsed, dict) and ("result" in parsed or "error" in parsed):
                last_payload = parsed
        if last_payload is not None:
            return last_payload
        raise ValueError("MCP SSE response did not contain a JSON-RPC result")
    payload = response.json()
    if not isinstance(payload, dict):
        raise ValueError("MCP JSON response must be an object")
    return payload


def _http_400_detail(rpc_code: int | None, *, hitl_required: bool) -> str | None:
    if rpc_code is None:
        return None
    if rpc_code == -32021:
        if hitl_required:
            return (
                "MCP service requires user confirmation (form elicitation) "
                "(HTTP 400, JSON-RPC -32021)."
            )
        return (
            "MCP service requires a client capability not supported by this gateway "
            "(HTTP 400, JSON-RPC -32021)."
        )
    return {
        -32020: "MCP service rejected the request headers (HTTP 400, JSON-RPC -32020).",
        -32022: "MCP service rejected the MCP protocol version (HTTP 400, JSON-RPC -32022).",
        -32602: "MCP service rejected the tool parameters (HTTP 400, JSON-RPC -32602).",
    }.get(rpc_code)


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

    def __init__(
        self,
        message: str,
        *,
        kind: str,
        status_code: int | None = None,
        rpc_code: int | None = None,
    ) -> None:
        super().__init__(message + " The operation was not retried.")
        self.kind = kind
        self.status_code = status_code
        self.rpc_code = rpc_code


def _upstream_error(exc: Exception) -> McpUpstreamError:
    # MCP's task groups wrap HTTP failures, sometimes alongside closed-stream errors.
    errors = _iter_exception_leaves(exc)
    for error in errors:
        if isinstance(error, httpx.HTTPStatusError):
            status = error.response.status_code
            rpc_code = None
            detail = None
            if status == 400:
                rpc_code, _ = _extract_jsonrpc_error(error.response)
                hitl_required = (
                    error.response.headers.get("x-goog-mcp-hitl-required", "").lower() == "true"
                )
                detail = _http_400_detail(rpc_code, hitl_required=hitl_required)
            if detail is None:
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
            return McpUpstreamError(detail, kind="http", status_code=status, rpc_code=rpc_code)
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
            return (
                self.store is not None and self.store.get(user_id, f"mcp:{service.id}") is not None
            )
        return service.auth == "none"

    async def token(self, service: McpService, user_id: str, app_state: Any) -> str | None:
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
            conn = await asyncio.to_thread(
                self.store.get, user_id, f"mcp:{service.id}", with_secret=True
            )
            if conn is None or not conn.secret or not conn.secret.get("access_token"):
                raise ConnectionError("Connect this MCP account in Settings > MCP")
            expiry = conn.metadata.get("expires_at")
            if service.oauth and expiry is not None and float(expiry) <= time.time() + 30:
                refresh = conn.secret.get("refresh_token")
                if not refresh:
                    raise ConnectionError("Reconnect this MCP account in Settings > MCP")
                tokens = await self.exchange(
                    service, {"grant_type": "refresh_token", "refresh_token": refresh}
                )
                if tokens.get("refresh_token") is None:
                    tokens["refresh_token"] = refresh
                try:
                    updated = await asyncio.to_thread(
                        self.store.update_secret,
                        user_id,
                        f"mcp:{service.id}",
                        secret=tokens,
                        metadata=self.metadata(tokens),
                    )
                except SecretTooLargeError as exc:
                    raise ConnectionError(str(exc)) from None
                if not updated:
                    raise ConnectionError("MCP account disconnected")
                return str(tokens["access_token"])
            return str(conn.secret["access_token"])

    @staticmethod
    def metadata(tokens: dict[str, Any]) -> dict[str, Any]:
        expiry = tokens.get("expires_in")
        if expiry is None:
            return {"expires_at": None}
        try:
            seconds = float(expiry)
            if isinstance(expiry, bool) or not math.isfinite(seconds) or seconds < 0:
                raise ValueError
        except (TypeError, ValueError, OverflowError):
            raise ConnectionError("MCP provider returned an invalid token expiry") from None
        return {"expires_at": time.time() + seconds}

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
            async with httpx.AsyncClient(follow_redirects=False, timeout=20) as client:
                response = await client.post(
                    oauth.token_url, data=data, headers={"Accept": "application/json"}
                )
        except httpx.RequestError:
            raise ConnectionError(
                "MCP authorization could not reach the provider; try again"
            ) from None
        if response.status_code != 200:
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

    async def _call_tool_stateless_mrtr(
        self,
        client: httpx.AsyncClient,
        url: str,
        tool: str,
        arguments: dict[str, Any] | None,
        *,
        input_responses: dict[str, Any] | None = None,
        request_state: str | None = None,
    ) -> CallToolResult:
        """Execute ``tools/call`` using Stateless HTTP (``2026-07-28``) MRTR form elicitation."""
        params: dict[str, Any] = {
            "name": tool,
            "arguments": arguments or {},
            "_meta": {
                "io.modelcontextprotocol/protocolVersion": _MCP_MRTR_PROTOCOL_VERSION,
                "io.modelcontextprotocol/clientInfo": _mcp_client_info(),
                "io.modelcontextprotocol/clientCapabilities": {"elicitation": {"form": {}}},
            },
        }
        if request_state is not None:
            params["requestState"] = request_state
        if input_responses is not None:
            params["inputResponses"] = input_responses
        response = await client.post(
            url,
            headers={
                "Content-Type": "application/json",
                "Accept": "application/json, text/event-stream",
                "MCP-Protocol-Version": _MCP_MRTR_PROTOCOL_VERSION,
                "Mcp-Method": "tools/call",
                "Mcp-Name": tool,
            },
            json={"jsonrpc": "2.0", "id": 1, "method": "tools/call", "params": params},
        )
        response.raise_for_status()
        payload = _parse_jsonrpc_http_response(response)
        if isinstance(payload.get("error"), dict):
            code = payload["error"].get("code")
            rpc_code = code if isinstance(code, int) and not isinstance(code, bool) else None
            detail = _http_400_detail(rpc_code, hitl_required=False) or (
                f"MCP service returned JSON-RPC error {rpc_code}."
                if rpc_code is not None
                else "MCP service returned a JSON-RPC error."
            )
            raise McpUpstreamError(
                detail, kind="http", status_code=response.status_code, rpc_code=rpc_code
            )
        result = payload.get("result")
        if not isinstance(result, dict):
            raise ValueError("MCP JSON-RPC response missing result object")
        if result.get("resultType") == "input_required" and "content" not in result:
            result = {**result, "content": []}
        return _StatelessMrtrResult.model_validate(result)

    async def execute(
        self,
        service_id: str,
        user_id: str,
        app_state: Any,
        *,
        tool: str | None = None,
        arguments: dict[str, Any] | None = None,
        input_responses: dict[str, Any] | None = None,
        request_state: str | None = None,
        mrtr_protocol: str | None = None,
    ) -> Any:
        service = self.service(service_id, user_id)
        if tool is not None and tool not in service.tools:
            raise ConnectionError("Tool is not allowed by the MCP registry")
        token = await self.token(service, user_id, app_state)
        headers = {"Authorization": f"Bearer {token}"} if token else {}
        try:
            async with asyncio.timeout(service.timeout):
                tls = await _tls_context()
                async with httpx.AsyncClient(
                    headers=headers,
                    follow_redirects=False,
                    timeout=service.timeout,
                    verify=tls,
                    event_hooks={"response": [_buffer_http_400]},
                ) as client:
                    if tool is not None and (
                        input_responses is not None or request_state is not None
                    ):
                        if mrtr_protocol == _MRTR_PROTOCOL_STATELESS_2026_07_28:
                            return await self._call_tool_stateless_mrtr(
                                client,
                                service.url,
                                tool,
                                arguments,
                                input_responses=input_responses,
                                request_state=request_state,
                            )
                        async with (
                            streamable_http_client(service.url, http_client=client) as (
                                read,
                                write,
                                _,
                            ),
                            ClientSession(read, write) as session,
                        ):
                            await session.initialize()
                            retry_params: dict[str, Any] = {
                                "name": tool,
                                "arguments": arguments or {},
                            }
                            if input_responses is not None:
                                retry_params["inputResponses"] = input_responses
                            if request_state:
                                retry_params["requestState"] = request_state
                            return await session.send_request(
                                ClientRequest(
                                    CallToolRequest(params=CallToolRequestParams(**retry_params))
                                ),
                                CallToolResult,
                            )
                    try:
                        async with (
                            streamable_http_client(service.url, http_client=client) as (
                                read,
                                write,
                                _,
                            ),
                            ClientSession(read, write) as session,
                        ):
                            await session.initialize()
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
                    except Exception as exc:
                        if tool is not None and _requires_form_elicitation(exc):
                            return await self._call_tool_stateless_mrtr(
                                client, service.url, tool, arguments
                            )
                        raise
        except McpUpstreamError as failure:
            _logger.warning(
                "Registry MCP request failed service=%s tool=%s failure=%s http_status=%s%s",
                service.id,
                tool or "tools/list",
                failure.kind,
                failure.status_code,
                f" rpc_code={failure.rpc_code}" if failure.rpc_code is not None else "",
            )
            raise
        except ConnectionError:
            raise
        except Exception as exc:  # noqa: BLE001 — transport errors may contain credentials
            failure = _upstream_error(exc)
            _logger.warning(
                "Registry MCP request failed service=%s tool=%s failure=%s http_status=%s%s",
                service.id,
                tool or "tools/list",
                failure.kind,
                failure.status_code,
                f" rpc_code={failure.rpc_code}" if failure.rpc_code is not None else "",
            )
            raise failure from None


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

    def status_fields(self, connection: ProviderConnection | None) -> dict[str, Any]:  # noqa: ARG002
        return {}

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
                metadata=self.registry.metadata(tokens),
            )
        except SecretTooLargeError as exc:
            raise ConnectionError(str(exc)) from None
