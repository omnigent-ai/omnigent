"""Bounded HTTP requests between the planes without access to their storage."""

import asyncio
import logging
import time
from collections.abc import Callable
from typing import Self
from urllib.parse import quote

import httpx
from opentelemetry import metrics as otel_metrics
from pydantic import ValidationError

from omnigent.cli_auth import OMNIGENT_SLICE_KEY_HEADER
from omnigent.errors import ErrorCode, OmnigentError, WrongReplicaError
from omnigent.planes.api import (
    PLANE_API_HEADER,
    PLANE_API_VERSION,
    PLANE_TOKEN_HEADER,
    PlaneError,
    RoleSessionAuthority,
    RoleSessionReply,
    RoleSessionRequest,
    TurnDeliveryReply,
    TurnDeliveryRequest,
)
from omnigent.runtime.telemetry import telemetry_guarded

_logger = logging.getLogger(__name__)


@telemetry_guarded
def _record_kept_role_session() -> None:
    """Count unused sessions retained until remote discard is supported."""
    otel_metrics.get_meter("omnigent.planes").create_counter(
        "omnigent.planes.role_sessions.kept",
        unit="{session}",
        description="Unused role sessions retained by the HTTP transport.",
    ).add(1)


class _HttpPlaneClient:
    """Share authenticated transport and cleanup for private plane requests."""

    _timeout = 5.0

    def __init__(
        self,
        *,
        token: str,
        base_url: str = "http://session-plane",
        transport: httpx.AsyncBaseTransport | None = None,
        clock: Callable[[], float] = time.monotonic,
    ) -> None:
        if not token:
            raise ValueError("A nonempty plane token is required")
        self._client = httpx.AsyncClient(
            base_url=base_url,
            transport=transport,
            timeout=self._timeout,
            headers={PLANE_TOKEN_HEADER: token},
            trust_env=False,
        )
        self._clock = clock
        self._auth_retry_at = 0.0

    async def aclose(self) -> None:
        await self._client.aclose()

    async def __aenter__(self) -> Self:
        return self

    async def __aexit__(self, *_exc: object) -> None:
        await self.aclose()


class HttpTurnDelivery(_HttpPlaneClient):
    """Accept a turn through the private API, keeping ambiguous outcomes pending."""

    async def deliver(self, session_id: str, request: TurnDeliveryRequest) -> bool | None:
        if self._clock() < self._auth_retry_at:
            return None
        try:
            async with asyncio.timeout(5):
                for attempt in range(2):
                    try:
                        response = await self._client.post(
                            f"/internal/v1/sessions/{quote(session_id, safe='')}/turns",
                            json=request.model_dump(),
                        )
                    except httpx.RequestError:
                        if attempt == 0:
                            continue
                        return None
                    if response.status_code in (401, 403):
                        self._auth_retry_at = self._clock() + 60.0
                        _logger.error(
                            "Plane authentication failed; turn delivery paused for 60 seconds"
                        )
                        return None
                    if response.status_code == 200:
                        try:
                            TurnDeliveryReply.model_validate(response.json())
                        except (ValueError, ValidationError):
                            _logger.error("Invalid turn-delivery acknowledgement")
                            return None
                        return True
                    if response.status_code in (404, 409, 422):
                        major, separator, minor = response.headers.get(
                            PLANE_API_HEADER, ""
                        ).partition(".")
                        if (
                            major != PLANE_API_VERSION.partition(".")[0]
                            or not separator
                            or not minor.isdecimal()
                        ):
                            return None
                        try:
                            error = PlaneError.model_validate(response.json())
                        except (ValueError, ValidationError):
                            return None
                        expected = {404: "gone", 409: "conflict", 422: "invalid"}[
                            response.status_code
                        ]
                        if error.code != expected:
                            return None
                        if response.status_code == 422:
                            _logger.error("Turn delivery request was refused as invalid")
                        return response.status_code == 409
                    if response.status_code == 503 and attempt == 0:
                        continue
                    return None
        except TimeoutError:
            return None
        return None


