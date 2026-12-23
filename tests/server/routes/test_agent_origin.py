"""Which session and runner an agent's request verifiably comes from.

``resolve_agent_origin`` checks the runner headers on an agent's request and reports
only what verifies; ``require_agent_origin`` refuses what doesn't. Each case below
is a spoof the checks catch or a caller they let through.
"""

from __future__ import annotations

from dataclasses import dataclass
from itertools import product
from types import SimpleNamespace
from typing import Any
from uuid import uuid4

import pytest
from sqlalchemy import update
from starlette.requests import HTTPConnection, Request

from omnigent.db.db_models import SqlConversation, current_workspace_id
from omnigent.errors import ErrorCode, OmnigentError
from omnigent.runner.identity import (
    ORCHESTRATION_SOURCE_HEADER,
    RUNNER_TUNNEL_TOKEN_HEADER,
    token_bound_runner_id,
)
from omnigent.server.auth import LEVEL_OWNER, LEVEL_READ, RESERVED_USER_LOCAL, UnifiedAuthProvider
from omnigent.server.routes import _agent_origin
from omnigent.server.routes._agent_origin import (
    AgentOrigin,
    require_agent_origin,
    resolve_agent_origin,
)
from omnigent.server.session_orchestration import require_owned_session
from omnigent.stores.conversation_store.sqlalchemy_store import SqlAlchemyConversationStore
from omnigent.stores.permission_store.sqlalchemy_store import SqlAlchemyPermissionStore
from omnigent.stores.project_store.sqlalchemy_store import SqlAlchemyProjectStore
from tests.factory.test_notifications import _Board

_ALICE = "alice@example.com"
_BOB = "bob@example.com"
_TOKEN = "runner-binding-token"
_OTHER_TOKEN = "another-runner-token"
_RUNNERS = {
    "token": token_bound_runner_id(_TOKEN),
    "other": token_bound_runner_id(_OTHER_TOKEN),
    "stable": "stable-runner",
}
# Stands for the source session's id in a header or a result.
SOURCE = "<source>"
_UNKNOWN = "9" * 32


@dataclass(frozen=True)
class Case:
    """One agent request's setup, and what each check makes of it.

    Alice calls. Her source session is bound to ``bound``; Bob's session, the
    bystander, is bound to the token's runner.
    """

    name: str
    #: The source header, ``SOURCE`` for the source session's id; ``None`` omits it.
    source: str | None = SOURCE
    #: The runner token header; ``None`` omits it.
    token: str | None = _TOKEN
    #: The source session's runner, a key of ``_RUNNERS``; ``None`` leaves it unbound.
    bound: str | None = "token"
    #: Alice's grant on the source session.
    grant: int | None = LEVEL_OWNER
    auth: bool = True
    allowed: frozenset[str] | None = None
    loopback: bool = False
    #: What the resolver reports.
    agent: bool = True
    verified: tuple[str, ...] = ("source",)
    missing: str | None = None
    #: ``require_agent_origin`` without and with ``required``: ``SOURCE``, ``None``,
    #: or the end of its 403 message.
    optional: str | None = SOURCE
    required: str | None = SOURCE


def _refused(name: str, missing: str, **setup: Any) -> Case:
    """A named source session that doesn't verify, refused with or without ``required``."""
    return Case(name, verified=(), missing=missing, optional=missing, required=missing, **setup)


def _unverified_token(name: str, **setup: Any) -> Case:
    """A runner token alone that verifies no session; only ``required`` refuses it."""
    return Case(
        name, source=None, verified=(), optional=None, required="a source session", **setup
    )


