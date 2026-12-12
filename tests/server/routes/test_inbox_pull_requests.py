"""``GET /v1/inbox/pull-requests`` against real SQLite stores with header auth."""

from __future__ import annotations

import asyncio
import base64
import json
import logging
import time
import uuid
from collections.abc import Iterator
from dataclasses import dataclass, field

import pytest
import sqlalchemy as sa
from fastapi import FastAPI, Request
from fastapi.responses import JSONResponse
from fastapi.testclient import TestClient

from omnigent.db import compression
from omnigent.errors import OmnigentError
from omnigent.runner.identity import (
    ORCHESTRATION_SOURCE_HEADER,
    RUNNER_TUNNEL_TOKEN_HEADER,
    token_bound_runner_id,
)
from omnigent.server.agent_session_scope import AgentSessionScope
from omnigent.server.auth import LEVEL_OWNER, LEVEL_READ, UnifiedAuthProvider
from omnigent.server.feature_flags import Feature, FeatureFlags, resolve_feature_flags
from omnigent.server.routes._sessions.common import _session_status_cache
from omnigent.server.routes._sessions.helpers import SessionLiveness
from omnigent.server.routes.sessions import create_sessions_router
from omnigent.server.routes.sessions import routes_pull_request_inbox as inbox
from omnigent.server.session_pull_requests import PullRequestRefresher
from omnigent.server.startup_inputs import STARTUP_LABEL
from omnigent.stores.agent_store.sqlalchemy_store import SqlAlchemyAgentStore
from omnigent.stores.conversation_store import RUN_INTERRUPTED_AT_LABEL_KEY, SIDE_CHAT_LABEL_KEY
from omnigent.stores.conversation_store.sqlalchemy_store import SqlAlchemyConversationStore
from omnigent.stores.permission_store.sqlalchemy_store import SqlAlchemyPermissionStore
from omnigent.stores.session_pull_request_store import (
    FetchedState,
    PullRequestReport,
    SessionPullRequestStore,
)
from tests._helpers.statements import recorded_statements

ALICE = "alice@example.com"
BOB = "bob@example.com"
AGENT = "087b7cb7ac30abf4debfaa578d052ec6"
PR_ONE = "https://github.com/acme/widgets/pull/1"
PR_TWO = "https://github.com/acme/widgets/pull/2"
PR_THREE = "https://github.com/acme/gadgets/pull/3"
PATH = "/v1/inbox/pull-requests"


@dataclass
class _Refreshes:
    """The host boundary behind a real :class:`PullRequestRefresher`."""

    started: list[str] = field(default_factory=list)
    # Sessions whose refresh stays under way until the test ends.
    held: set[str] = field(default_factory=set)

    async def __call__(self, session_id: str) -> None:
        self.started.append(session_id)
        if session_id in self.held:
            await asyncio.sleep(3600)


@dataclass
class _Server:
    app: FastAPI
    client: TestClient
    conversations: SqlAlchemyConversationStore
    permissions: SqlAlchemyPermissionStore
    pull_requests: SessionPullRequestStore
    refresher: PullRequestRefresher
    refreshes: _Refreshes
    db_uri: str
    conversation_uri: str
    liveness_lookups: list[list[str]]

    def get(self, user: str | None = ALICE, **params: object) -> dict:
        response = self.response(user, **params)
        assert response.status_code == 200, response.text
        return response.json()

    def response(self, user: str | None = ALICE, **params: object):
        headers = {"X-Forwarded-Email": user} if user else {}
        response = self.client.get(PATH, headers=headers, params=params)
        # Let refreshes the read started run to completion before the next read.
        self.client.portal.call(_yield_to_tasks)  # type: ignore[union-attr]
        return response

    def pages(self, user: str = ALICE, **params: object) -> list[dict]:
        pages = [self.get(user, **params)]
        while pages[-1]["next_cursor"] is not None:
            assert len(pages) < 100, "paging never ends"
            pages.append(self.get(user, **{**params, "after": pages[-1]["next_cursor"]}))
        return pages

    def session(
        self,
        owner: str = ALICE,
        *,
        title: str = "Widget work",
        updated_at: int = 1_000,
        archived: bool = False,
        **create: object,
    ) -> str:
        conv = self.conversations.create_conversation(title=title, agent_id=AGENT, **create)  # type: ignore[arg-type]
        self.permissions.grant(owner, conv.id, LEVEL_OWNER)
        if archived:
            self.conversations.update_conversation(conv.id, archived=True)
        with sa.create_engine(self.conversation_uri).begin() as connection:
            connection.execute(
                sa.text("UPDATE conversations SET updated_at = :at WHERE id = :id"),
                {"at": updated_at, "id": bytes.fromhex(conv.id)},
            )
        return conv.id

    def link(self, session_id: str, *urls: str, checked_at: float | None = None, **fields: object):
        reports = [_report(url, **fields) for url in urls]
        fetched = [_fetch(url) for url in urls] if checked_at is not None else None
        self.pull_requests.apply_report(
            session_id, reports, fetched=fetched, requested_at=checked_at, complete=True
        )


async def _yield_to_tasks() -> None:
    for _ in range(20):
        await asyncio.sleep(0)


