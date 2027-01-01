"""The comment level is shown only to clients that advertise it."""

from __future__ import annotations

import httpx
import pytest
from starlette.applications import Starlette
from starlette.datastructures import Headers
from starlette.requests import Request
from starlette.responses import JSONResponse
from starlette.routing import Route
from starlette.types import Message, Receive, Scope, Send

from omnigent.server.auth import LEVEL_COMMENT, LEVEL_EDIT, LEVEL_OWNER, LEVEL_READ
from omnigent.server.client_capabilities import (
    _MAX_CAPABILITY_QUERY_BYTES,
    ELICITATION_OUTCOMES_HEADER,
    PERMISSION_LEVELS_HEADER,
    PERMISSION_LEVELS_QUERY_PARAM,
    ClientCapabilitiesMiddleware,
    client_permission_level,
    client_shows_expired_answers,
)
from omnigent.server.schemas import PermissionObject, SessionListItem, SessionResponse


def _app(level: int | None) -> Starlette:
    async def sessions(_request: Request) -> JSONResponse:
        row = SessionListItem(
            id="conv_1",
            agent_id="a",
            status="idle",
            created_at=1,
            updated_at=1,
            permission_level=level,
        )
        return JSONResponse({"data": [row.model_dump(mode="json")]})

    async def session(_request: Request) -> JSONResponse:
        payload = SessionResponse(
            id="conv_1", agent_id="a", status="idle", created_at=1, permission_level=level
        ).model_dump(mode="json")
        return JSONResponse(payload)

    app = Starlette(routes=[Route("/session", session), Route("/sessions", sessions)])
    app.add_middleware(ClientCapabilitiesMiddleware)
    return app


async def _level(app: Starlette, headers: dict[str, str]) -> int | None:
    """The level the single-session and list responses report; they must agree."""
    async with httpx.AsyncClient(
        transport=httpx.ASGITransport(app=app), base_url="http://test"
    ) as client:
        single = (await client.get("/session", headers=headers)).json()["permission_level"]
        listed = (await client.get("/sessions", headers=headers)).json()["data"][0]
    assert listed["permission_level"] == single
    return single


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "header, expected",
    [
        ({}, LEVEL_READ),
        ({PERMISSION_LEVELS_HEADER: "comment"}, LEVEL_COMMENT),
        ({PERMISSION_LEVELS_HEADER: " Comment , future"}, LEVEL_COMMENT),
        ({PERMISSION_LEVELS_HEADER: "future"}, LEVEL_READ),
    ],
)
async def test_comment_level_needs_the_capability_header(
    header: dict[str, str], expected: int
) -> None:
    assert await _level(_app(LEVEL_COMMENT), header) == expected


@pytest.mark.asyncio
@pytest.mark.parametrize("level", [None, LEVEL_READ, LEVEL_EDIT, LEVEL_OWNER])
async def test_other_levels_are_unchanged(level: int | None) -> None:
    assert await _level(_app(level), {}) == level


def test_serializing_outside_a_request_masks_the_comment_level() -> None:
    dumped = SessionResponse(
        id="conv_1", agent_id="a", status="idle", created_at=1, permission_level=LEVEL_COMMENT
    ).model_dump()
    assert dumped["permission_level"] == LEVEL_READ


def _grant_app(level: int) -> Starlette:
    async def grant(_request: Request) -> JSONResponse:
        payload = PermissionObject(
            user_id="bob@example.com", conversation_id="conv_1", level=level
        ).model_dump(mode="json")
        return JSONResponse(payload)

    app = Starlette(routes=[Route("/permission", grant)])
    app.add_middleware(ClientCapabilitiesMiddleware)
    return app


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "level, header, expected",
    [
        (LEVEL_COMMENT, {}, LEVEL_READ),
        (LEVEL_COMMENT, {PERMISSION_LEVELS_HEADER: "comment"}, LEVEL_COMMENT),
        (LEVEL_EDIT, {}, LEVEL_EDIT),
        (LEVEL_OWNER, {}, LEVEL_OWNER),
    ],
)
async def test_grant_objects_follow_the_capability_header(
    level: int, header: dict[str, str], expected: int
) -> None:
    """Older Share dialogs only know read/edit, so a comment grant reads as read."""
    async with httpx.AsyncClient(
        transport=httpx.ASGITransport(app=_grant_app(level)), base_url="http://test"
    ) as client:
        assert (await client.get("/permission", headers=header)).json()["level"] == expected


_ADVERTISED = f"{PERMISSION_LEVELS_QUERY_PARAM}=comment".encode()


async def _handshake_level(scope_type: str, query: bytes) -> int:
    """The comment level an app behind the middleware serializes for this request."""
    seen: list[int] = []

    async def app(_scope: Scope, _receive: Receive, _send: Send) -> None:
        seen.append(client_permission_level(LEVEL_COMMENT))

    async def receive() -> Message:
        raise AssertionError("the middleware reads no messages")

    async def send(_message: Message) -> None:
        raise AssertionError("the middleware sends no messages")

    scope = {
        "type": scope_type,
        "path": "/v1/sessions/updates",
        "headers": [],
        "query_string": query,
    }
    await ClientCapabilitiesMiddleware(app)(scope, receive, send)
    return seen[0]


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "scope_type, query, expected",
    [
        ("websocket", _ADVERTISED, LEVEL_COMMENT),
        (
            "websocket",
            b"x="
            + b"a" * (_MAX_CAPABILITY_QUERY_BYTES - len(_ADVERTISED) - 3)
            + b"&"
            + _ADVERTISED,
            LEVEL_COMMENT,
        ),
        (
            "websocket",
            b"x="
            + b"a" * (_MAX_CAPABILITY_QUERY_BYTES - len(_ADVERTISED) - 2)
            + b"&"
            + _ADVERTISED,
            LEVEL_READ,
        ),
        ("http", _ADVERTISED, LEVEL_READ),
    ],
    ids=["handshake", "handshake-at-the-cap", "handshake-past-the-cap", "http"],
)
async def test_only_a_bounded_handshake_query_advertises_the_comment_level(
    scope_type: str, query: bytes, expected: int
) -> None:
    """HTTP clients advertise with the header; a query past the cap is never parsed."""
    assert await _handshake_level(scope_type, query) == expected


@pytest.mark.parametrize(
    "raw_headers, expected",
    [
        ({}, False),
        ({ELICITATION_OUTCOMES_HEADER: "expired"}, True),
        ({ELICITATION_OUTCOMES_HEADER.lower(): " future , Expired"}, True),
        ({ELICITATION_OUTCOMES_HEADER: "future"}, False),
        ({ELICITATION_OUTCOMES_HEADER: "expired-soon"}, False),
    ],
)
def test_expired_answers_need_the_outcomes_header(
    raw_headers: dict[str, str], expected: bool
) -> None:
    assert client_shows_expired_answers(Headers(raw_headers)) is expected