_OWNED = "an owned source session"
_TOKEN_REFUSED = "an authorized runner token"
_BOUND = "the source session's bound runner"
CASES = [
    Case("bound-token"),
    Case("allow-listed-token", bound="stable", allowed=frozenset({_TOKEN})),
    Case("loopback-without-token", bound="stable", token=None, loopback=True),
    Case(
        "loopback-without-token-despite-allow-list",
        bound="stable",
        token=None,
        allowed=frozenset({_TOKEN}),
        loopback=True,
    ),
    Case("loopback-token-off-allow-list", allowed=frozenset({_OTHER_TOKEN}), loopback=True),
    Case("auth-off", auth=False, grant=None, optional=None),
    _refused("unowned-source", _OWNED, grant=None),
    _refused("read-only-source", _OWNED, grant=LEVEL_READ),
    _refused("unknown-source", _OWNED, source=_UNKNOWN),
    _refused("empty-source", "a source session", source=""),
    _refused("source-on-another-runner", _BOUND, bound="other"),
    _refused("token-for-another-runner", _BOUND, token=_OTHER_TOKEN),
    _refused("unbound-source", _BOUND, bound=None),
    _refused("unbound-source-allow-listed-token", _BOUND, bound=None, allowed=frozenset({_TOKEN})),
    _refused("token-runner-source-without-token", _BOUND, token=None, loopback=True),
    _refused("source-without-token", _TOKEN_REFUSED, token=None),
    _refused("empty-token", _TOKEN_REFUSED, token=""),
    # Ownership is checked before the token, so when both fail, the refusal names ownership.
    _refused("unowned-source-and-empty-token", _OWNED, grant=None, token=""),
    _refused("token-off-allow-list", _TOKEN_REFUSED, bound="stable", allowed=frozenset({"x"})),
    _refused(
        "allow-list-without-token",
        _TOKEN_REFUSED,
        bound="stable",
        token=None,
        allowed=frozenset({_TOKEN}),
    ),
    Case(
        "auth-off-source-on-another-runner",
        auth=False,
        grant=None,
        bound="other",
        verified=(),
        missing=_BOUND,
        optional=None,
        required=_BOUND,
    ),
    Case(
        "auth-off-unknown-source",
        auth=False,
        source=_UNKNOWN,
        verified=(),
        missing="a source session",
        optional=None,
        required="a source session",
    ),
    # Without a source header, the token speaks for Alice's sessions on its runner.
    Case("token-only", source=None, optional=None, required="a source session"),
    Case(
        "token-only-auth-off",
        source=None,
        auth=False,
        grant=None,
        verified=("source", "bystander"),
        optional=None,
        required="a source session",
    ),
    Case(
        "token-only-loopback-off-allow-list",
        source=None,
        allowed=frozenset({_OTHER_TOKEN}),
        loopback=True,
        optional=None,
        required="a source session",
    ),
    _unverified_token("token-only-without-owned-sessions", bound="other"),
    _unverified_token("token-only-allow-listed", allowed=frozenset({_TOKEN})),
    _unverified_token("token-only-off-allow-list", allowed=frozenset({_OTHER_TOKEN})),
    _unverified_token("token-only-empty-token", token=""),
    Case(
        "no-runner-headers",
        source=None,
        token=None,
        agent=False,
        verified=(),
        optional=None,
        required="a source session",
    ),
]


def _connection(
    headers: dict[str, str],
    *,
    allowed: frozenset[str] | None = None,
    loopback: bool = False,
    websocket: bool = False,
) -> HTTPConnection:
    scope = {
        "type": "websocket" if websocket else "http",
        "headers": [(key.lower().encode(), value.encode()) for key, value in headers.items()],
        "client": ("127.0.0.1" if loopback else "192.0.2.10", 12345),
        "app": SimpleNamespace(state=SimpleNamespace(runner_tunnel_tokens=allowed)),
    }
    return HTTPConnection(scope) if websocket else Request(scope)


