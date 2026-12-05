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
import logging
import re
from collections.abc import Callable, Coroutine, Iterator
from contextlib import contextmanager
from contextvars import ContextVar
from typing import Any, ParamSpec, TypeVar

import httpx
from starlette.types import ASGIApp, Receive, Scope, Send

from omnigent.debug_logging import debug_event
from omnigent.runner.identity import RUNNER_TUNNEL_TOKEN_HEADER, SESSION_CREDENTIAL_HEADER

_Params = ParamSpec("_Params")
_Result = TypeVar("_Result")

_latest: dict[str, str] = {}
_acting_session: ContextVar[str | None] = ContextVar("omnigent_acting_session", default=None)
# Copies of a session's credential outside the runner, by session and copy name.
_watchers: dict[str, dict[str, Callable[[str], object]]] = {}

_logger = logging.getLogger(__name__)
# Route shapes a runner reached with no session acting, so each is reported once. Ids in
# a path are folded into ``{id}`` and the set is capped, so it can't grow with traffic.
_unscoped_routes: set[str] = set()
_UNSCOPED_ROUTES_MAX = 64
_ID_SEGMENT = re.compile(r"/[^/]*\d[^/]*")
_SESSION_ROUTE = re.compile(r"^/v1/sessions/(?P<session>[^/]+)(?P<rest>/.*)?$")
_MCP_ROUTE = re.compile(r"^/v1/mcp/[^/]+$")


def remember_session_credential(session_id: str, credential: str | None) -> None:
    """Save *credential* from the session's latest init envelope.

    ``None`` means the envelope had none, from a server or tunnel without credentials,
    and leaves the saved one as it is. A new value (after a server restart or a rebind)
    also rewrites every copy watched with :func:`watch_session_credential`.
    """
    if not credential or _latest.get(session_id) == credential:
        return
    _latest[session_id] = credential
    for name, rewrite in list(_watchers.get(session_id, {}).items()):
        try:
            rewrite(credential)
        except Exception:  # noqa: BLE001 — a stale copy must not fail session-init
            _logger.warning("Could not refresh %s's credential copy %s", session_id, name)


def watch_session_credential(session_id: str, name: str, rewrite: Callable[[str], object]) -> None:
    """Keep a copy of the session's credential, such as a harness config, current.

    *rewrite* receives each new credential. A second watch under the same *name*
    replaces the first, as a relaunch does.
    """
    _watchers.setdefault(session_id, {})[name] = rewrite


def forget_session_credential(session_id: str) -> None:
    """Drop a deleted session's credential and the copies kept from it."""
    _latest.pop(session_id, None)
    _watchers.pop(session_id, None)


def session_credential(session_id: str) -> str | None:
    """The credential the server last sent for *session_id*, or ``None``."""
    return _latest.get(session_id)


def harness_server_headers(
    server_url: str, *, bearer_token: str | None, session_id: str | None
) -> dict[str, str]:
    """Headers for a harness whose own calls carry the runner's markers: routing, bearer
    and its session's credential.

    Only Pi's extension sends such markers; watch its copy with
    :func:`watch_session_credential` so it follows a new credential. Markerless hooks
    reach the server as the person and use plain request headers.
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


def binding_token_header_drop(
    *, bearer_token: str | None, session_id: str | None
) -> tuple[str, ...]:
    """Header names a harness config must stop carrying, given its current credentials.

    Once the bearer and the session credential stand in for the binding token, a config
    written earlier with that token must drop it, not keep it through a merge.

    :returns: ``("X-Omnigent-Runner-Tunnel-Token",)`` when the token is no longer needed,
        otherwise an empty tuple.
    """
    from omnigent.runner.identity import RUNNER_TUNNEL_TOKEN_HEADER

    if harness_needs_binding_token(bearer_token=bearer_token, session_id=session_id):
        return ()
    return (RUNNER_TUNNEL_TOKEN_HEADER,)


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


def _report_unscoped_request(request: httpx.Request) -> None:
    """Report a runner request about one session that no session's work sent.

    It carries no credential, so the server refuses it wherever the session needs one.
    Work that crosses into a thread, or starts outside any session, loses the session
    this way; each route shape is reported once.
    """
    if RUNNER_TUNNEL_TOKEN_HEADER not in request.headers:
        return
    path = request.url.path
    session = _SESSION_ROUTE.match(path)
    if session is not None:
        rest = _ID_SEGMENT.sub("/{id}", session["rest"] or "")
        shape, session_id = "/v1/sessions/{id}" + rest, session["session"]
    elif _MCP_ROUTE.match(path):
        shape, session_id = path, request.headers.get("X-Omnigent-Session-Id")
    else:
        return
    if shape in _unscoped_routes or len(_unscoped_routes) >= _UNSCOPED_ROUTES_MAX:
        return
    _unscoped_routes.add(shape)
    _logger.warning(
        "Runner request to %s %s sent outside any session's work carries no session credential",
        request.method,
        shape,
        extra=debug_event("session_credential_unscoped", session_id=session_id, route=shape),
    )


async def attach_session_credential(request: httpx.Request) -> None:
    """Request hook: add the acting session's credential, when the runner holds one."""
    session_id = _acting_session.get()
    if session_id is None:
        _report_unscoped_request(request)
        return
    if SESSION_CREDENTIAL_HEADER in request.headers:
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
        parts = scope.get("path", "").split("/")
        session_id = (
            parts[3]
            if scope["type"] in {"http", "websocket"}
            and sent_over_tunnel(scope)
            and len(parts) > 3
            and parts[1:3] == ["v1", "sessions"]
            and parts[3]
            else None
        )
        with acting_for_session(session_id):
            await self.app(scope, receive, send)


def sent_over_tunnel(scope: Scope) -> bool:
    """Whether the server sent this request over the runner's tunnel."""
    client = scope.get("client")
    return client is not None and client[0] == "tunnel"