def _report(url: str, **overrides: object) -> PullRequestReport:
    repository, number = url.removeprefix("https://github.com/").split("/pull/")
    fields: dict[str, object] = {
        "url": url,
        "provider": "github",
        "host": "github.com",
        "repository": repository,
        "number": int(number),
        "relationship": "worked_on",
        "first_seen_at": 100.0,
        "last_seen_at": 100.0,
    }
    return PullRequestReport(**{**fields, **overrides})  # type: ignore[arg-type]


def _fetch(url: str) -> FetchedState:
    return FetchedState(url=url, number=int(url.rsplit("/", 1)[1]), state="OPEN", is_draft=False)


def _pr(number: int) -> str:
    return f"https://github.com/acme/widgets/pull/{number}"


def _build(
    db_uri: str, conversation_uri: str | None, *, auth: bool = True
) -> tuple[FastAPI, dict]:
    conversations = SqlAlchemyConversationStore(db_uri, conversation_uri)
    permissions = SqlAlchemyPermissionStore(db_uri)
    agents = SqlAlchemyAgentStore(db_uri)
    if agents.get(AGENT) is None:
        agents.create(agent_id=AGENT, name="test-agent", bundle_location=f"{AGENT}/bundle")
    for user in (ALICE, BOB):
        permissions.ensure_user(user)
    refreshes = _Refreshes()
    refresher = PullRequestRefresher()
    liveness_lookups: list[list[str]] = []

    def liveness_lookup(ids: list[str]) -> dict[str, SessionLiveness]:
        liveness_lookups.append(list(ids))
        return {sid: SessionLiveness(runner_online=False, host_online=True) for sid in ids}

    app = FastAPI()

    @app.exception_handler(OmnigentError)
    async def _handle(request: Request, exc: OmnigentError) -> JSONResponse:
        del request
        return JSONResponse(
            status_code=exc.http_status,
            content={"error": {"code": exc.code, "message": exc.message}},
        )

    app.include_router(
        create_sessions_router(
            conversation_store=conversations,
            agent_store=agents,
            auth_provider=(
                UnifiedAuthProvider(source="header", local_single_user=False) if auth else None
            ),
            permission_store=permissions if auth else None,
            liveness_lookup=liveness_lookup,
            pull_request_refresher=refresher,
        ),
        prefix="/v1",
    )
    # The router binds the refresh that reads from the runner or host; replace
    # only that boundary.
    refresher.bind(refreshes)
    app.state.feature_flags = FeatureFlags(frozenset({Feature.INBOX_PULL_REQUESTS}))
    return app, {
        "conversations": conversations,
        "permissions": permissions,
        "pull_requests": SessionPullRequestStore(db_uri, conversation_uri),
        "refresher": refresher,
        "refreshes": refreshes,
        "db_uri": db_uri,
        "conversation_uri": conversation_uri or db_uri,
        "liveness_lookups": liveness_lookups,
    }


def _serve(layout: str, db_uri: str, tmp_path, *, auth: bool = True) -> Iterator[_Server]:
    conversation_uri = None if layout == "shared" else f"sqlite:///{tmp_path / 'ap.db'}"
    app, parts = _build(db_uri, conversation_uri, auth=auth)
    # One event loop for every request, so refreshes a read starts keep running.
    with TestClient(app) as client:
        built = _Server(app=app, client=client, **parts)
        yield built
        client.portal.call(built.refresher.aclose)  # type: ignore[union-attr]


@pytest.fixture(params=["shared", "split"])
def server(request: pytest.FixtureRequest, db_uri: str, tmp_path) -> Iterator[_Server]:
    """Both database layouts: grants and documents live apart from conversations when split."""
    yield from _serve(request.param, db_uri, tmp_path)


@pytest.fixture(params=["shared", "split"])
def single_user_server(request: pytest.FixtureRequest, db_uri: str, tmp_path) -> Iterator[_Server]:
    """A server without auth, where nothing is read through grants."""
    yield from _serve(request.param, db_uri, tmp_path, auth=False)


def _urls(body: dict) -> list[str]:
    return [pr["url"] for pr in body["data"]]


def _session_ids(body: dict) -> list[str]:
    """The page's sessions, newest updated first."""
    seen: dict[str, int] = {}
    for pr in body["data"]:
        for linked in pr["sessions"]:
            seen[linked["id"]] = linked["updated_at"]
    return sorted(seen, key=lambda sid: (seen[sid], sid), reverse=True)


def _page_ids(body: dict) -> list[str]:
    """The page's sessions, in the order pages walk them."""
    return sorted({linked["id"] for pr in body["data"] for linked in pr["sessions"]})


def _session_id(position: int) -> str:
    return f"{position:032x}"


def _cursor(position: object) -> str:
    return base64.urlsafe_b64encode(json.dumps(position).encode()).decode().rstrip("=")


def _cursor_position(cursor: str) -> list:
    return json.loads(base64.urlsafe_b64decode(cursor + "=" * (-len(cursor) % 4)))


def test_flag_off_is_a_not_found_before_any_read(server: _Server) -> None:
    """Catches the gate moving after any database read, or being read once at startup."""
    server.link(server.session(), PR_ONE)
    server.app.state.feature_flags = FeatureFlags()

    with recorded_statements(engines=[sa.Engine]) as statements:
        assert server.response().status_code == 404
        assert server.response(user=None).status_code == 404
        assert server.response(after="not a cursor", limit=0).status_code == 404

    assert statements == []
    server.app.state.feature_flags = FeatureFlags(frozenset({Feature.INBOX_PULL_REQUESTS}))
    assert _urls(server.get()) == [PR_ONE]