def arrange(
    case: Case, db_uri: str, *, websocket: bool = False
) -> tuple[Any, dict[str, Any], dict[str, str]]:
    """Store the case's sessions; return its connection, resolver arguments and ids."""
    conversations = SqlAlchemyConversationStore(db_uri)
    permissions = SqlAlchemyPermissionStore(db_uri)
    source = conversations.create_conversation(runner_id=_RUNNERS.get(case.bound or ""))
    if case.grant is not None:
        permissions.grant(_ALICE, source.id, case.grant)
    bystander = conversations.create_conversation(runner_id=_RUNNERS["token"])
    permissions.grant(_BOB, bystander.id, LEVEL_OWNER)
    headers = {}
    if case.source is not None:
        headers[ORCHESTRATION_SOURCE_HEADER] = source.id if case.source == SOURCE else case.source
    if case.token is not None:
        headers[RUNNER_TUNNEL_TOKEN_HEADER] = case.token
    connection = _connection(
        headers, allowed=case.allowed, loopback=case.loopback, websocket=websocket
    )
    arguments = {
        "owner": _ALICE if case.auth else RESERVED_USER_LOCAL,
        "auth_provider": (
            UnifiedAuthProvider(source="header", local_single_user=False) if case.auth else None
        ),
        "conversation_store": conversations,
        "permission_store": permissions,
    }
    return connection, arguments, {"source": source.id, "bystander": bystander.id}


def _expected_origin(case: Case, ids: dict[str, str]) -> AgentOrigin:
    return AgentOrigin(
        is_agent=case.agent,
        session_ids=frozenset(ids[name] for name in case.verified),
        runner_id=_RUNNERS[case.bound] if case.verified and case.bound else None,
        missing=case.missing,
    )


@pytest.mark.parametrize("case", CASES, ids=lambda case: case.name)
def test_the_resolver_reports_only_what_verifies(case: Case, db_uri: str) -> None:
    connection, arguments, ids = arrange(case, db_uri)

    assert resolve_agent_origin(connection, **arguments) == _expected_origin(case, ids)


