"""Bounded HTTP turn delivery without access to session storage."""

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
    SessionEventsRequest,
    TurnDeliveryReply,
    TurnDeliveryRequest,
)

_logger = logging.getLogger(__name__)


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

    async def aclose(self) -> None:
        await self._client.aclose()

    async def __aenter__(self) -> "HttpTurnDelivery":
        return self

    async def __aexit__(self, *_exc: object) -> None:
        await self.aclose()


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

    async def send(self, project_id: str, request: SessionEventsRequest) -> None:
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
        if response.status_code != 200:
            raise RuntimeError(f"Session event batch was refused ({response.status_code})")

    async def aclose(self) -> None:
        await self._client.aclose()

    async def __aenter__(self) -> "HttpSessionEvents":
        return self

    async def __aexit__(self, *_exc: object) -> None:
        await self.aclose()
