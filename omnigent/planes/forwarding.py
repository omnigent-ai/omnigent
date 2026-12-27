"""Stream served-now public requests to the project plane without adding identity."""

from __future__ import annotations

import ipaddress
import json

import httpx
from starlette.datastructures import Headers
from starlette.requests import Request
from starlette.responses import JSONResponse, Response, StreamingResponse
from starlette.routing import BaseRoute, Match
from starlette.types import ASGIApp, Receive, Scope, Send

from omnigent.planes.api import PLANE_TOKEN_HEADER, TICKET_WRITE_PATH
from omnigent.planes.handlers import PlaneAuth

PLANE_PEER_HEADER = "X-Omnigent-Plane-Peer"

_HOP_HEADERS = frozenset(
    {
        b"connection",
        b"keep-alive",
        b"proxy-authenticate",
        b"proxy-authorization",
        b"te",
        b"trailer",
        b"transfer-encoding",
        b"upgrade",
        PLANE_TOKEN_HEADER.lower().encode(),
        PLANE_PEER_HEADER.lower().encode(),
    }
)


def _headers(headers: list[tuple[bytes, bytes]]) -> list[tuple[bytes, bytes]]:
    connections = {
        name.strip().lower()
        for key, value in headers
        if key.lower() == b"connection"
        for name in value.split(b",")
    }
    return [
        (key, value) for key, value in headers if key.lower() not in _HOP_HEADERS | connections
    ]


def _matches(scope: Scope, routes: tuple[BaseRoute, ...], base_path: str) -> bool:
    matching_scope = dict(scope)
    if base_path and scope["path"].startswith(base_path + "/"):
        matching_scope["path"] = scope["path"][len(base_path) :]
    return any(route.matches(matching_scope)[0] == Match.FULL for route in routes)


class ProjectRoutesOnly:
    """Authenticate private project requests and reject unserved paths and methods."""

    def __init__(
        self,
        app: ASGIApp,
        *,
        routes: tuple[BaseRoute, ...],
        auth: PlaneAuth,
        base_path: str = "",
        internal_app: ASGIApp | None = None,
    ) -> None:
        self.app, self.routes, self.auth, self.base_path = app, routes, auth, base_path
        self.internal_app = internal_app

    async def __call__(self, scope: Scope, receive: Receive, send: Send) -> None:
        if scope["type"] == "websocket":
            await send({"type": "websocket.close", "code": 1008})
            return
        if scope["type"] not in {"http", "lifespan"}:
            return
        if scope["type"] == "http":
            if not _matches(scope, self.routes, self.base_path):
                if self.internal_app is not None and (
                    scope["path"] == TICKET_WRITE_PATH
                    or scope["path"].startswith(TICKET_WRITE_PATH + "/")
                ):
                    await self.internal_app(scope, receive, send)
                else:
                    await Response(status_code=404)(scope, receive, send)
                return
            headers = Headers(scope=scope)
            if not self.auth.authenticate(headers):
                await Response(status_code=401)(scope, receive, send)
                return
            peer = None
            if PLANE_PEER_HEADER in headers:
                try:
                    value = json.loads(headers[PLANE_PEER_HEADER])
                    if value is not None:
                        if not (
                            isinstance(value, list)
                            and len(value) == 2
                            and isinstance(value[0], str)
                            and isinstance(value[1], int)
                            and 0 <= value[1] <= 65535
                        ):
                            raise ValueError("Invalid peer")
                        ipaddress.ip_address(value[0])
                        peer = (value[0], value[1])
                except (ValueError, TypeError):
                    await Response(status_code=400)(scope, receive, send)
                    return
            # Only the authenticated private transport can restore an original peer.
            scope = dict(scope)
            scope["client"] = peer
            scope["headers"] = _headers(scope["headers"])
        await self.app(scope, receive, send)


class ProjectForwarder:
    """Match the recorded served-now routes; let the project app authenticate callers."""

    def __init__(
        self,
        app: ASGIApp,
        *,
        routes: tuple[BaseRoute, ...],
        socket_path: str,
        token: str,
        base_path: str = "",
    ) -> None:
        self.app = app
        self.routes = routes
        self.socket_path = socket_path
        self.token = token
        self.base_path = base_path

    async def __call__(self, scope: Scope, receive: Receive, send: Send) -> None:
        if scope["type"] != "http":
            await self.app(scope, receive, send)
            return
        if not _matches(scope, self.routes, self.base_path):
            await self.app(scope, receive, send)
            return
        request = Request(scope, receive)
        raw_path = scope.get("raw_path", scope["path"].encode())
        if scope.get("query_string"):
            raw_path += b"?" + scope["query_string"]
        url = httpx.URL(scheme="http", host="project-plane", raw_path=raw_path)
        transport = httpx.AsyncHTTPTransport(uds=self.socket_path)
        async with httpx.AsyncClient(transport=transport, trust_env=False, timeout=5) as client:
            try:
                upstream = await client.send(
                    client.build_request(
                        scope["method"],
                        url,
                        headers=[
                            *_headers(scope["headers"]),
                            (PLANE_TOKEN_HEADER.encode(), self.token.encode()),
                            (PLANE_PEER_HEADER.encode(), json.dumps(scope.get("client")).encode()),
                        ],
                        content=request.stream(),
                    ),
                    stream=True,
                )
            except httpx.HTTPError:
                await JSONResponse({"detail": "Project plane is unavailable"}, status_code=503)(
                    scope, receive, send
                )
                return
            try:
                response = StreamingResponse(
                    upstream.aiter_raw(), status_code=upstream.status_code
                )
                response.raw_headers = _headers(upstream.headers.raw)
                await response(scope, receive, send)
            finally:
                await upstream.aclose()