@pytest.mark.parametrize("required", [False, True], ids=["optional", "required"])
@pytest.mark.parametrize("case", CASES, ids=lambda case: case.name)
def test_require_agent_origin_refuses_what_does_not_verify(
    case: Case, required: bool, db_uri: str
) -> None:
    connection, arguments, ids = arrange(case, db_uri)
    expected = case.required if required else case.optional

    def call() -> str | None:
        return require_agent_origin(
            connection, action="Agent changes", required=required, **arguments
        )

    if expected is None or expected == SOURCE:
        assert call() == (ids["source"] if expected else None)
    else:
        with pytest.raises(OmnigentError) as refused:
            call()
        assert (refused.value.message, refused.value.code) == (
            f"Agent changes require {expected}",
            ErrorCode.FORBIDDEN,
        )


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "caller,prefix,loopback,relative_path",
    [
        *(
            (*case, "/v1/projects/%70roject/factory")
            for case in product(
                ("owner", "missing", "invalid", "other"), ("", "proxy"), (True, False)
            )
        ),
        ("owner", "/internal", True, "/v1/projects/%70roject/factory"),
        ("owner", "/internal", True, "/v1/ticket-writesx/create"),
        ("owner", "/internalx", True, "/v1/projects"),
    ],
)
async def test_forwarding_preserves_agent_origin(
    db_uri: str,
    monkeypatch: pytest.MonkeyPatch,
    request: pytest.FixtureRequest,
    loopback: bool,
    prefix: str,
    caller: str,
    relative_path: str,
) -> None:
    # Peer propagation must preserve legacy local access without trusting public spoofed headers.
    import httpx
    from fastapi import FastAPI
    from starlette.responses import JSONResponse

    from omnigent.planes.listeners import install_forwarding
    from omnigent.planes.supervisor import ChildTransport
    from omnigent.server.accounts_config import AccountsConfig
    from omnigent.server.accounts_store import SqlAlchemyAccountStore
    from omnigent.server.app import BasePathMiddleware, _normalize_base_path
    from omnigent.server.auth import AccountAuthenticationMiddleware
    from omnigent.server.feature_flags import resolve_feature_flags
    from omnigent.server.oidc import mint_session_token
    from omnigent.server.routes._auth_helpers import require_user

    # Real signed credentials and generation checks keep transport auth distinct from caller auth.
    accounts = SqlAlchemyAccountStore(db_uri)
    users = {
        user: accounts.create_user_with_password(user, "unused-for-bearer-auth")
        for user in (_ALICE, _BOB)
    }
    cookie_key = b"real-test-cookie-signing-key-32-bytes"
    auth = UnifiedAuthProvider(
        source="accounts",
        accounts_config=AccountsConfig(cookie_key, 8, "http://planes", None, 3600, 600),
    )
    auth.set_account_check(accounts.accepts_generation)
    case = Case("legacy-forwarded", bound="stable", token=None, loopback=loopback)
    connection, arguments, ids = arrange(case, db_uri)
    arguments["auth_provider"] = auth
    arguments.pop("owner")
    project = FastAPI()
    project.state.runner_tunnel_tokens = None
    missing_route = relative_path == "/v1/ticket-writesx/create"
    project.state.factory = None
    if missing_route:
        board = _Board(db_uri)
        request.addfinalizer(board.factory.close)
        project.state.factory = board.factory
        board.factory.ticket_writes_enabled = True
    project.state.feature_flags = resolve_feature_flags({"OMNIGENT_FEATURES": "factory"})

    @project.get("/v1/projects")
    @project.get("/v1/projects/project/factory")
    async def protected(request: Request):
        try:
            owner = require_user(request, auth)
            result = require_agent_origin(
                request, action="Read settings", owner=owner, **arguments
            )
            return {"session": result, "caller": owner}
        except OmnigentError as exc:
            return JSONResponse({"detail": exc.message}, status_code=exc.http_status)

    routes = tuple(project.routes[-2:])
    normalized = _normalize_base_path(prefix)
    monkeypatch.setenv("OMNIGENT_WEB_BASE_PATH", prefix)
    project.state.base_path = normalized
    public = FastAPI()
    public.state.base_path = normalized
    public.state.project_served_routes = routes
    transport = ChildTransport(
        "plane-test-token", "unused-session.sock", "unused-project.sock", -1, None
    )
    project.add_middleware(BasePathMiddleware, base_path=normalized)
    project.add_middleware(AccountAuthenticationMiddleware, auth_provider=auth)
    # Compare direct caller authorization before installing the private transport wrapper.
    direct_stack = project.build_middleware_stack()

    async def direct(scope, receive, send):
        scope["app"] = project
        await direct_stack(scope, receive, send)

    install_forwarding(project, "project", transport)
    install_forwarding(public, "session", transport)
    captured = []

    async def private(scope, receive, send):
        captured.append((scope["raw_path"], scope["query_string"]))
        await project(scope, receive, send)

    # The outside HTTP transport supplies the same missing peer as a Unix socket.
    monkeypatch.setattr(
        httpx, "AsyncHTTPTransport", lambda **kwargs: httpx.ASGITransport(app=private, client=None)
    )
    headers = dict(connection.headers)
    if caller != "missing":
        user = _BOB if caller == "other" else _ALICE
        signing_key = (
            b"wrong-test-cookie-signing-key-32-bytes" if caller == "invalid" else cookie_key
        )
        credential = mint_session_token(
            user, signing_key, 3600, "accounts", account_generation=users[user].account_generation
        )
        headers["Authorization"] = "Bearer " + credential
    headers.update(
        {
            "X-Omnigent-Plane-Peer": '["127.0.0.1",1234]',
            "X-Omnigent-Plane-Token": "public-spoof",
        }
    )
    path = normalized + relative_path
    query = "probe=raw%2Fquery&repeat=a&repeat=b"
    for app in (direct, public, project) if missing_route else (direct, public):
        async with httpx.AsyncClient(
            transport=httpx.ASGITransport(app=app, client=connection.scope["client"]),
            base_url="http://planes",
        ) as client:
            response = await client.get(path + "?" + query, headers=headers)
        expected = (
            404
            if missing_route
            else 401
            if caller in {"missing", "invalid"}
            else 200
            if loopback and caller == "owner"
            else 403
        )
        assert response.status_code == expected, response.text
        if expected == 200:
            assert response.json() == {"session": ids["source"], "caller": _ALICE}

    assert captured == ([] if missing_route else [(path.encode(), query.encode())])
    if missing_route:
        return
    async with httpx.AsyncClient(
        transport=httpx.ASGITransport(app=private, client=None), base_url="http://private"
    ) as client:
        if caller == "owner" and loopback and not prefix:
            # Real project wiring must reject the transport token before caller authorization.
            forged = dict(headers, Authorization="Bearer invalid-caller-credential")
            forged["X-Omnigent-Plane-Token"] = "wrong"
            response = await client.get(path, headers=forged)
            assert response.status_code == 401 and response.content == b""
        # A valid token without an original peer must not invent loopback privileges.
        unknown = {key: value for key, value in headers.items() if key != "X-Omnigent-Plane-Peer"}
        unknown["X-Omnigent-Plane-Token"] = "plane-test-token"
        expected_unknown = 401 if caller in {"missing", "invalid"} else 403
        assert (await client.get(path, headers=unknown)).status_code == expected_unknown


