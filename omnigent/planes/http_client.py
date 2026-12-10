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
    DELEGATED_ROLE_SESSION_PATH,
    PLANE_API_HEADER,
    PLANE_API_VERSION,
    PLANE_TOKEN_HEADER,
    ROLE_DELEGATION_HEADER,
    ROLE_SESSION_PATH,
    ROLE_SESSION_RESTART_PATH,
    PlaneError,
    RoleSessionAuthority,
    RoleSessionReply,
    RoleSessionRequest,
    RoleSessionRestartReply,
    RoleSessionRestartRequest,
    SessionEventsRequest,
    SessionEventsUnsupported,
    TurnDeliveryReply,
    TurnDeliveryRequest,
    WithdrawForwardsReply,
    WithdrawForwardsRequest,
)
from omnigent.runtime.telemetry import telemetry_guarded

_logger = logging.getLogger(__name__)


@telemetry_guarded
def _record_kept_role_session() -> None:
    """Count role sessions retained after a losing start."""
    otel_metrics.get_meter("omnigent.planes").create_counter(
        "omnigent.planes.role_sessions.kept",
        unit="{session}",
        description="Role sessions retained after a losing start.",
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

    async def withdraw_forwards(
        self, session_id: str, workspace_id: int, project_id: str, binding_id: str
    ) -> int:
        """Ask the session plane to drop queued forwards; ``0`` from one that predates it.

        :raises RuntimeError: When the session plane refuses or can't be reached.
        """
        if self._clock() < self._auth_retry_at:
            raise RuntimeError("Plane requests are paused after authentication failed")
        request = WithdrawForwardsRequest(
            workspace_id=workspace_id,
            project_id=project_id,
            session_id=session_id,
            binding_id=binding_id,
        )
        async with asyncio.timeout(5):
            response = await self._client.post(
                "/internal/v1/turns/withdraw-forwards", json=request.model_dump()
            )
        if response.status_code in (401, 403):
            self._auth_retry_at = self._clock() + 60.0
            _logger.error("Plane authentication failed; turn delivery paused for 60 seconds")
            raise RuntimeError("Plane authentication failed")
        if response.status_code == 200:
            try:
                return WithdrawForwardsReply.model_validate(response.json()).dropped
            except (ValueError, ValidationError) as exc:
                raise RuntimeError("Invalid reply to withdrawing queued forwards") from exc
        if response.status_code in (404, 405) and response.headers.get(PLANE_API_HEADER):
            try:
                code = PlaneError.model_validate(response.json()).code
            except (ValueError, ValidationError):
                code = None
            if response.status_code == 405 or code != "gone":
                _logger.warning("The session plane can't withdraw queued forwards; skipped")
            return 0
        raise RuntimeError(f"Withdrawing queued forwards was refused ({response.status_code})")


class HttpRoleSessions(_HttpPlaneClient):
    """Start a role session, preserving its join key across bounded retries."""

    _timeout = 40.0

    async def discard(self, session_id: str) -> None:
        """Keep the unused session until a remote discard endpoint is available."""
        _record_kept_role_session()
        _logger.debug("Remote discard is unavailable; keeping role session %s", session_id)

    async def restart(self, request: RoleSessionRestartRequest) -> RoleSessionRestartReply:
        if self._clock() < self._auth_retry_at:
            raise OmnigentError("Plane authentication failed", code=ErrorCode.FORBIDDEN)
        if request.authority is None:
            request = request.model_copy(update={"authority": RoleSessionAuthority.capture()})
        headers = (
            {OMNIGENT_SLICE_KEY_HEADER: request.host_id} if request.host_id is not None else {}
        )
        try:
            async with asyncio.timeout(65):
                for attempt in range(2):
                    try:
                        response = await self._client.post(
                            ROLE_SESSION_RESTART_PATH,
                            json=request.model_dump(),
                            headers=headers,
                            timeout=65,
                        )
                    except httpx.RequestError:
                        break
                    try:
                        body = response.json()
                    except ValueError:
                        break
                    if not isinstance(body, dict):
                        break
                    if response.status_code == 400:
                        if (
                            body.get("code") == ErrorCode.WRONG_REPLICA
                            and body.get("slice_key_header") == OMNIGENT_SLICE_KEY_HEADER
                            and "slice_key" in body
                            and (body["slice_key"] is None or isinstance(body["slice_key"], str))
                        ):
                            headers = (
                                {OMNIGENT_SLICE_KEY_HEADER: body["slice_key"]}
                                if body["slice_key"] is not None
                                else {}
                            )
                            if attempt == 0:
                                continue
                        break
                    if response.status_code == 401 and body.get("code") == "account_revoked":
                        raise OmnigentError(
                            "Account authority has been revoked", code=ErrorCode.UNAUTHORIZED
                        )
                    if response.status_code in (401, 403):
                        self._auth_retry_at = self._clock() + 60.0
                        raise OmnigentError(
                            "Plane authentication failed", code=ErrorCode.FORBIDDEN
                        )
                    if response.status_code == 200:
                        try:
                            return RoleSessionRestartReply.model_validate(body)
                        except ValidationError:
                            break
                    if (
                        response.status_code in (404, 405)
                        and response.headers.get(PLANE_API_HEADER)
                        and (response.status_code == 405 or body.get("code") == "not_found")
                    ):
                        raise OmnigentError(
                            "The session plane is too old to restart role sessions",
                            code=ErrorCode.INVALID_INPUT,
                        )
                    if response.status_code in (404, 409, 422, 503):
                        code = {
                            404: ErrorCode.NOT_FOUND,
                            409: ErrorCode.CONFLICT,
                            422: ErrorCode.INVALID_INPUT,
                            503: ErrorCode.RUNNER_UNAVAILABLE,
                        }[response.status_code]
                        if isinstance(body.get("message"), str):
                            raise OmnigentError(body["message"], code=code)
                    break
        except TimeoutError:
            pass
        raise OmnigentError(
            "The role session restart outcome is unknown; check it before retrying",
            code=ErrorCode.RUNNER_UNAVAILABLE,
        )

    async def _require_delegation_support(
        self, headers: dict[str, str], *, recovering: bool
    ) -> None:
        response = await self._client.options(DELEGATED_ROLE_SESSION_PATH, headers=headers)
        if response.status_code in (401, 403):
            self._auth_retry_at = self._clock() + 60.0
            raise OmnigentError("Plane authentication failed", code=ErrorCode.FORBIDDEN)
        try:
            supported = (
                response.status_code == 200 and response.json().get("starter_authority") is True
            )
        except (ValueError, AttributeError):
            supported = False
        if not supported:
            unsupported = bool(response.headers.get(PLANE_API_HEADER)) and (
                response.status_code in (404, 405, 200)
            )
            raise OmnigentError(
                "The session plane does not support Manager role starts",
                code=ErrorCode.INVALID_INPUT
                if unsupported and not recovering
                else ErrorCode.RUNNER_UNAVAILABLE,
            )

    async def create(
        self, request: RoleSessionRequest, *, recovering: bool = False
    ) -> RoleSessionReply:
        if self._clock() < self._auth_retry_at:
            raise OmnigentError("Plane authentication failed", code=ErrorCode.FORBIDDEN)
        if request.authority is None:
            request = request.model_copy(update={"authority": RoleSessionAuthority.capture()})
        slice_key = request.fields.get("host_id")
        headers = {OMNIGENT_SLICE_KEY_HEADER: slice_key} if isinstance(slice_key, str) else {}
        delegated = request.starter_authority is not None or request.started_by is not None
        path = DELEGATED_ROLE_SESSION_PATH if delegated else ROLE_SESSION_PATH
        try:
            async with asyncio.timeout(self._timeout):
                for attempt in range(2):
                    dispatched = False
                    try:
                        if delegated:
                            await self._require_delegation_support(headers, recovering=recovering)
                        # The distinct route also refuses an old receiver after the probe.
                        dispatched = True
                        response = await self._client.post(
                            path,
                            json=request.model_dump(
                                exclude={
                                    field
                                    for field in (
                                        "client_surface",
                                        "browser_agent_tools",
                                        "started_by",
                                        "starter_authority",
                                    )
                                    if getattr(request, field) is None
                                }
                            ),
                            headers=headers,
                        )
                    except httpx.RequestError:
                        recovering = recovering or dispatched
                        if attempt == 0:
                            continue
                        break
                    except OmnigentError as exc:
                        if exc.code != ErrorCode.RUNNER_UNAVAILABLE:
                            raise
                        if attempt == 0:
                            continue
                        break
                    if (
                        delegated
                        and response.status_code in (404, 405)
                        and response.headers.get(ROLE_DELEGATION_HEADER) != "1"
                    ):
                        # An old disabled receiver's "gone" cannot settle a prior dispatch.
                        if recovering or not response.headers.get(PLANE_API_HEADER):
                            break
                        raise OmnigentError(
                            "The session plane does not support Manager role starts",
                            code=ErrorCode.INVALID_INPUT,
                        )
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
                        recovering = True
                        continue
                    if response.status_code in (404, 405) and response.headers.get(
                        PLANE_API_HEADER
                    ):
                        try:
                            unknown_route = (
                                PlaneError.model_validate(response.json()).code == "not_found"
                            )
                        except ValueError:
                            unknown_route = False
                        if response.status_code == 405 or unknown_route:
                            raise OmnigentError(
                                "The session plane is too old to start role sessions",
                                code=ErrorCode.RUNNER_UNAVAILABLE
                                if delegated and recovering
                                else ErrorCode.INVALID_INPUT,
                            )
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


class HttpSessionEvents:
    """Send each disposable batch once, with a two-second deadline."""

    def __init__(
        self,
        *,
        token: str,
        base_url: str = "http://project-plane",
        transport: httpx.AsyncBaseTransport | None = None,
        clock: Callable[[], float] = time.monotonic,
    ) -> None:
        if not token:
            raise ValueError("A nonempty plane token is required")
        self._client = httpx.AsyncClient(
            base_url=base_url,
            transport=transport,
            timeout=2.0,
            headers={PLANE_TOKEN_HEADER: token},
            trust_env=False,
        )
        self._clock = clock
        self._auth_retry_at = 0.0
        self._capability = (False, 0.0)

    def ready(self) -> bool:
        supported, expires = self._capability
        return supported and self._clock() < expires

    @staticmethod
    def _minor(response: httpx.Response) -> int | None:
        major, separator, minor = response.headers.get(PLANE_API_HEADER, "").partition(".")
        if major == "1" and separator and minor.isdecimal() and len(minor) < 10:
            return int(minor)
        return None

    async def probe(self, project_id: str) -> None:
        if self._clock() < self._capability[1]:
            return
        supported = False
        try:
            async with asyncio.timeout(2):
                response = await self._client.options(
                    f"/internal/v1/projects/{quote(project_id, safe='')}/session-events",
                    headers={"X-Databricks-Omnigent-Slice-Key": project_id},
                )
            minor = self._minor(response)
            supported = (
                response.status_code in (200, 204, 405) and minor is not None and minor >= 1
            )
        except (httpx.RequestError, TimeoutError):
            _logger.warning("Session event capability probe failed; keeping local callbacks")
        if not supported:
            _logger.warning("Session events are unsupported; keeping local callbacks")
        self._capability = (supported, self._clock() + 300.0)

    async def send(self, project_id: str, request: SessionEventsRequest) -> None:
        await self.probe(project_id)
        if not self.ready():
            raise SessionEventsUnsupported("Session events have not been advertised")
        if self._clock() < self._auth_retry_at:
            raise RuntimeError("Session event delivery is paused after authentication failed")
        async with asyncio.timeout(2):
            response = await self._client.post(
                f"/internal/v1/projects/{quote(project_id, safe='')}/session-events",
                json=request.model_dump(mode="json"),
                headers={"X-Databricks-Omnigent-Slice-Key": project_id},
            )
        if response.status_code in (401, 403):
            self._auth_retry_at = self._clock() + 60.0
            _logger.error("Plane authentication failed; session events paused for 60 seconds")
        minor = self._minor(response)
        if (response.status_code in (404, 405) and response.headers.get(PLANE_API_HEADER)) or (
            minor is not None and minor < 1
        ):
            self._capability = (False, self._clock() + 300.0)
            _logger.warning("Session events are unsupported; falling back to local callbacks")
            raise SessionEventsUnsupported("Session event endpoint is unsupported")
        if response.status_code != 200:
            raise RuntimeError(f"Session event batch was refused ({response.status_code})")

    async def aclose(self) -> None:
        await self._client.aclose()

    async def __aenter__(self) -> "HttpSessionEvents":
        return self

    async def __aexit__(self, *_exc: object) -> None:
        await self.aclose()
