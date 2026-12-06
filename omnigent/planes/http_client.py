"""Bounded HTTP requests without access to session storage."""

import asyncio
import logging
import time
from collections.abc import Callable
from urllib.parse import quote

import httpx
from pydantic import ValidationError

from omnigent.planes.api import (
    PLANE_API_HEADER,
    PLANE_API_VERSION,
    PLANE_TOKEN_HEADER,
    PlaneError,
    TurnDeliveryReply,
    TurnDeliveryRequest,
    UserProjectsChangedRequest,
)

_logger = logging.getLogger(__name__)


def _plane_error(response: httpx.Response) -> PlaneError | None:
    """Read a versioned plane error without trusting intermediary error pages."""
    major, separator, minor = response.headers.get(PLANE_API_HEADER, "").partition(".")
    if major != PLANE_API_VERSION.partition(".")[0] or not separator or not minor.isdecimal():
        return None
    try:
        return PlaneError.model_validate(response.json())
    except (ValueError, ValidationError):
        return None


class HttpTurnDelivery:
    """Accept a turn through the private API, keeping ambiguous outcomes pending."""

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
            timeout=5.0,
            headers={PLANE_TOKEN_HEADER: token},
            trust_env=False,
        )
        self._clock = clock
        self._auth_retry_at = 0.0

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
                        error = _plane_error(response)
                        if error is None:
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

    async def aclose(self) -> None:
        await self._client.aclose()

    async def __aenter__(self) -> "HttpTurnDelivery":
        return self

    async def __aexit__(self, *_exc: object) -> None:
        await self.aclose()


class HttpUserProjectEvents:
    """Send best-effort project refreshes with a one-second total budget."""

    def __init__(
        self,
        *,
        token: str,
        base_url: str = "http://session-plane",
        transport: httpx.AsyncBaseTransport | None = None,
    ) -> None:
        if not token:
            raise ValueError("A nonempty plane token is required")
        self._client = httpx.AsyncClient(
            base_url=base_url,
            transport=transport,
            timeout=1.0,
            headers={PLANE_TOKEN_HEADER: token},
            trust_env=False,
        )

    async def projects_changed(
        self, user_id: str | None, request: UserProjectsChangedRequest
    ) -> None:
        # Single-user mode already uses this shared discovery-stream key.
        user_key = user_id if user_id is not None else "__all__"
        encoded_key = quote(user_key, safe="")
        if user_key in (".", ".."):
            # Keep HTTP clients from normalizing a whole-segment dot identity.
            encoded_key = encoded_key.replace(".", "%2E")
        try:
            async with asyncio.timeout(1):
                response = await self._client.post(
                    f"/internal/v1/users/{encoded_key}/projects-changed",
                    json=request.model_dump(),
                )
                if response.status_code in (401, 403):
                    _logger.error("Plane authentication failed; project refresh was dropped")
                    return
                if response.status_code in (404, 405):
                    error = _plane_error(response)
                    if response.status_code == 404 and error is not None and error.code == "gone":
                        return
                    from omnigent.planes.inprocess import InProcessUserProjectEvents

                    _logger.warning("Project refresh endpoint is unsupported; publishing locally")
                    await InProcessUserProjectEvents().projects_changed(user_id, request)
                    return
                response.raise_for_status()
        except (httpx.HTTPError, TimeoutError) as exc:
            # Do not log response bodies, URLs or credentials.
            _logger.warning("Project refresh was dropped (%s)", type(exc).__name__)

    async def aclose(self) -> None:
        await self._client.aclose()

    async def __aenter__(self) -> "HttpUserProjectEvents":
        return self

    async def __aexit__(self, *_exc: object) -> None:
        await self.aclose()