async def test_private_transport_rejects_forged_credentials_and_malformed_peers():
    # A single ASGI boundary grid guards malformed private input without caller/store setup.
    import httpx
    from fastapi import FastAPI

    from omnigent.planes.api import PLANE_TOKEN_HEADER
    from omnigent.planes.forwarding import PLANE_PEER_HEADER, ProjectRoutesOnly
    from omnigent.planes.handlers import SharedTokenAuth

    app = FastAPI()

    @app.get("/v1/projects/example/factory")
    async def echo(request: Request):
        return {"client": request.scope["client"], "headers": dict(request.headers)}

    path = "/v1/projects/example/factory"
    guarded = ProjectRoutesOnly(
        app, routes=tuple(app.routes[-1:]), auth=SharedTokenAuth("private-token")
    )
    async with httpx.AsyncClient(
        transport=httpx.ASGITransport(app=guarded, client=None), base_url="http://private"
    ) as client:
        for token in (None, "wrong"):
            headers = {PLANE_TOKEN_HEADER: token} if token is not None else {}
            response = await client.get(path, headers=headers)
            assert response.status_code == 401
        for peer in (
            "{",
            "{}",
            '["127.0.0.1"]',
            '["not-an-ip",1234]',
            '["127.0.0.1","1234"]',
            '["127.0.0.1",-1]',
            '["127.0.0.1",65536]',
        ):
            response = await client.get(
                path, headers={PLANE_TOKEN_HEADER: "private-token", PLANE_PEER_HEADER: peer}
            )
            assert response.status_code == 400, peer
        response = await client.get(
            path,
            headers={
                PLANE_TOKEN_HEADER: "private-token",
                PLANE_PEER_HEADER: '["127.0.0.1",1234]',
                "Connection": "x-hop",
                "X-Hop": "remove",
                "Keep-Alive": "timeout=5",
                "Authorization": "Bearer caller-credential",
            },
        )
        response.raise_for_status()
        body = response.json()
        assert body["client"] == ["127.0.0.1", 1234]
        assert body["headers"]["authorization"] == "Bearer caller-credential"
        assert (
            not {
                PLANE_TOKEN_HEADER.lower(),
                PLANE_PEER_HEADER.lower(),
                "connection",
                "x-hop",
                "keep-alive",
            }
            & body["headers"].keys()
        )

    messages = []

    async def receive_websocket():
        return {"type": "websocket.connect"}

    async def send_websocket(message):
        messages.append(message)

    await guarded(
        {"type": "websocket", "path": path, "headers": [], "query_string": b""},
        receive_websocket,
        send_websocket,
    )
    assert messages == [{"type": "websocket.close", "code": 1008}]


def test_a_websocket_resolves_like_a_request(db_uri: str) -> None:
    for case in (CASES[0], _refused("unowned-source", _OWNED, grant=None)):
        connection, arguments, ids = arrange(case, db_uri, websocket=True)

        assert resolve_agent_origin(connection, **arguments) == _expected_origin(case, ids)