def test_signed_out_callers_are_refused(server: _Server) -> None:
    """Catches an unauthenticated call scanning every session, as a ``None`` viewer would."""
    server.link(server.session(), PR_ONE)
    assert server.response(user=None).status_code == 401


def test_viewers_see_their_own_and_directly_shared_sessions_only(server: _Server) -> None:
    """Catches PRs leaking through admin, public or another user's private sessions."""
    alice_private = server.session(ALICE, title="Alice private")
    server.link(alice_private, PR_ONE)
    bob_shared = server.session(BOB, title="Bob shared")
    server.link(bob_shared, PR_TWO)
    server.permissions.grant(ALICE, bob_shared, LEVEL_READ)
    bob_public = server.session(BOB, title="Bob public")
    server.link(bob_public, PR_THREE)
    server.permissions.grant("__public__", bob_public, LEVEL_READ)
    server.permissions.set_admin(BOB, True)

    assert sorted(_urls(server.get(ALICE))) == [PR_ONE, PR_TWO]
    bob = server.get(BOB)
    assert sorted(_urls(bob)) == [PR_THREE, PR_TWO]
    assert "Alice private" not in str(bob)


def test_every_linked_pull_request_is_listed_with_its_session(server: _Server) -> None:
    """Catches the list stopping at each session's first PR, as the session list does."""
    session = server.session(labels={RUN_INTERRUPTED_AT_LABEL_KEY: "1700000000"})
    server.link(session, PR_ONE, last_seen_at=300.0)
    server.link(session, PR_TWO, last_seen_at=200.0)
    server.link(session, PR_THREE, last_seen_at=100.0, relationship="created")

    body = server.get()

    assert _urls(body) == [PR_ONE, PR_TWO, PR_THREE]
    third = body["data"][2]
    assert third["repository"] == "acme/gadgets" and third["number"] == 3
    assert third["sessions"] == [
        {
            "id": session,
            "title": "Widget work",
            "status": "idle",
            "updated_at": 1_000,
            "archived": False,
            "run_interrupted_at": 1700000000.0,
            "relationship": "created",
            # Liveness is looked up only for running sessions.
            "runner_online": None,
            "host_online": None,
        }
    ]
    assert set(body) == {"object", "data", "next_cursor", "refresh_pending"}
    assert (body["next_cursor"], body["refresh_pending"]) == (None, True)


def test_a_pull_request_in_two_sessions_is_listed_once(server: _Server) -> None:
    """Catches duplicate rows, and the older session's stale state winning."""
    older = server.session(updated_at=1_000, title="Older")
    newer = server.session(updated_at=2_000, title="Newer")
    server.link(older, PR_ONE, checked_at=time.time(), last_seen_at=500.0)
    server.link(newer, PR_ONE)

    body = server.get()

    assert _urls(body) == [PR_ONE]
    pull_request = body["data"][0]
    assert [linked["id"] for linked in pull_request["sessions"]] == [newer, older]
    assert pull_request["state"] == "OPEN" and pull_request["last_seen_at"] == 500.0


def test_sub_agent_and_side_chat_sessions_are_left_out(server: _Server) -> None:
    """Catches child and side-chat sessions, which the sidebar hides, surfacing here."""
    parent = server.session()
    server.link(parent, PR_ONE)
    server.link(server.session(parent_conversation_id=parent, kind="sub_agent"), PR_TWO)
    server.link(server.session(labels={SIDE_CHAT_LABEL_KEY: "1"}), PR_THREE)

    body = server.get()

    assert _urls(body) == [PR_ONE]
    assert _session_ids(body) == [parent]


