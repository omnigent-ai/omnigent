"""Size caps on A2UI request bodies, enforced before the body is parsed.

Register a capped POST route with :func:`limited_post`::

    @limited_post(router, "/sessions/{session_id}/a2ui/surfaces/close",
                  max_body_bytes=CLOSE_BODY_MAX_BYTES, response_model=...)
    async def close_surface(...): ...

The route answers 404 while A2UI is off, then refuses a body over the cap
with 413 ``PAYLOAD_TOO_LARGE``: by its ``Content-Length``, or, for a body
sent without one, as soon as the bytes read pass the cap.
"""

from __future__ import annotations

from collections.abc import Callable, Coroutine
from typing import Any, TypeVar

from fastapi import APIRouter, HTTPException, Request, Response
from fastapi.responses import JSONResponse
from fastapi.routing import APIRoute
from starlette.types import Message

from omnigent import a2ui_integration
from omnigent_a2ui.protocol import MAX_CALL_BYTES, A2uiValidationError

PAYLOAD_TOO_LARGE = "PAYLOAD_TOO_LARGE"
RENDER_BODY_MAX_BYTES = MAX_CALL_BYTES + 16 * 1024
CLOSE_BODY_MAX_BYTES = 4 * 1024

Endpoint = TypeVar("Endpoint", bound=Callable[..., Any])


def a2ui_enabled(request: Request) -> bool:
    """Whether this server has the A2UI service and its feature flag on."""
    return a2ui_integration.enabled(request.app.state)


class _BodyTooLargeError(HTTPException):
    """Raised while reading; FastAPI passes HTTP errors through body parsing."""

    def __init__(self) -> None:
        super().__init__(status_code=413)


def _too_large(max_bytes: int) -> JSONResponse:
    error = A2uiValidationError(PAYLOAD_TOO_LARGE, f"request body is over {max_bytes} bytes")
    return JSONResponse(status_code=413, content={"error": error.to_dict()})


def _capped(request: Request, max_bytes: int) -> Request:
    """``request`` with a body stream that fails once it passes ``max_bytes``."""
    received = 0

    async def receive() -> Message:
        nonlocal received
        message = await request.receive()
        if message["type"] == "http.request":
            received += len(message.get("body", b""))
            if received > max_bytes:
                raise _BodyTooLargeError
        return message

    return Request(request.scope, receive)


def _body_limit_route(max_bytes: int) -> type[APIRoute]:
    class BodyLimitRoute(APIRoute):
        def get_route_handler(self) -> Callable[[Request], Coroutine[Any, Any, Response]]:
            handler = super().get_route_handler()

            async def limited(request: Request) -> Response:
                if not a2ui_enabled(request):
                    return JSONResponse(
                        status_code=404,
                        content={"detail": "A2UI surfaces are not enabled on this server"},
                    )
                declared = request.headers.get("content-length", "")
                if declared.isdigit() and int(declared) > max_bytes:
                    return _too_large(max_bytes)
                try:
                    return await handler(_capped(request, max_bytes))
                except _BodyTooLargeError:
                    return _too_large(max_bytes)

            return limited

    return BodyLimitRoute


def limited_post(
    router: APIRouter, path: str, *, max_body_bytes: int, **route_options: Any
) -> Callable[[Endpoint], Endpoint]:
    """Register the decorated endpoint as a POST on ``router`` with a capped body.

    :param max_body_bytes: Largest body accepted, e.g. :data:`CLOSE_BODY_MAX_BYTES`.
    :param route_options: Passed to :meth:`APIRouter.add_api_route`, e.g.
        ``response_model`` and ``responses``.
    """

    def register(endpoint: Endpoint) -> Endpoint:
        router.add_api_route(
            path,
            endpoint,
            methods=["POST"],
            route_class_override=_body_limit_route(max_body_bytes),
            **route_options,
        )
        return endpoint

    return register