class HttpRoleSessions(_HttpPlaneClient):
    """Start a role session, preserving its join key across bounded retries."""

    _timeout = 15.0

    async def discard(self, session_id: str) -> None:
        """Keep the unused session until a remote discard endpoint is available."""
        _record_kept_role_session()
        _logger.debug("Remote discard is unavailable; keeping role session %s", session_id)

    async def create(self, request: RoleSessionRequest) -> RoleSessionReply:
        if self._clock() < self._auth_retry_at:
            raise OmnigentError("Plane authentication failed", code=ErrorCode.FORBIDDEN)
        if request.authority is None:
            request = request.model_copy(update={"authority": RoleSessionAuthority.capture()})
        slice_key = request.fields.get("host_id")
        headers = {OMNIGENT_SLICE_KEY_HEADER: slice_key} if isinstance(slice_key, str) else {}
        try:
            async with asyncio.timeout(self._timeout):
                for attempt in range(2):
                    try:
                        response = await self._client.post(
                            "/internal/v1/role-sessions",
                            json=request.model_dump(),
                            headers=headers,
                        )
                    except httpx.RequestError:
                        if attempt == 0:
                            continue
                        break
                    if response.status_code == 400:
                        try:
                            remedy = response.json()
                        except ValueError:
                            break
                        if (
                            isinstance(remedy, dict)
                            and remedy.get("code") == ErrorCode.WRONG_REPLICA
                            and remedy.get("slice_key_header") == OMNIGENT_SLICE_KEY_HEADER
                            and "slice_key" in remedy
                            and (
                                remedy["slice_key"] is None or isinstance(remedy["slice_key"], str)
                            )
                        ):
                            headers = (
                                {OMNIGENT_SLICE_KEY_HEADER: remedy["slice_key"]}
                                if remedy["slice_key"] is not None
                                else {}
                            )
                            if attempt == 0:
                                continue
                            raise WrongReplicaError(
                                "The role session's host is on another replica",
                                host_id=str(request.fields.get("host_id", "")),
                            )
                        break
                    if response.status_code == 401:
                        try:
                            error = PlaneError.model_validate(response.json())
                            account_revoked = error.code == "account_revoked"
                        except ValueError:
                            account_revoked = False
                        if account_revoked:
                            raise OmnigentError(
                                "Account authority has been revoked", code=ErrorCode.UNAUTHORIZED
                            )
                    if response.status_code in (401, 403):
                        self._auth_retry_at = self._clock() + 60.0
                        _logger.error(
                            "Plane authentication failed; role starts paused for 60 seconds"
                        )
                        raise OmnigentError(
                            "Plane authentication failed", code=ErrorCode.FORBIDDEN
                        )
                    if response.status_code == 200:
                        try:
                            reply = RoleSessionReply.model_validate(response.json())
                        except ValueError:
                            break
                        return reply
                    if response.status_code == 503 and attempt == 0:
                        continue
                    if response.status_code in (404, 409, 422):
                        major, separator, minor = response.headers.get(
                            PLANE_API_HEADER, ""
                        ).partition(".")
                        if (
                            major != PLANE_API_VERSION.partition(".")[0]
                            or not separator
                            or not minor.isdecimal()
                        ):
                            break
                        try:
                            refusal = PlaneError.model_validate(response.json())
                        except ValueError:
                            break
                        expected = {404: "gone", 409: "conflict", 422: "invalid"}[
                            response.status_code
                        ]
                        if refusal.code != expected:
                            break
                    code = {
                        404: ErrorCode.NOT_FOUND,
                        409: ErrorCode.CONFLICT,
                        422: ErrorCode.INVALID_INPUT,
                    }.get(response.status_code)
                    if code is not None:
                        try:
                            message = PlaneError.model_validate(response.json()).message
                        except ValueError:
                            message = "Role session creation was refused"
                        if code == ErrorCode.INVALID_INPUT:
                            _logger.error("Role session settings were refused as invalid")
                        raise OmnigentError(message, code=code)
                    break
        except TimeoutError:
            pass
        raise OmnigentError(
            "The role session has not finished starting; retry the request",
            code=ErrorCode.RUNNER_UNAVAILABLE,
        )
