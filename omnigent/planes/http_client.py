"""Bounded HTTP requests between the planes without access to their storage."""

import asyncio
import contextlib
import logging
import threading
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
    GUARDED_COMMENT_OPERATION,
    GUARDED_UPDATE_OPERATION,
    PLANE_API_HEADER,
    PLANE_API_VERSION,
    PLANE_TOKEN_HEADER,
    PRIORITY_CREATE_OPERATION,
    PRIORITY_UPDATE_OPERATION,
    ROLE_DELEGATION_HEADER,
    ROLE_SESSION_PATH,
    SESSION_PROMPT_ANSWER_PATH,
    TICKET_WRITE_HEADER,
    TICKET_WRITE_PATH,
    CommentReceipt,
    IntakeReceipt,
    PlaneError,
    RoleSessionAuthority,
    RoleSessionReply,
    RoleSessionRequest,
    SessionEventsRequest,
    SessionEventsUnsupported,
    SessionPromptAnswerReply,
    SessionPromptAnswerRequest,
    TicketActivityProjectUnavailable,
    TicketActivityRequest,
    TicketActivityUnsupported,
    TicketCommentRequest,
    TicketCreateRequest,
    TicketIntakeRequest,
    TicketReceipt,
    TicketUpdateReceipt,
    TicketUpdateRequest,
    TicketWriteError,
    TurnDeliveryReply,
    TurnDeliveryRequest,
    WithdrawForwardsReply,
    WithdrawForwardsRequest,
)
from omnigent.planes.ticket_writes import TicketWriteNotSent, WriteRequest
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


@telemetry_guarded
def _record_ticket_write_fallback(operation: str, code_class: str) -> None:
    """Count only writes whose remote request provably did not run."""
    otel_metrics.get_meter("omnigent.planes").create_counter(
        "omnigent.planes.ticket_writes.fallback",
        unit="{write}",
        description="Ticket writes dispatched locally because the remote route did not run.",
    ).add(1, {"op": operation, "code_class": code_class})