def test_a_named_session_that_fails_verification_verifies_no_other_session(db_uri: str) -> None:
    """The runner's other sessions don't stand in for a spoofed source session."""
    connection, arguments, _ = arrange(_refused("unowned-source", _OWNED, grant=None), db_uri)
    sibling = arguments["conversation_store"].create_conversation(runner_id=_RUNNERS["token"])
    arguments["permission_store"].grant(_ALICE, sibling.id, LEVEL_OWNER)
    token_only = _connection({RUNNER_TUNNEL_TOKEN_HEADER: _TOKEN})

    assert resolve_agent_origin(connection, **arguments) == AgentOrigin(
        is_agent=True, missing=_OWNED
    )
    assert resolve_agent_origin(token_only, **arguments).session_ids == {sibling.id}


def test_a_runner_token_with_more_sessions_than_are_checked_overflows_instead_of_truncating(
    db_uri: str,
) -> None:
    conversations = SqlAlchemyConversationStore(db_uri)
    permissions = SqlAlchemyPermissionStore(db_uri)

    def bind_owned_session() -> str:
        session = conversations.create_conversation(runner_id=_RUNNERS["token"])
        permissions.grant(_ALICE, session.id, LEVEL_OWNER)
        return session.id

    def resolve() -> AgentOrigin:
        return resolve_agent_origin(
            _connection({RUNNER_TUNNEL_TOKEN_HEADER: _TOKEN}),
            owner=_ALICE,
            auth_provider=UnifiedAuthProvider(source="header", local_single_user=False),
            conversation_store=conversations,
            permission_store=permissions,
        )

    bound = {bind_owned_session() for _ in range(_agent_origin.MAX_RUNNER_SESSIONS)}
    assert resolve() == AgentOrigin(
        is_agent=True, session_ids=frozenset(bound), runner_id=_RUNNERS["token"]
    )

    bound.add(bind_owned_session())
    for session_id in sorted(bound)[:3]:
        conversations.set_labels(
            session_id, {"example.retained": "yes", "example.unrelated": "no"}
        )
    # The runner lookup is bounded, in a stable order.
    listed = conversations.list_conversations_by_runner_id(_RUNNERS["token"], limit=3)
    assert [session.id for session in listed] == sorted(bound)[:3]
    assert all(session.labels["example.unrelated"] == "no" for session in listed)
    projected = conversations.list_conversations_by_runner_id(
        _RUNNERS["token"], limit=3, label_keys=("example.retained",)
    )
    assert [session.id for session in projected] == sorted(bound)[:3]
    assert all(session.labels == {"example.retained": "yes"} for session in projected)
    assert resolve() == AgentOrigin(is_agent=True, overflow=True)


