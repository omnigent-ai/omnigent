"""Stream served-now public requests to the project plane without adding identity."""

from __future__ import annotations

import httpx
from starlette.requests import Request
from starlette.responses import JSONResponse, Response, StreamingResponse
from starlette.routing import BaseRoute, Match
from starlette.types import ASGIApp, Receive, Scope, Send

from omnigent.planes.api import PLANE_TOKEN_HEADER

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
    """Return 404 for unserved methods as well as unserved paths on the project socket."""

    def __init__(
        self, app: ASGIApp, *, routes: tuple[BaseRoute, ...], base_path: str = ""
    ) -> None:
        self.app, self.routes, self.base_path = app, routes, base_path

    async def __call__(self, scope: Scope, receive: Receive, send: Send) -> None:
        if scope["type"] == "http" and not _matches(scope, self.routes, self.base_path):
            await Response(status_code=404)(scope, receive, send)
            return
        await self.app(scope, receive, send)


class ProjectForwarder:
    """Match the recorded served-now routes; let the project app authenticate callers."""

    def __init__(
        self, app: ASGIApp, *, routes: tuple[BaseRoute, ...], socket_path: str, base_path: str = ""
    ) -> None:
        self.app = app
        self.routes = routes
        self.socket_path = socket_path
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
                        headers=_headers(scope["headers"]),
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