def test_paging_lists_every_session_with_pull_requests_exactly_once(
    server: _Server, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Catches a cursor that skips or repeats sessions."""
    monkeypatch.setattr(inbox, "SCANNED_ROWS_PER_SESSION", 2)
    expected = []
    for index in range(7):
        session = server.session()
        server.link(session, _pr(index + 1))
        expected.append(session)
        # Other users' sessions and PR-less ones sit between the viewer's.
        server.link(server.session(BOB), PR_THREE)
        server.session()

    pages = server.pages(limit=2)

    listed = [sid for page in pages for sid in _page_ids(page)]
    assert listed == sorted(expected)
    assert all(len(_page_ids(page)) <= 2 for page in pages)
    assert pages[-1]["next_cursor"] is None


def test_a_page_stops_at_its_scan_ceiling_even_when_short_or_empty(
    server: _Server, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Catches a page that reads past its ceiling, or a cursor past the gap it ended in."""
    monkeypatch.setattr(inbox, "SCANNED_ROWS_PER_SESSION", 2)
    alices = sorted(server.session() for _ in range(7))
    server.link(alices[-1], PR_ONE)
    for _ in range(6):
        server.link(server.session(BOB), PR_TWO)

    pages = server.pages(limit=1)

    # Each page reads two grants, and one more to see whether more follow.
    assert [_urls(page) for page in pages] == [[], [], [], [PR_ONE]]
    positions = [_cursor_position(page["next_cursor"])[0] for page in pages[:-1]]
    assert all(
        alices[read] <= position < alices[read + 1]
        for read, position in zip((1, 3, 5), positions, strict=True)
    )


def test_the_last_page_has_no_cursor_even_when_it_reads_up_to_the_ceiling(
    server: _Server, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Catches a final page claiming more history, making clients fetch an empty page."""
    monkeypatch.setattr(inbox, "SCANNED_ROWS_PER_SESSION", 1)
    for url in (PR_ONE, PR_TWO):
        server.link(server.session(), url)

    body = server.get(limit=2)

    assert sorted(_urls(body)) == [PR_ONE, PR_TWO]
    assert body["next_cursor"] is None


def test_sessions_whose_host_reported_no_prs_do_not_use_up_the_page(server: _Server) -> None:
    """Catches empty documents from a complete host report counting toward the page's sessions."""
    for url in (PR_ONE, PR_TWO):
        server.link(server.session(), url)
    for _ in range(3):
        server.pull_requests.apply_report(server.session(), [], complete=True)

    pages = server.pages(limit=2)

    assert sorted(_urls(pages[0])) == [PR_ONE, PR_TWO]
    assert all(page["data"] == [] for page in pages[1:])


def test_a_page_ends_before_the_session_that_would_pass_the_link_cap(
    server: _Server, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Catches a page returning unbounded PR entries, or dropping the session it cut at."""
    monkeypatch.setattr(inbox, "MAX_PULL_REQUEST_LINKS_PER_PAGE", 3)
    sessions = []
    # Any two of these pass the cap together, and the last passes it on its own.
    for urls in ((_pr(1), _pr(2)), (_pr(3), _pr(4)), (_pr(5), _pr(6), _pr(7), _pr(8))):
        session = server.session()
        server.link(session, *urls)
        sessions.append(session)

    pages = server.pages()

    assert [_page_ids(page) for page in pages] == [[sid] for sid in sorted(sessions)]
    assert sum(len(page["data"]) for page in pages) == 8
    assert pages[-1]["next_cursor"] is None


def test_archived_sessions_page_with_the_rest_on_request(
    server: _Server, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Catches archived sessions dropped from, or leaking into, a paged walk, or mislabeled."""
    monkeypatch.setattr(inbox, "SCANNED_ROWS_PER_SESSION", 1)
    archived = {}
    for index in range(6):
        session = server.session(archived=index % 2 == 0)
        server.link(session, _pr(index + 1))
        archived[session] = index % 2 == 0

    every = server.pages(limit=1, include_archived="true")
    unarchived = server.pages(limit=1)

    assert [sid for page in every for sid in _page_ids(page)] == sorted(archived)
    assert [sid for page in unarchived for sid in _page_ids(page)] == sorted(
        sid for sid, is_archived in archived.items() if not is_archived
    )
    labels = {
        linked["id"]: linked["archived"]
        for page in every
        for pr in page["data"]
        for linked in pr["sessions"]
    }
    assert labels == archived


@pytest.mark.parametrize(
    "cursor",
    [
        "%%%",
        _cursor({"after": "0" * 32}),
        _cursor([]),
        _cursor([1]),
        # The earlier ``[updated_at, id]`` position.
        _cursor([1, "0" * 32]),
        _cursor(["0" * 32, "0" * 32]),
        _cursor(["conv_" + "0" * 32]),
        _cursor(["0" * 31]),
        _cursor(["F" * 32]),
        "a" * 513,
    ],
)
def test_a_malformed_cursor_is_refused(server: _Server, cursor: str) -> None:
    """Catches a forged cursor reaching the database, where a bad id is a 500."""
    server.link(server.session(), PR_ONE)

    response = server.response(after=cursor)

    assert response.status_code == 400, response.text


def test_a_cursor_never_reaches_sessions_the_viewer_cannot_see(
    server: _Server, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Catches a cursor from another viewer, or naming another user's session, leaking it."""
    monkeypatch.setattr(inbox, "SCANNED_ROWS_PER_SESSION", 1)
    alices = []
    for url in (PR_ONE, PR_THREE):
        session = server.session(ALICE)
        server.link(session, url)
        alices.append(session)
    bobs = []
    for _ in range(2):
        session = server.session(BOB)
        server.link(session, PR_TWO)
        bobs.append(session)

    bobs_cursor = server.get(BOB, limit=1)["next_cursor"]
    assert min(bobs) <= _cursor_position(bobs_cursor)[0] < max(bobs)

    for cursor in (bobs_cursor, _cursor([max(bobs)])):
        (position,) = _cursor_position(cursor)
        listed = [
            sid for page in server.pages(ALICE, limit=1, after=cursor) for sid in _page_ids(page)
        ]
        # Exactly what any other position between Alice's own sessions reads.
        assert listed == [sid for sid in sorted(alices) if sid > position]


def test_a_crafted_cursor_learns_nothing_about_other_users_sessions(
    server: _Server, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Catches the cursor oracle that recovered a public-link session's id from Bob's rows."""
    monkeypatch.setattr(inbox, "SCANNED_ROWS_PER_SESSION", 2)
    top = 2**128 - 1
    for index, position in enumerate((top // 5, 2 * top // 5, 4 * top // 5)):
        session = server.session(conversation_id=_session_id(position))
        server.link(session, _pr(index + 1), checked_at=time.time())
    server.session(conversation_id=_session_id(3 * top // 5))
    target = _session_id(top // 3)

    def probe(position: int) -> dict:
        return server.get(limit=1, after=_cursor([_session_id(position)]))

    def search() -> tuple[list[dict], str]:
        """The proof of concept's binary search for the id where the response changes."""
        responses = [probe(top), probe(int(target, 16))]
        low, high = 0, top
        while low < high:
            middle = (low + high) // 2
            responses.append(probe(middle))
            if responses[-1] == responses[0]:
                high = middle
            else:
                low = middle + 1
        return responses, _session_id(max(low - 1, 0))

    before, _ = search()
    server.session(BOB, conversation_id=target)
    server.permissions.ensure_user("__public__")
    server.permissions.grant("__public__", target, LEVEL_READ)
    for offset in range(1, 13):
        foreign = server.session(BOB, conversation_id=_session_id(top // 3 + offset))
        server.link(foreign, PR_THREE, checked_at=time.time())
    after, recovered = search()

    assert after == before
    assert recovered != target


def test_no_statement_binds_more_ids_than_cloudflare_d1_allows(server: _Server) -> None:
    """Catches an id list past D1's 100 bound parameters, a 500 there on a full page."""
    sessions = [server.session() for _ in range(inbox.MAX_SESSIONS_PER_PAGE + 20)]
    for session in sessions:
        server.link(session, PR_ONE, checked_at=time.time())
    bound: list[int] = []

    def record(_conn, _cursor, _statement: str, parameters: object, *_args) -> None:
        bound.append(len(parameters))  # type: ignore[arg-type]

    sa.event.listen(sa.Engine, "before_cursor_execute", record)
    try:
        body = server.get(limit=inbox.MAX_SESSIONS_PER_PAGE)
    finally:
        sa.event.remove(sa.Engine, "before_cursor_execute", record)

    (pull_request,) = body["data"]
    assert len(pull_request["sessions"]) == inbox.MAX_SESSIONS_PER_PAGE
    assert max(bound) <= 100


def test_a_page_reads_a_bounded_number_of_the_viewers_grants(
    server: _Server, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Catches a page whose reads grow with history, or walk grants off the primary key."""
    monkeypatch.setattr(inbox, "SCANNED_ROWS_PER_SESSION", 2)
    executed: list[tuple[str, object]] = []

    def record(_conn, _cursor, statement: str, parameters: object, *_args) -> None:
        executed.append((statement, parameters))

    def one_page(after: str | None = None) -> list[tuple[str, object]]:
        executed.clear()
        sa.event.listen(sa.Engine, "before_cursor_execute", record)
        try:
            server.get(limit=2, include_archived="true", after=after)
        finally:
            sa.event.remove(sa.Engine, "before_cursor_execute", record)
        # Connection setup pragmas depend on pooling, not on the page.
        return [(s, p) for s, p in executed if not s.startswith("PRAGMA")]

    for index in range(3):
        server.link(server.session(), _pr(index + 1))
    pages = [one_page()]
    for _ in range(40):
        server.link(server.session(BOB), PR_ONE)
        server.link(server.session(archived=True), PR_TWO)
        server.session()
    pages += [one_page(), one_page(after=_cursor(["8" + "0" * 31]))]

    # Grants, sessions, two document batches, the page's three session reads,
    # and one read of the idle sessions' newest children.
    for statements in pages:
        assert len(statements) <= 1 + 1 + 2 + 3 + 1
    for statements in pages:
        (walk,) = [(s, p) for s, p in statements if "FROM session_permissions" in s]
        statement, parameters = walk
        assert statement.rstrip().endswith("LIMIT ? OFFSET ?")
        assert list(parameters)[-2:] == [5, 0]  # type: ignore[call-overload]
        with sa.create_engine(server.db_uri).connect() as connection:
            plan = " ".join(
                str(row[-1])
                for row in connection.exec_driver_sql(
                    "EXPLAIN QUERY PLAN " + statement,
                    parameters,  # type: ignore[arg-type]
                )
            )
        assert "sqlite_autoindex_session_permissions" in plan, plan
        assert "TEMP B-TREE" not in plan, plan
        # Id lists hold at most the page's grants, and documents only a page's worth.
        for other, other_parameters in statements:
            if "IN (" in other:
                assert len(other_parameters) <= 4 + 1, other  # type: ignore[arg-type]
            if "pull_requests" in other.split("FROM")[0]:
                assert len(other_parameters) <= 2 + 1, other  # type: ignore[arg-type]


def test_stale_sessions_are_refreshed_up_to_the_cap(server: _Server) -> None:
    """Catches fresh sessions being refreshed, and refreshes fanning out without a cap."""
    fresh = server.session()
    server.link(fresh, PR_ONE, checked_at=time.time())
    stale = []
    for index in range(inbox.MAX_REFRESHES_PER_REQUEST + 1):
        session = server.session()
        server.link(session, _pr(index + 10))
        stale.append(session)

    body = server.get()

    assert server.refreshes.started == sorted(stale)[: inbox.MAX_REFRESHES_PER_REQUEST]
    assert body["refresh_pending"] is True


def test_an_unreadable_document_is_skipped(
    server: _Server, db_uri: str, caplog: pytest.LogCaptureFixture
) -> None:
    """Catches one corrupt document failing the whole list, or going uncounted."""
    broken = server.session()
    server.link(broken, PR_ONE)
    readable = server.session()
    server.link(readable, PR_TWO)
    with sa.create_engine(db_uri).begin() as connection:
        connection.execute(
            sa.text(
                "UPDATE omnigent_conversation_metadata SET pull_requests = :doc WHERE id = :id"
            ),
            {"doc": compression.encode('{"prs": "not a list"}'), "id": bytes.fromhex(broken)},
        )

    with caplog.at_level(logging.INFO, logger=inbox.__name__):
        body = server.get()

    assert _urls(body) == [PR_TWO]
    assert _session_ids(body) == [readable]
    (record,) = [r for r in caplog.records if r.name == inbox.__name__]
    assert record.attributes["unreadable_skipped"] == 1  # type: ignore[attr-defined]
    assert PR_TWO not in record.getMessage() and PR_TWO not in str(record.attributes)  # type: ignore[attr-defined]


def test_only_the_owners_read_refreshes(server: _Server) -> None:
    """Catches a shared viewer's read making the owner's host refresh."""
    shared = server.session(BOB)
    server.link(shared, PR_ONE)
    server.permissions.grant(ALICE, shared, LEVEL_READ)

    assert server.get(ALICE)["refresh_pending"] is False
    assert server.refreshes.started == []
    assert server.get(BOB)["refresh_pending"] is True
    assert server.refreshes.started == [shared]


def test_turned_away_refreshes_neither_use_the_cap_nor_mark_one_pending(
    server: _Server, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Catches refreshes the refresher turns away counting toward the cap or pending state."""
    monkeypatch.setattr(inbox, "MAX_REFRESHES_PER_REQUEST", 1)
    sessions = [server.session(), server.session()]
    server.link(sessions[0], PR_ONE)
    server.link(sessions[1], PR_TWO)
    first, second = sorted(sessions)

    assert server.get()["refresh_pending"] is True
    assert server.refreshes.started == [first]
    # The first was just refreshed, so the cap goes to the second.
    assert server.get()["refresh_pending"] is True
    assert server.refreshes.started == [first, second]
    # Both were refreshed within the window and neither is under way.
    assert server.get()["refresh_pending"] is False
    assert server.refreshes.started == [first, second]


def test_a_refresh_under_way_is_reported_to_every_reader(server: _Server) -> None:
    """Catches ``refresh_pending`` reflecting only refreshes this read started."""
    shared = server.session(BOB)
    server.link(shared, PR_ONE)
    server.permissions.grant(ALICE, shared, LEVEL_READ)
    server.refreshes.held = {shared}

    assert server.get(BOB)["refresh_pending"] is True
    # Alice can't start a refresh, but sees the owner's still under way.
    assert server.get(ALICE)["refresh_pending"] is True
    assert server.refreshes.started == [shared]


def test_liveness_is_looked_up_only_for_running_sessions(server: _Server) -> None:
    """Catches every listed session paying for a liveness lookup clients ignore."""
    idle = server.session(updated_at=1_000)
    server.link(idle, PR_ONE)
    running = server.session(updated_at=2_000, labels={STARTUP_LABEL: "pending"})
    server.link(running, PR_TWO)

    body = server.get()

    assert server.liveness_lookups == [[running]]
    sessions = {pr["url"]: pr["sessions"][0] for pr in body["data"]}
    assert sessions[PR_TWO]["status"] == "running"
    assert (sessions[PR_TWO]["runner_online"], sessions[PR_TWO]["host_online"]) == (False, True)
    assert (sessions[PR_ONE]["runner_online"], sessions[PR_ONE]["host_online"]) == (None, None)


def test_a_running_sub_agent_shows_its_session_as_running(server: _Server) -> None:
    """Catches the roll-up losing sub-agents, as a list missing children would."""
    parent = server.session()
    server.link(parent, PR_ONE)
    child = server.session(parent_conversation_id=parent, kind="sub_agent")
    _session_status_cache[child] = "running"
    try:
        body = server.get()
    finally:
        _session_status_cache.pop(child, None)

    assert body["data"][0]["sessions"][0]["status"] == "running"
    assert server.liveness_lookups == [[parent]]


def test_the_roll_up_checks_only_a_sessions_newest_sub_agents(server: _Server) -> None:
    """Catches the children read growing with an orchestrator's history, or losing its newest."""
    parent = server.session()
    server.link(parent, PR_ONE)
    newest_first = []
    for created_at in range(inbox.CHILDREN_READ_PER_SESSION + 1, 0, -1):
        child = server.session(
            title=f"Worker {created_at}", parent_conversation_id=parent, kind="sub_agent"
        )
        with sa.create_engine(server.conversation_uri).begin() as connection:
            connection.execute(
                sa.text("UPDATE conversations SET created_at = :at WHERE id = :id"),
                {"at": created_at, "id": bytes.fromhex(child)},
            )
        newest_first.append(child)

    def status_while_running(child: str) -> str:
        _session_status_cache[child] = "running"
        try:
            return server.get()["data"][0]["sessions"][0]["status"]
        finally:
            _session_status_cache.pop(child, None)

    executed: list[tuple[str, object]] = []

    def record(_conn, _cursor, statement: str, parameters: object, *_args) -> None:
        executed.append((statement, parameters))

    sa.event.listen(sa.Engine, "before_cursor_execute", record)
    try:
        assert status_while_running(newest_first[inbox.CHILDREN_READ_PER_SESSION - 1]) == "running"
    finally:
        sa.event.remove(sa.Engine, "before_cursor_execute", record)
    assert status_while_running(newest_first[inbox.CHILDREN_READ_PER_SESSION]) == "idle"
    (read,) = [(s, p) for s, p in executed if "conversations.parent_conversation_id = " in s]
    with sa.create_engine(server.conversation_uri).connect() as connection:
        plan = " ".join(
            str(row[-1])
            for row in connection.exec_driver_sql("EXPLAIN QUERY PLAN " + read[0], read[1])  # type: ignore[arg-type]
        )
    assert "idx_conversations_parent" in plan, plan
    assert "TEMP B-TREE" not in plan, plan


def test_a_running_session_skips_the_children_read(server: _Server) -> None:
    """Catches a children read for sessions that roll up as running whatever their children do."""
    parent = server.session()
    server.link(parent, PR_ONE)
    server.session(parent_conversation_id=parent, kind="sub_agent")
    _session_status_cache[parent] = "running"
    try:
        with recorded_statements(engines=[sa.Engine]) as statements:
            body = server.get()
    finally:
        _session_status_cache.pop(parent, None)

    assert body["data"][0]["sessions"][0]["status"] == "running"
    assert not [s for s in statements if "conversations.parent_conversation_id = " in s]


def _agent_scope(server: _Server) -> None:
    server.app.state.feature_flags = resolve_feature_flags(
        {"OMNIGENT_FEATURES": "factory,inbox_pull_requests"}
    )
    # As create_app sets them, with no runner token allow-list.
    server.app.state.runner_tunnel_tokens = None
    server.app.state.agent_session_scope = AgentSessionScope(
        server.conversations,
        permission_store=server.permissions,
        auth_provider=UnifiedAuthProvider(source="header", local_single_user=False),
    )


def _agent_headers(server: _Server, source: str) -> dict[str, str]:
    token = "runner-token"
    assert server.conversations.set_runner_id(source, token_bound_runner_id(token))
    return {
        "X-Forwarded-Email": ALICE,
        ORCHESTRATION_SOURCE_HEADER: source,
        RUNNER_TUNNEL_TOKEN_HEADER: token,
    }


def test_an_agents_cursor_never_names_a_session_its_scope_hides(
    server: _Server, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Catches a cursor handing an agent the id of the viewer's session in another project."""
    monkeypatch.setattr(inbox, "SCANNED_ROWS_PER_SESSION", 1)
    _agent_scope(server)
    own_project, other_project = uuid.uuid4().hex, uuid.uuid4().hex
    ids = sorted(uuid.uuid4().hex for _ in range(6))
    # Hidden and visible sessions alternate, so every cursor spans a hidden one.
    for index, session_id in enumerate(ids):
        project = own_project if index % 2 == 0 else other_project
        server.session(conversation_id=session_id, project_id=project)
        server.link(session_id, _pr(index + 1), checked_at=time.time())
    agent = _agent_headers(server, ids[0])

    cursors, listed, after = [], [], None
    while True:
        params = {"limit": 1, **({"after": after} if after else {})}
        response = server.client.get(PATH, headers=agent, params=params)
        assert response.status_code == 200, response.text
        listed += _page_ids(response.json())
        after = response.json()["next_cursor"]
        if after is None:
            break
        cursors.append(_cursor_position(after)[0])
        assert len(cursors) < 20, "paging never ends"

    assert listed == ids[0::2]
    # Hidden sessions take no page of their own.
    assert len(cursors) == len(listed) - 1
    assert not set(cursors) & set(ids)


def test_forged_cursors_learn_nothing_about_sessions_an_agents_scope_hides(
    server: _Server, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Catches hidden grants filling the page or feeding the cursor, which lets forged
    cursors binary-search a hidden session's id."""
    monkeypatch.setattr(inbox, "SCANNED_ROWS_PER_SESSION", 1)
    _agent_scope(server)
    own_project, other_project = uuid.uuid4().hex, uuid.uuid4().hex
    ids = sorted(uuid.uuid4().hex for _ in range(6))
    for index, session_id in enumerate(ids):
        project = own_project if index % 2 == 0 else other_project
        server.session(conversation_id=session_id, project_id=project)
        server.link(session_id, _pr(index + 1), checked_at=time.time())
    agent = _agent_headers(server, ids[0])
    hidden = int(ids[1], 16)

    def page_after(position: int) -> dict:
        response = server.client.get(
            PATH, headers=agent, params={"limit": 1, "after": _cursor([f"{position:032x}"])}
        )
        assert response.status_code == 200, response.text
        return response.json()

    # The search the hidden grant used to answer: "does the cursor still equal the
    # first one?" narrows down where it lies.
    positions = [int(ids[0], 16), hidden - 1, hidden, hidden + 1, int(ids[2], 16) - 1]
    first = page_after(positions[0])["next_cursor"]
    low, high = positions[0], int(_cursor_position(first)[0], 16)
    while high - low > 1:
        middle = (low + high) // 2
        positions.append(middle)
        if page_after(middle)["next_cursor"] == first:
            low = middle
        else:
            high = middle
    with_hidden = [page_after(position) for position in positions]
    for session_id in ids[1::2]:
        assert server.permissions.revoke(ALICE, session_id)
    without_hidden = [page_after(position) for position in positions]

    assert with_hidden == without_hidden
    assert f"{high:032x}" != ids[1]


def test_an_agents_pages_move_past_a_run_of_hidden_sessions(
    server: _Server, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Catches a page stalling, or skipping a visible session, at the hidden-grant cap."""
    monkeypatch.setattr(inbox, "MAX_HIDDEN_ROWS_PER_PAGE", 1)
    _agent_scope(server)
    own_project, other_project = uuid.uuid4().hex, uuid.uuid4().hex
    ids = sorted(uuid.uuid4().hex for _ in range(9))
    for index, session_id in enumerate(ids):
        project = own_project if index % 4 == 0 else other_project
        server.session(conversation_id=session_id, project_id=project)
        server.link(session_id, _pr(index + 1), checked_at=time.time())
    agent = _agent_headers(server, ids[0])

    listed, after, pages = [], None, 0
    while True:
        params = {"limit": 5, **({"after": after} if after else {})}
        response = server.client.get(PATH, headers=agent, params=params)
        assert response.status_code == 200, response.text
        listed += _page_ids(response.json())
        after, pages = response.json()["next_cursor"], pages + 1
        if after is None:
            break
        assert pages < 20, "paging never ends"

    assert listed == ids[0::4]
    assert pages > 1


def test_an_agents_page_over_many_hidden_grants_resolves_its_origin_once(
    server: _Server, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Catches an agent's page re-resolving its origin, or reading more, per batch of grants."""
    from omnigent.stores import session_pull_request_store

    monkeypatch.setattr(session_pull_request_store, "MAX_IDS_PER_QUERY", 5)
    _agent_scope(server)
    own_project, other_project = uuid.uuid4().hex, uuid.uuid4().hex
    source = server.session(project_id=own_project)
    server.link(source, PR_ONE, checked_at=time.time())
    hidden = [server.session(project_id=other_project) for _ in range(40)]
    agent = _agent_headers(server, source)
    resolved, checked = [], []
    original_source = AgentSessionScope.source

    def spy_source(self, connection, cache=None):
        resolved.append(1)
        return original_source(self, connection, cache)

    original_hidden = AgentSessionScope.hidden

    def spy_hidden(self, target, agent_source, cache=None):
        checked.append(target.id)
        return original_hidden(self, target, agent_source, cache)

    monkeypatch.setattr(AgentSessionScope, "source", spy_source)
    monkeypatch.setattr(AgentSessionScope, "hidden", spy_hidden)
    with recorded_statements(engines=[sa.Engine]) as statements:
        response = server.client.get(PATH, headers=agent, params={"limit": 1})
    assert response.status_code == 200, response.text

    assert _page_ids(response.json()) == [source]
    assert resolved == [1]
    assert sorted(checked) == sorted(hidden)
    # Nine batches of up to five grants, each a grant walk and a three-statement session
    # read, plus about 17 for the origin and the listed session.
    queries = [s for s in statements if not s.startswith("PRAGMA")]
    assert len(queries) <= 9 * 4 + 20, len(queries)


def test_sessions_hidden_from_an_agent_are_left_out(server: _Server) -> None:
    """Catches an agent caller seeing PRs of sessions its project scope hides."""
    _agent_scope(server)
    own_project, other_project = uuid.uuid4().hex, uuid.uuid4().hex
    source = server.session(project_id=own_project)
    same_project = server.session(project_id=own_project)
    other = server.session(project_id=other_project)
    unfiled = server.session()
    for index, session in enumerate((source, same_project, other, unfiled)):
        server.link(session, _pr(index + 1), checked_at=time.time())
    agent = _agent_headers(server, source)

    def seen(headers: dict[str, str]) -> set[str]:
        response = server.client.get(PATH, headers=headers)
        assert response.status_code == 200, response.text
        return {linked["id"] for pr in response.json()["data"] for linked in pr["sessions"]}

    assert seen({"X-Forwarded-Email": ALICE}) == {source, same_project, other, unfiled}
    assert seen(agent) == {source, same_project}


def test_without_auth_every_session_is_paged_without_grants(
    single_user_server: _Server, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Catches a server without auth, which keeps no grants, listing none or reading unbounded."""
    monkeypatch.setattr(inbox, "SCANNED_ROWS_PER_SESSION", 2)
    server = single_user_server
    expected = []
    for index in range(4):
        session = server.session()
        server.link(session, _pr(index + 1))
        expected.append(session)
        server.session()
    server.link(server.session(parent_conversation_id=expected[0], kind="sub_agent"), PR_THREE)
    with sa.create_engine(server.db_uri).begin() as connection:
        connection.execute(sa.text("DELETE FROM session_permissions"))

    with recorded_statements(engines=[sa.Engine]) as statements:
        pages = server.pages(user=None, limit=1)  # type: ignore[arg-type]

    assert [sid for page in pages for sid in _page_ids(page)] == sorted(expected)
    assert pages[-1]["next_cursor"] is None
    walks = [s for s in statements if "ORDER BY omnigent_conversation_metadata.id" in s]
    assert len(walks) == len(pages)
    assert all(walk.rstrip().endswith("LIMIT ? OFFSET ?") for walk in walks)
    with sa.create_engine(server.db_uri).connect() as connection:
        plan = " ".join(
            str(row[-1])
            for row in connection.exec_driver_sql(
                "EXPLAIN QUERY PLAN " + walks[-1], (0, bytes(16), 3, 0)
            )
        )
    assert "sqlite_autoindex_omnigent_conversation_metadata" in plan, plan
    assert "TEMP B-TREE" not in plan, plan