@pytest.mark.parametrize(
    ("shape", "session_limit", "verified"),
    [
        # More sub-agents than the limit: their parent is bound here and stands for them.
        ("beside_their_parent", 2, {"parent"}),
        # The parent moved to another runner: its sub-agents are checked through the first.
        ("parent_elsewhere", 2, {"first"}),
        ("one_filed_itself", 2, {"parent", "filed"}),
        # A parent cycle proves nothing about whose sessions these are.
        ("parent_cycle", 3, None),
        ("too_many_rows", 2, None),
    ],
)
def test_a_runner_token_checks_the_sub_agents_of_one_parent_once(
    db_uri: str,
    monkeypatch: pytest.MonkeyPatch,
    shape: str,
    session_limit: int,
    verified: set[str] | None,
) -> None:
    conversations = SqlAlchemyConversationStore(db_uri)
    permissions = SqlAlchemyPermissionStore(db_uri)
    runner = _RUNNERS["token"]
    parent = conversations.create_conversation(
        runner_id=_RUNNERS["other"] if shape == "parent_elsewhere" else runner
    )
    permissions.grant(_ALICE, parent.id, LEVEL_OWNER)
    sub_agents = sorted(
        conversations.create_conversation(parent_conversation_id=parent.id, runner_id=runner).id
        for _ in range(3)
    )
    ids = {"parent": parent.id, "first": sub_agents[0], "filed": sub_agents[1]}
    if shape == "one_filed_itself":
        project = SqlAlchemyProjectStore(db_uri).create(
            project_id=uuid4().hex, user_id=_ALICE, name="Own"
        )
        assert conversations.set_conversation_project(ids["filed"], project.id)
    elif shape == "parent_cycle":
        with conversations._conv_engine.begin() as db_connection:
            for child, other in (sub_agents[:2], sub_agents[1::-1]):
                db_connection.execute(
                    update(SqlConversation)
                    .where(
                        SqlConversation.workspace_id == current_workspace_id(),
                        SqlConversation.id == child,
                    )
                    .values(parent_conversation_id=other)
                )
    monkeypatch.setattr(_agent_origin, "MAX_RUNNER_SESSIONS", session_limit)
    monkeypatch.setattr(_agent_origin, "MAX_RUNNER_ROWS", 3 if shape == "too_many_rows" else 9)

    origin = resolve_agent_origin(
        _connection({RUNNER_TUNNEL_TOKEN_HEADER: _TOKEN}),
        owner=_ALICE,
        auth_provider=UnifiedAuthProvider(source="header", local_single_user=False),
        conversation_store=conversations,
        permission_store=permissions,
    )

    assert origin == (
        AgentOrigin(is_agent=True, overflow=True)
        if verified is None
        else AgentOrigin(
            is_agent=True,
            session_ids=frozenset(ids[name] for name in verified),
            runner_id=runner,
        )
    )


def test_a_persons_request_reads_no_store() -> None:
    class Unreadable:
        def __getattr__(self, name: str) -> Any:
            raise AssertionError(f"a person's request read {name}")

    origin = resolve_agent_origin(
        _connection({"X-Forwarded-Email": _ALICE}),
        owner=_ALICE,
        auth_provider=UnifiedAuthProvider(source="header", local_single_user=False),
        conversation_store=Unreadable(),  # type: ignore[arg-type]
        permission_store=Unreadable(),  # type: ignore[arg-type]
    )

    assert origin == AgentOrigin(is_agent=False)


@pytest.mark.parametrize("named", [True, False], ids=["named", "token_only"])
def test_archived_owned_sessions_verify_only_token_only_origins(db_uri: str, named: bool) -> None:
    connection, arguments, ids = arrange(Case("archived"), db_uri)
    conversations = arguments["conversation_store"]
    conversations.update_conversation(ids["source"], archived=True)
    conversations.clear_runner_id(ids["bystander"])
    if not named:
        connection = _connection({RUNNER_TUNNEL_TOKEN_HEADER: _TOKEN})

    expected = (
        AgentOrigin(is_agent=True, missing=_OWNED)
        if named
        else AgentOrigin(
            is_agent=True, session_ids=frozenset({ids["source"]}), runner_id=_RUNNERS["token"]
        )
    )
    assert resolve_agent_origin(connection, **arguments) == expected


@pytest.mark.parametrize("required", [False, True], ids=["optional", "required"])
def test_require_agent_origin_refuses_an_archived_named_source(
    db_uri: str, required: bool
) -> None:
    connection, arguments, ids = arrange(Case("archived-named"), db_uri)
    arguments["conversation_store"].update_conversation(ids["source"], archived=True)

    with pytest.raises(OmnigentError) as refused:
        require_agent_origin(connection, action="Inbox posts", required=required, **arguments)
    assert (refused.value.message, refused.value.code) == (
        "Inbox posts require an owned source session",
        ErrorCode.FORBIDDEN,
    )


def test_a_shared_runner_verifies_the_callers_filed_session_without_overflow(db_uri: str) -> None:
    connection, arguments, ids = arrange(Case("shared-runner", source=None), db_uri)
    project = SqlAlchemyProjectStore(db_uri).create(
        project_id=uuid4().hex, user_id=_ALICE, name="Own"
    )
    assert arguments["conversation_store"].set_conversation_project(ids["source"], project.id)

    assert resolve_agent_origin(connection, **arguments) == AgentOrigin(
        is_agent=True, session_ids=frozenset({ids["source"]}), runner_id=_RUNNERS["token"]
    )


