"""Keeps the session credentials the server sent this runner, and attaches the right one.

Every session-init envelope may carry the session's credential: proof, to the server, that a
request comes from the runner hosting that session. The runner holds them in memory only.

A request carries a credential only while the runner is doing one session's work, named by
:func:`acting_for_session` where the work starts: a tool call, or a request the server sent
for that session. The credential is never chosen from the outgoing request's path or headers,
so one session's tool call that targets another session can't pick up the other's credential.
"""

from __future__ import annotations

import functools
from collections.abc import Callable, Coroutine, Iterator
from contextlib import contextmanager
from contextvars import ContextVar
from typing import Any, ParamSpec, TypeVar

import httpx
from starlette.types import ASGIApp, Receive, Scope, Send

from omnigent.runner.identity import SESSION_CREDENTIAL_HEADER

_Params = ParamSpec("_Params")
_Result = TypeVar("_Result")

_latest: dict[str, str] = {}
_acting_session: ContextVar[str | None] = ContextVar("omnigent_acting_session", default=None)


def remember_session_credential(session_id: str, credential: str | None) -> None:
    """Save *credential* from the session's latest init envelope.

    ``None`` means the envelope had none, from a server or tunnel without credentials,
    and leaves the saved one as it is.
    """
    if credential:
        _latest[session_id] = credential


def forget_session_credential(session_id: str) -> None:
    """Drop a deleted session's credential."""
    _latest.pop(session_id, None)


def session_credential(session_id: str) -> str | None:
    """The credential the server last sent for *session_id*, or ``None``."""
    return _latest.get(session_id)


def harness_server_headers(
    server_url: str, *, bearer_token: str | None, session_id: str | None
) -> dict[str, str]:
    """Headers a session's harness sends the server: routing, bearer and its credential.

    Harness hooks run as separate processes and replay these from their config, so each
    gets only its own session's credential.
    """
    from omnigent.cli_auth import databricks_request_headers

    headers = dict(databricks_request_headers(server_url, bearer_token=bearer_token))
    credential = _latest.get(session_id) if session_id else None
    if credential:
        headers[SESSION_CREDENTIAL_HEADER] = credential
    return headers


def harness_needs_binding_token(*, bearer_token: str | None, session_id: str | None) -> bool:
    """Whether a session's harness still needs the runner's binding token in its config.

    The person's bearer authenticates the harness and the session's credential proves the
    runner, so with both it needs no binding token. Without a bearer the token is its only
    login, and without a credential (an older server) the token is its only runner proof.
    """
    return not (bearer_token and session_id and _latest.get(session_id))


def acting_session() -> str | None:
    """The session whose work the current task is doing, or ``None``."""
    return _acting_session.get()


@contextmanager
def acting_for_session(session_id: str | None) -> Iterator[None]:
    """Mark the enclosed work, and tasks it starts, as *session_id*'s.

    ``None`` leaves the current marking as it is.
    """
    if not session_id:
        yield
        return
    token = _acting_session.set(session_id)
    try:
        yield
    finally:
        _acting_session.reset(token)


def acts_for_conversation(
    func: Callable[_Params, Coroutine[Any, Any, _Result]],
) -> Callable[_Params, Coroutine[Any, Any, _Result]]:
    """Run a coroutine function as the work of its ``conversation_id`` keyword argument."""

    @functools.wraps(func)
    async def acting(*args: _Params.args, **kwargs: _Params.kwargs) -> _Result:
        session_id = kwargs.get("conversation_id")
        with acting_for_session(session_id if isinstance(session_id, str) else None):
            return await func(*args, **kwargs)

    return acting


async def attach_session_credential(request: httpx.Request) -> None:
    """Request hook: add the acting session's credential, when the runner holds one."""
    session_id = _acting_session.get()
    if session_id is None or SESSION_CREDENTIAL_HEADER in request.headers:
        return
    credential = _latest.get(session_id)
    if credential:
        request.headers[SESSION_CREDENTIAL_HEADER] = credential


class ActingSessionMiddleware:
    """Mark a request the server sent over the tunnel for ``/v1/sessions/{id}/…`` as *id*'s work.

    Only tunnel requests count: the server chose the session. A local caller of the runner's
    API can't pick one this way.
    """

    def __init__(self, app: ASGIApp) -> None:
        self.app = app

    async def __call__(self, scope: Scope, receive: Receive, send: Send) -> None:
        client = scope.get("client")
        parts = scope.get("path", "").split("/")
        session_id = (
            parts[3]
            if scope["type"] in {"http", "websocket"}
            and client is not None
            and client[0] == "tunnel"
            and len(parts) > 3
            and parts[1:3] == ["v1", "sessions"]
            and parts[3]
            else None
        )
        with acting_for_session(session_id):
            await self.app(scope, receive, send)