class HttpTicketWrites(_HttpPlaneClient):
    """Send once; signal proven refusals so callers can run their original local action."""

    supports_expected_last_position = True

    # The plane runs the write's push before it responds. The push is capped at
    # factory.notifications.PUSH_TIMEOUT_SECONDS (5 s); the rest is headroom for the write.
    _timeout = 15.0

    def __init__(
        self,
        *,
        token: str,
        base_url: str = "http://project-plane",
        transport: httpx.AsyncBaseTransport | Callable[[], httpx.AsyncBaseTransport] | None = None,
    ) -> None:
        if not token:
            raise ValueError("A nonempty plane token is required")
        self._token = token
        self._base_url = base_url
        self._transport = transport
        self._client_ready = False
        self._init_task: asyncio.Task[None] | None = None

    def _build_client(self) -> None:
        transport = self._transport() if callable(self._transport) else self._transport
        super().__init__(token=self._token, base_url=self._base_url, transport=transport)
        self._client_ready = True

    async def _initialize(self) -> None:
        try:
            await asyncio.to_thread(self._build_client)
        except BaseException:
            # Clear the shared build so the next write retries it.
            self._init_task = None
            raise

    async def _http(self) -> httpx.AsyncClient:
        # SSL setup reads certificate files, so the build runs off the event loop.
        if not self._client_ready:
            if self._init_task is None:
                self._init_task = asyncio.create_task(self._initialize())
            await asyncio.shield(self._init_task)
        return self._client

    async def aclose(self) -> None:
        if self._init_task is not None:
            with contextlib.suppress(Exception):
                await asyncio.shield(self._init_task)
        if self._client_ready:
            await super().aclose()

    async def create(self, request: TicketCreateRequest) -> TicketReceipt | TicketWriteError:
        operation = "create" if request.priority == 0 else PRIORITY_CREATE_OPERATION
        return await self._write(operation, request, TicketReceipt)

    async def update(self, request: TicketUpdateRequest) -> TicketUpdateReceipt | TicketWriteError:
        # Older receivers ignore unknown fields; a separate route prevents a lost guard.
        if request.expected_last_position is not None:
            operation = GUARDED_UPDATE_OPERATION
        elif request.priority is not None:
            operation = PRIORITY_UPDATE_OPERATION
        else:
            operation = "update"
        return await self._write(operation, request, TicketUpdateReceipt)

    async def comment(self, request: TicketCommentRequest) -> CommentReceipt | TicketWriteError:
        operation = (
            GUARDED_COMMENT_OPERATION if request.expected_last_position is not None else "comment"
        )
        return await self._write(operation, request, CommentReceipt)

    async def intake(self, request: TicketIntakeRequest) -> IntakeReceipt | TicketWriteError:
        return await self._write("intake", request, IntakeReceipt)

    @staticmethod
    def _unknown() -> TicketWriteError:
        return TicketWriteError(
            code="outcome_unknown",
            message="The write outcome is unknown; re-read the ticket before retrying. "
            "For a new ticket, check the target board before filing again.",
        )

    @staticmethod
    def _fallback_code(response: httpx.Response) -> str | None:
        # A handler marker always wins, including a future version's error response.
        if TICKET_WRITE_HEADER in response.headers:
            return None
        if response.status_code == 404:
            return "404"
        if response.status_code in (405, 501):
            return str(response.status_code)
        if response.status_code == 503 and (
            response.text.strip().lower() in {"no route", "no healthy upstream"}
            or response.headers.get("x-envoy-response-flags") in {"NR", "UH"}
        ):
            return "503_no_route"
        return None

    async def _write[Receipt: (TicketReceipt, TicketUpdateReceipt, CommentReceipt, IntakeReceipt)](
        self, operation: str, request: WriteRequest, receipt: type[Receipt]
    ) -> Receipt | TicketWriteError:
        try:
            async with asyncio.timeout(self._timeout):
                client = await self._http()
        except Exception as exc:
            raise self._not_sent(operation, type(exc).__name__) from exc
        try:
            async with asyncio.timeout(self._timeout):
                response = await client.post(
                    f"{TICKET_WRITE_PATH}/{operation}", json=request.model_dump(mode="json")
                )
        except (httpx.ConnectError, httpx.ConnectTimeout, httpx.PoolTimeout) as exc:
            # These phases finish before any HTTP request bytes are sent.
            code_class = type(exc).__name__
        except (httpx.RequestError, TimeoutError):
            return self._unknown()
        else:
            code_class = self._fallback_code(response)
            if code_class is None:
                try:
                    if response.status_code == 200:
                        return receipt.model_validate(response.json())
                    if TICKET_WRITE_HEADER in response.headers:
                        error = TicketWriteError.model_validate(response.json())
                        if error.status_code == response.status_code:
                            return self._unknown() if error.code == "outcome_unknown" else error
                except (ValueError, ValidationError):
                    pass
                if response.status_code in (401, 403):
                    return TicketWriteError(code="refused", message="Plane authentication failed")
                if response.status_code == 422 and TICKET_WRITE_HEADER not in response.headers:
                    return TicketWriteError(code="invalid", message="Invalid ticket write")
                return self._unknown()
        raise self._not_sent(operation, code_class)

    @staticmethod
    def _not_sent(operation: str, code_class: str) -> TicketWriteNotSent:
        _logger.warning("Ticket write fallback op=%s code=%s", operation, code_class)
        _record_ticket_write_fallback(operation, code_class)
        return TicketWriteNotSent()