@pytest.mark.parametrize(
    ("ancestry", "main_selects", "memo_selects", "verified", "overflow"),
    [
        ("rejected", 17, 13, False, False),
        ("owned", 14, 13, True, False),
        ("missing", 12, 10, False, True),
        ("cycle", 22, 12, False, True),
        ("at_cap", 104, 103, True, False),
        ("overlong", 202, 105, False, True),
        ("shared_foreign", 219, 65, False, False),
        ("shared_owned", 117, 65, True, False),
    ],
)
def test_token_origins_memoize_ancestor_reads(
    db_uri: str,
    ancestry: str,
    main_selects: int,
    memo_selects: int,
    verified: bool,
    overflow: bool,
) -> None:
    # This real-store grid guards query amplification without changing fail-closed scope decisions.
    from tests._helpers.statements import recorded_statements

    conversations = SqlAlchemyConversationStore(db_uri)
    permissions = SqlAlchemyPermissionStore(db_uri)
    survivor = conversations.create_conversation(
        conversation_id="0" * 31 + "1", runner_id=_RUNNERS["token"]
    )
    permissions.grant(_ALICE, survivor.id, LEVEL_OWNER)
    depth = {"at_cap": 32, "overlong": 33}.get(
        ancestry, 18 if ancestry.startswith("shared_") else 2
    )
    parent = None
    for index in range(depth):
        node = conversations.create_conversation(
            parent_conversation_id=parent,
            conversation_id="f" * 32 if index == depth - 1 else uuid4().hex,
            runner_id=_RUNNERS["token"] if index == depth - 1 else None,
        )
        if index == 0:
            root = node
            permissions.grant(_ALICE if verified else _BOB, root.id, LEVEL_OWNER)
        if index == depth - 3:
            # A parent above the bound session's own, so the two are checked separately.
            shared_parent = node.id
        parent = node.id
    expected = {survivor.id, node.id} if verified else {survivor.id}
    if ancestry.startswith("shared_"):
        sibling = conversations.create_conversation(
            parent_conversation_id=shared_parent,
            conversation_id="e" * 32,
            runner_id=_RUNNERS["token"],
        )
        if verified:
            expected.add(sibling.id)
    if ancestry in {"missing", "cycle"}:
        with conversations._conv_engine.begin() as db_connection:
            db_connection.execute(
                update(SqlConversation)
                .where(
                    SqlConversation.workspace_id == current_workspace_id(),
                    SqlConversation.id == (node.id if ancestry == "missing" else root.id),
                )
                .values(parent_conversation_id=_UNKNOWN if ancestry == "missing" else node.id)
            )
    if not verified:
        with pytest.raises(OmnigentError) as refused:
            require_owned_session(node.id, _ALICE, conversations, permissions)
        assert (refused.value.message, refused.value.code) == (
            "Session is not owned or available",
            ErrorCode.FORBIDDEN,
        )
    with recorded_statements(db_uri) as statements:
        origin = resolve_agent_origin(
            _connection({RUNNER_TUNNEL_TOKEN_HEADER: _TOKEN}),
            owner=_ALICE,
            auth_provider=UnifiedAuthProvider(source="header", local_single_user=False),
            conversation_store=conversations,
            permission_store=permissions,
        )
    assert origin == (
        AgentOrigin(is_agent=True, overflow=True)
        if overflow
        else AgentOrigin(
            is_agent=True, session_ids=frozenset(expected), runner_id=_RUNNERS["token"]
        )
    )
    selects = sum(statement.lstrip().upper().startswith("SELECT") for statement in statements)
    print(f"{ancestry}: SELECTs {selects}, main {main_selects}, memo {memo_selects}")
    assert selects == memo_selects
    assert selects <= main_selects
    if ancestry.startswith("shared_"):
        assert selects < main_selects