class HttpTurnDelivery(_HttpPlaneClient):
    """Accept a turn through the private API, keeping ambiguous outcomes pending."""

    def __init__(
        self,
        *,
        token: str,
        base_url: str = "http://session-plane",
        transport: httpx.AsyncBaseTransport | None = None,
        clock: Callable[[], float] = time.monotonic,
        host_routed: bool = False,
    ) -> None:
        super().__init__(token=token, base_url=base_url, transport=transport, clock=clock)
        self.prompt_answers_reach_other_replicas = host_routed

    async def answer_prompt(self, request: SessionPromptAnswerRequest) -> SessionPromptAnswerReply:
        """Never retry an answer: only an old route's refusal is definitively unsupported."""
        if not self.prompt_answers_reach_other_replicas:
            return SessionPromptAnswerReply(outcome="unsupported")
        headers = {OMNIGENT_SLICE_KEY_HEADER: request.host_id} if request.host_id else {}
        try:
            response = await self._client.post(
                SESSION_PROMPT_ANSWER_PATH,
                json=request.model_dump(),
                headers=headers,
                timeout=15.0,
            )
            if response.status_code in (404, 405, 501):
                return SessionPromptAnswerReply(outcome="unsupported")
            if response.status_code in (401, 422):
                return SessionPromptAnswerReply(outcome="not_delivered")
            if response.status_code == 503:
                refusal = response.json()
                if isinstance(refusal, dict) and refusal.get("delivery_refused") is True:
                    return SessionPromptAnswerReply(outcome="not_delivered")
            if response.status_code == 200:
                return SessionPromptAnswerReply.model_validate(response.json())
            if response.status_code == 403:
                raise OmnigentError(
                    "The target server refused this prompt answer", code=ErrorCode.FORBIDDEN
                )
        except (httpx.ConnectError, httpx.ConnectTimeout):
            return SessionPromptAnswerReply(outcome="not_delivered")
        except (httpx.RequestError, ValueError):
            pass
        return SessionPromptAnswerReply(outcome="delivery_unknown")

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
                    if response.status_code in (404, 409, 422, 429):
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
                        expected = {404: "gone", 409: "conflict", 422: "invalid", 429: "capacity"}[
                            response.status_code
                        ]
                        if error.code != expected:
                            return None
                        if response.status_code == 429:
                            from omnigent.stores.factory_delivery import (
                                RECEIPT_MAX_AGE,
                                FactoryDeliveryDeferred,
                            )

                            if error.retry_after is not None:
                                raise FactoryDeliveryDeferred(
                                    max(0, min(error.retry_after, RECEIPT_MAX_AGE))
                                )
                            return None
                        if response.status_code == 409:
                            return True
                        if response.status_code == 422:
                            _logger.error("Turn delivery request was refused as invalid")
                        return (
                            False
                            if response.status_code == 404 or error.delivery_refused
                            else None
                        )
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
        delegated = request.starter_authority is not None or (
            request.started_by is not None and request.identity_source is None
        )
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
                                        "stopped_session_id",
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


class HttpTicketActivity:
    """Post ticket activity hints to the plane that holds a project's open sockets.

    The caller's client carries the base URL and plane token, so tests can aim it at an
    in-process plane app.
    """

    def __init__(self, client: httpx.Client) -> None:
        self._client = client

    def send(self, project_id: str, request: TicketActivityRequest) -> None:
        response = self._client.post(
            f"/internal/v1/projects/{quote(project_id, safe='')}/ticket-activity",
            json=request.model_dump(mode="json"),
            headers={"X-Databricks-Omnigent-Slice-Key": project_id},
            timeout=2.0,
        )
        if response.status_code == 404:
            raise TicketActivityUnsupported("The peer has no ticket activity route")
        if response.status_code == 409:
            raise TicketActivityProjectUnavailable("The peer does not serve this project")
        if response.status_code != 200:
            raise RuntimeError(f"Ticket activity was refused ({response.status_code})")


class LazyHttpTicketActivity:
    """Build the HTTP client on the first send, so its transport loads off the event loop.

    Nothing is built until a hint is sent. :meth:`close` closes only a client that was built,
    and a send after close builds nothing.
    """

    def __init__(self, build_client: Callable[[], httpx.Client]) -> None:
        self._build_client = build_client
        self._lock = threading.Lock()
        self._peer: HttpTicketActivity | None = None
        self._client: httpx.Client | None = None
        self._closed = False

    def send(self, project_id: str, request: TicketActivityRequest) -> None:
        with self._lock:
            if self._closed:
                return
            if self._peer is None:
                self._client = self._build_client()
                self._peer = HttpTicketActivity(self._client)
            peer = self._peer
        peer.send(project_id, request)

    def close(self) -> None:
        with self._lock:
            client, self._client = self._client, None
            self._peer = None
            self._closed = True
        if client is not None:
            client.close()
