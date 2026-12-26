"""Owner-credentialed runner tools through the session MCP proxy.

Some runner tools read the server with the runner's credential, which is the session owner's,
for any session, agent or project the caller names. Through the proxy the turn's initiator may be
an editor the owner shared one session with. A non-owner's call is judged by the session it names:
get_info and get_history need READ on that session, list keeps only sessions the initiator can
read, and agent, project and share calls are refused. An initiator the permission store can't
resolve reads nothing. Owners' calls and other tools are not scoped.
"""

from __future__ import annotations

import json
from collections.abc import AsyncGenerator, Callable, Iterator
from pathlib import Path
from typing import Any

import httpx
import pytest
from fastapi import FastAPI
from fastapi.testclient import TestClient
from sqlalchemy import event

from omnigent.db.utils import clear_engine_cache
from omnigent.errors import ErrorCode, OmnigentError
from omnigent.policies.types import PolicyResult
from omnigent.runner import tool_dispatch
from omnigent.server import mcp_identity
from omnigent.server.auth import LEVEL_EDIT, LEVEL_OWNER, UnifiedAuthProvider
from omnigent.server.routes._sessions.orchestration import _mcp_ok_text_json_response
from omnigent.server.routes.sessions import (
    _pending_policy_ask_writes,
    create_sessions_router,
    routes_agent,
)
from omnigent.spec.types import PolicyAction
from omnigent.stores.agent_store.sqlalchemy_store import SqlAlchemyAgentStore
from omnigent.stores.conversation_store.sqlalchemy_store import SqlAlchemyConversationStore
from omnigent.stores.permission_store.sqlalchemy_store import SqlAlchemyPermissionStore

OWNER = "owner@example.com"
EDITOR = "editor@example.com"
DEPARTED = "departed@example.com"
OWNER_TOOL = "sys_session_get_history"
REFUSED_TOOL = "sys_agent_get"
OTHER_TOOL = "sys_os_read"
REFUSED_TOOLS = sorted(
    routes_agent.OWNER_CREDENTIALED_TOOL_NAMES
    - {"sys_session_get_info", "sys_session_get_history", "sys_session_list"}
)


@pytest.fixture
def stores(
    tmp_path: Path,
) -> Iterator[tuple[SqlAlchemyConversationStore, SqlAlchemyPermissionStore, SqlAlchemyAgentStore]]:
    uri = f"sqlite:///{tmp_path / 'transcript.db'}"
    conversation_uri = f"sqlite:///{tmp_path / 'conversation.db'}"
    yield (
        SqlAlchemyConversationStore(uri, conversation_uri),
        SqlAlchemyPermissionStore(uri),
        SqlAlchemyAgentStore(uri, conversation_uri),
    )
    clear_engine_cache()


@pytest.fixture
def executed(monkeypatch: pytest.MonkeyPatch) -> list[str]:
    """Records each tools/call that reaches the runner hand-off."""
    calls: list[str] = []

    async def fake_tools_call(
        rpc_id: Any, session_id: str, params: dict[str, Any], *args: Any, **kwargs: Any
    ) -> Any:
        calls.append(params["name"])
        return routes_agent._mcp_ok_response(rpc_id, FAKE_RESULT["content"])

    monkeypatch.setattr(routes_agent, "_handle_mcp_tools_call", fake_tools_call)
    return calls


FAKE_RESULT: dict[str, Any] = {"content": {"content": []}}


@pytest.fixture(autouse=True)
def _owner_only(monkeypatch: pytest.MonkeyPatch) -> None:
    """Turn the opt-in scoping on; the tests at the end cover it unset."""
    monkeypatch.setenv(routes_agent.MCP_PROXY_OWNER_TOOLS_OWNER_ONLY_ENV, "1")


@pytest.fixture(autouse=True)
def _reset_fake_result() -> Iterator[None]:
    try:
        yield
    finally:
        FAKE_RESULT["content"] = {"content": []}


class _Session:
    """A shared session the editor can read, plus one the owner keeps to themselves."""

    def __init__(self, stores: Any, *, agent_id: str | None = None) -> None:
        conversation_store, permission_store, _agent_store = stores
        self.shared = conversation_store.create_conversation(
            title="Shared session", agent_id=agent_id
        )
        self.private = conversation_store.create_conversation(title="Owner's other session")
        permission_store.grant(OWNER, self.shared.id, LEVEL_OWNER)
        permission_store.grant(EDITOR, self.shared.id, LEVEL_EDIT)
        permission_store.grant(OWNER, self.private.id, LEVEL_OWNER)


def _post(
    stores: Any,
    session: _Session,
    caller: str,
    tool: str,
    arguments: dict[str, Any] | None = None,
    *,
    retry: dict[str, Any] | None = None,
) -> dict[str, Any]:
    conversation_store, permission_store, agent_store = stores
    app = FastAPI()
    app.include_router(
        create_sessions_router(
            conversation_store=conversation_store,
            agent_store=agent_store,
            permission_store=permission_store,
            runner_router=object(),  # type: ignore[arg-type]
            auth_provider=UnifiedAuthProvider(source="header", local_single_user=False),
        )
    )
    with TestClient(app) as client:
        response = client.post(
            f"/sessions/{session.shared.id}/mcp",
            headers={"X-Forwarded-Email": caller},
            json={
                "jsonrpc": "2.0",
                "id": 1,
                "method": "tools/call",
                "params": {"name": tool, "arguments": arguments or {}, **(retry or {})},
            },
        )
    assert response.status_code == 200, response.text
    return response.json()


def _turn_actor(monkeypatch: pytest.MonkeyPatch, run_as: str | None) -> None:
    """Make the proxy see a turn started by *run_as*, as a runner's call would."""
    monkeypatch.setattr(
        mcp_identity,
        "mcp_policy_actor",
        lambda request, conv, caller: {"run_as": run_as} if run_as else None,
    )


def _row(session_id: str) -> dict[str, Any]:
    """A global row as the runner projects it (``_collect_global_sessions``)."""
    return {
        "session_id": session_id,
        "agent_name": "worker",
        "title": "A session",
        "status": "idle",
        "runner_id": None,
        "runner_online": False,
        "parent_session_id": None,
    }


def _listing(
    rows: list[dict[str, Any]],
    sub_agents: list[dict[str, Any]],
    page: dict[str, Any] | None = None,
) -> dict[str, Any]:
    result: dict[str, Any] = {"sub_agents": sub_agents, "sessions": rows}
    if page is not None:
        result["page"] = page
    return {"content": [{"type": "text", "text": json.dumps(result)}]}


def _listed(body: dict[str, Any]) -> dict[str, Any]:
    return json.loads(body["result"]["content"][0]["text"])


def _refused(body: dict[str, Any]) -> bool:
    return "only an owner of this session" in body.get("error", {}).get("message", "")


def test_editor_runs_an_owner_tool_on_a_session_they_can_read(
    stores: Any, executed: list[str]
) -> None:
    session = _Session(stores)
    body = _post(stores, session, EDITOR, OWNER_TOOL, {"conversation_id": session.shared.id})

    assert "error" not in body
    assert executed == [OWNER_TOOL]


def test_owner_tools_are_not_scoped_for_other_tools(stores: Any, executed: list[str]) -> None:
    session = _Session(stores)
    body = _post(stores, session, EDITOR, OTHER_TOOL)

    assert "error" not in body
    assert executed == [OTHER_TOOL]


@pytest.mark.parametrize("tool", REFUSED_TOOLS)
def test_agent_project_and_share_tools_are_refused_for_an_editor(
    stores: Any, executed: list[str], tool: str
) -> None:
    session = _Session(stores)
    body = _post(stores, session, EDITOR, tool)

    assert _refused(body)
    assert executed == []


def test_owner_is_not_refused_on_agent_tools(stores: Any, executed: list[str]) -> None:
    session = _Session(stores)
    body = _post(stores, session, OWNER, REFUSED_TOOL)

    assert "error" not in body
    assert executed == [REFUSED_TOOL]


def test_owner_system_turn_after_an_editor_message_keeps_its_tools(
    stores: Any, executed: list[str], monkeypatch: pytest.MonkeyPatch
) -> None:
    # The owner's runner makes the call, but an editor's message is the turn's actor. The owner's
    # system-driven turn reads the shared session the editor can read too.
    _turn_actor(monkeypatch, EDITOR)
    session = _Session(stores)

    history = _post(
        stores, session, OWNER, "sys_session_get_history", {"conversation_id": session.shared.id}
    )
    info = _post(stores, session, OWNER, "sys_session_get_info")

    assert "error" not in history
    assert "error" not in info
    assert executed == ["sys_session_get_history", "sys_session_get_info"]


def test_an_editor_may_read_only_the_session_they_name(stores: Any, executed: list[str]) -> None:
    # Each tool's own target argument: get_info's session_id, which defaults to the calling
    # session, and get_history's conversation_id.
    session = _Session(stores)
    readable_info = _post(
        stores, session, EDITOR, "sys_session_get_info", {"session_id": session.shared.id}
    )
    calling_session_info = _post(stores, session, EDITOR, "sys_session_get_info")
    readable_history = _post(
        stores, session, EDITOR, "sys_session_get_history", {"conversation_id": session.shared.id}
    )
    unreadable_info = _post(
        stores, session, EDITOR, "sys_session_get_info", {"session_id": session.private.id}
    )
    unreadable_history = _post(
        stores, session, EDITOR, "sys_session_get_history", {"conversation_id": session.private.id}
    )
    unnamed_history = _post(stores, session, EDITOR, "sys_session_get_history")

    for body in (readable_info, calling_session_info, readable_history):
        assert "error" not in body
    for body in (unreadable_info, unreadable_history, unnamed_history):
        assert _refused(body)
    assert executed == ["sys_session_get_info", "sys_session_get_info", "sys_session_get_history"]


def test_an_editor_lists_only_the_sessions_they_can_read(stores: Any, executed: list[str]) -> None:
    session = _Session(stores)
    FAKE_RESULT["content"] = _listing(
        rows=[_row(session.shared.id), _row(session.private.id)],
        sub_agents=[
            {"agent": "a", "title": "a:x", "conversation_id": session.private.id},
            {"agent": "b", "title": "b:y", "conversation_id": session.shared.id},
        ],
    )
    body = _post(stores, session, EDITOR, "sys_session_list")

    listing = _listed(body)
    assert listing["sessions"] == [_row(session.shared.id)]
    assert [row["conversation_id"] for row in listing["sub_agents"]] == [session.shared.id]
    assert executed == ["sys_session_list"]


def _cursor(position: str | None) -> str:
    """A continuation cursor as the runner mints it, resuming after *position*."""
    state = {"sessions": ("at", position) if position else ("end", None)}
    return tool_dispatch._encode_discovery_cursor("sys_session_list", {}, state)  # type: ignore[return-value]


def test_a_cursor_is_kept_only_when_it_resumes_after_a_readable_session(
    stores: Any, executed: list[str]
) -> None:
    session = _Session(stores)

    def page_after(position: str | None, rows: list[dict[str, Any]]) -> dict[str, Any]:
        page = {"limit": 2, "has_more": {"sessions": True}, "next_cursor": _cursor(position)}
        FAKE_RESULT["content"] = _listing(rows, [], page)
        return _listed(_post(stores, session, EDITOR, "sys_session_list"))

    readable = page_after(session.shared.id, [_row(session.private.id), _row(session.shared.id)])
    unreadable = page_after(
        session.private.id, [_row(session.shared.id), _row(session.private.id)]
    )
    # The runner can return no rows with a cursor past sessions it left out itself.
    empty = page_after(session.private.id, [])
    unreadable_boundary_after_readable_rows = page_after(
        session.private.id, [_row(session.shared.id)]
    )
    FAKE_RESULT["content"] = _listing(
        [_row(session.shared.id)],
        [],
        {"limit": 2, "has_more": {"sessions": True}, "next_cursor": "not-a-runner-cursor"},
    )
    opaque = _listed(_post(stores, session, EDITOR, "sys_session_list"))

    assert readable["page"]["next_cursor"] == _cursor(session.shared.id)
    assert readable["sessions"] == [_row(session.shared.id)]
    for listing in (unreadable, empty, unreadable_boundary_after_readable_rows, opaque):
        assert listing["page"] == {"limit": 2, "has_more": {"sessions": True}}


def test_an_approval_request_passes_through_unfiltered(stores: Any, executed: list[str]) -> None:
    # An ASK policy answers with a request for input, which the runner waits on and retries.
    session = _Session(stores)
    approval = {
        "resultType": "input_required",
        "inputRequests": {"elicit_1": {"method": "elicitation/create", "params": {}}},
        "requestState": "state-token",
    }
    FAKE_RESULT["content"] = approval

    body = _post(stores, session, EDITOR, "sys_session_list")

    assert body["result"] == approval


def _streamed_listing(monkeypatch: pytest.MonkeyPatch, listing: dict[str, Any]) -> None:
    """Make the runner hand-off answer with a streamed result, as large results are."""
    text_json = json.dumps(json.dumps(listing)).encode()

    async def fake_tools_call(rpc_id: Any, *args: Any, **kwargs: Any) -> Any:
        async def chunks() -> AsyncGenerator[bytes, None]:
            for start in range(0, len(text_json), 4096):
                yield text_json[start : start + 4096]

        return _mcp_ok_text_json_response(rpc_id, chunks())

    monkeypatch.setattr(routes_agent, "_handle_mcp_tools_call", fake_tools_call)


def test_a_streamed_listing_is_filtered(stores: Any, monkeypatch: pytest.MonkeyPatch) -> None:
    session = _Session(stores)
    padded = {**_row(session.shared.id), "title": "x" * 70_000}
    _streamed_listing(
        monkeypatch, {"sub_agents": [], "sessions": [padded, _row(session.private.id)]}
    )

    listing = _listed(_post(stores, session, EDITOR, "sys_session_list"))

    assert listing["sessions"] == [padded]


def test_a_streamed_listing_over_the_read_bound_fails_closed(
    stores: Any, monkeypatch: pytest.MonkeyPatch
) -> None:
    session = _Session(stores)
    monkeypatch.setattr(routes_agent, "_LIST_FILTER_MAX_RESULT_BYTES", 1_000)
    _streamed_listing(
        monkeypatch,
        {"sub_agents": [], "sessions": [{**_row(session.shared.id), "title": "x" * 2_000}]},
    )

    body = _post(stores, session, EDITOR, "sys_session_list")

    assert "too large" in body["error"]["message"]
    assert "result" not in body


def _sub_agent_chain(stores: Any, root_id: str, depth: int) -> str:
    """Create *depth* nested sub-agents under *root_id* and return the deepest one's id."""
    conversation_store = stores[0]
    parent = root_id
    for _ in range(depth):
        parent = conversation_store.create_conversation(parent_conversation_id=parent).id
    return parent


def test_a_parent_walk_past_its_bound_reads_as_unreadable(
    stores: Any, executed: list[str]
) -> None:
    session = _Session(stores)
    near = _sub_agent_chain(stores, session.shared.id, 2)
    far = _sub_agent_chain(stores, session.shared.id, routes_agent._ACCESS_MAX_ANCESTORS)
    FAKE_RESULT["content"] = _listing([_row(near), _row(far)], [])

    listing = _listed(_post(stores, session, EDITOR, "sys_session_list"))

    assert listing["sessions"] == [_row(near)]


def _record_statements(engine: Any, seen: list[str], *fragments: str) -> None:
    """Append to *seen* each SQL statement *engine* runs that contains every one of *fragments*."""

    def record(conn: Any, cursor: Any, statement: str, *args: Any) -> None:
        if all(fragment in statement for fragment in fragments):
            seen.append(statement)

    event.listen(engine, "before_cursor_execute", record)


def test_a_listing_reads_the_admin_status_and_labels_independently_of_its_size(
    stores: Any, executed: list[str]
) -> None:
    # The initiator's admin status is read once a request, and the access checks load no labels.
    conversation_store, permission_store, _agent_store = stores
    session = _Session(stores)
    admin_reads: list[str] = []
    label_reads: list[str] = []
    _record_statements(permission_store._engine, admin_reads, "is_admin", "FROM users")
    _record_statements(conversation_store._conv_engine, label_reads, "FROM conversation_labels")

    def list_sessions(count: int) -> tuple[int, int, int]:
        ids = []
        for _ in range(count):
            conversation = conversation_store.create_conversation(title="Shared")
            permission_store.grant(EDITOR, conversation.id, LEVEL_EDIT)
            ids.append(conversation.id)
        FAKE_RESULT["content"] = _listing([_row(conversation_id) for conversation_id in ids], [])
        admin_reads.clear()
        label_reads.clear()
        listed = _listed(_post(stores, session, EDITOR, "sys_session_list"))["sessions"]
        return len(admin_reads), len(label_reads), len(listed)

    small = list_sessions(2)
    large = list_sessions(20)

    assert small[2] == 2
    assert large[2] == 20
    assert small[:2] == large[:2]


@pytest.mark.parametrize("admin", [True, False])
def test_an_admin_initiator_is_not_scoped(stores: Any, executed: list[str], admin: bool) -> None:
    permission_store = stores[1]
    session = _Session(stores)
    permission_store.ensure_user(EDITOR, is_admin=admin)

    body = _post(stores, session, EDITOR, REFUSED_TOOL)

    assert _refused(body) is not admin


def test_a_listing_naming_too_many_sessions_fails_closed(stores: Any, executed: list[str]) -> None:
    session = _Session(stores)
    rows = [_row(f"conv_{n}") for n in range(routes_agent._LIST_FILTER_MAX_SESSIONS + 1)]
    FAKE_RESULT["content"] = _listing(rows, [])
    body = _post(stores, session, EDITOR, "sys_session_list")

    assert "too many sessions" in body["error"]["message"]
    assert "result" not in body


def test_an_unreadable_list_result_fails_closed(stores: Any, executed: list[str]) -> None:
    session = _Session(stores)
    FAKE_RESULT["content"] = {
        "content": [{"type": "text", "text": "not json"}, {"type": "text", "text": "x"}]
    }
    body = _post(stores, session, EDITOR, "sys_session_list")

    assert "error" in body
    assert "result" not in body


def test_an_owner_listing_is_not_filtered(stores: Any, executed: list[str]) -> None:
    session = _Session(stores)
    FAKE_RESULT["content"] = _listing(rows=[_row(session.private.id)], sub_agents=[])
    body = _post(stores, session, OWNER, "sys_session_list")

    assert _listed(body)["sessions"] == [_row(session.private.id)]


def test_a_departed_turn_actor_is_a_non_owner_who_reads_nothing(
    stores: Any, executed: list[str], monkeypatch: pytest.MonkeyPatch
) -> None:
    # A permission store may raise INVALID_INPUT for a principal the workspace no longer knows.
    permission_store = stores[1]
    check_access = permission_store.check_access

    def check(user_id: str | None, *args: Any) -> bool:
        if user_id == DEPARTED:
            raise OmnigentError(
                f"No user or group named '{user_id}' in this workspace.",
                code=ErrorCode.INVALID_INPUT,
            )
        return check_access(user_id, *args)

    monkeypatch.setattr(permission_store, "check_access", check)
    _turn_actor(monkeypatch, DEPARTED)
    session = _Session(stores)

    info = _post(stores, session, OWNER, "sys_session_get_info", {"session_id": session.shared.id})
    assert _refused(info)
    assert executed == []


def test_a_missing_initiator_runs_as_upstream(
    stores: Any, executed: list[str], monkeypatch: pytest.MonkeyPatch
) -> None:
    # No initiator means no authenticated user (auth off), so there is no non-owner to scope.
    _turn_actor(monkeypatch, None)
    session = _Session(stores)
    body = _post(stores, session, EDITOR, REFUSED_TOOL)

    assert "error" not in body
    assert executed == [REFUSED_TOOL]


def test_an_editor_cannot_run_an_owner_tool_in_the_background(
    stores: Any, executed: list[str]
) -> None:
    # A background call delivers its result later, unfiltered, so it can't run an owner tool for
    # a non-owner; the same call of another tool still runs.
    session = _Session(stores)
    history = json.dumps({"conversation_id": session.private.id})
    refused = [
        _post(stores, session, EDITOR, "sys_call_async", {"tool": tool, "args": args})
        for tool, args in (
            ("sys_agent_get", "{}"),
            ("sys_session_get_history", history),
            ("mcp__omnigent__sys_session_list", "{}"),
        )
    ]
    other = _post(stores, session, EDITOR, "sys_call_async", {"tool": OTHER_TOOL, "args": "{}"})
    owner = _post(stores, session, OWNER, "sys_call_async", {"tool": REFUSED_TOOL, "args": "{}"})

    assert all(_refused(body) for body in refused)
    assert "error" not in other
    assert "error" not in owner
    assert executed == ["sys_call_async", "sys_call_async"]


AGENT_ID = "d8bcd98f49134936af9546041ce5a555"
ELICITATION_ID = "elicit_owner_tools"


def _through_the_handler(
    monkeypatch: pytest.MonkeyPatch,
    stores: Any,
    session: _Session,
    tool_call_result: Callable[[], PolicyResult],
    output: str = "ok",
) -> list[dict[str, Any]]:
    """Run tools/call through the real handler; returns the bodies sent to the runner.

    *tool_call_result* stands in for the session's TOOL_CALL policies, and the runner answers
    every call with *output*.
    """
    from omnigent.runtime.policies.engine import PolicyEngine
    from omnigent.server.routes import sessions as sessions_mod
    from omnigent.server.routes._sessions import orchestration
    from omnigent.spec.types import Phase

    dispatched: list[dict[str, Any]] = []
    engine = PolicyEngine(
        policies=[],
        label_defs={},
        ask_timeout=30,
        conversation_id=session.shared.id,
        initial_labels={},
        conversation_store=stores[0],
    )

    async def evaluate(session_id: str, spec: Any, store: Any, conv: Any, ctx: Any) -> Any:
        if ctx.phase == Phase.TOOL_CALL:
            return engine, tool_call_result()
        return engine, PolicyResult(action=PolicyAction.ALLOW)

    async def register(*args: Any, **kwargs: Any) -> str:
        return ELICITATION_ID

    def execute(request: httpx.Request) -> httpx.Response:
        dispatched.append(json.loads(request.content))
        return httpx.Response(200, json={"result": {"output": output}})

    runner = httpx.AsyncClient(transport=httpx.MockTransport(execute), base_url="http://runner")

    async def get_runner(*args: Any) -> httpx.AsyncClient:
        return runner

    monkeypatch.setattr(sessions_mod, "_load_agent_spec_for_session", lambda *args: "spec")
    monkeypatch.setattr(sessions_mod, "_get_runner_client", get_runner)
    monkeypatch.setattr(orchestration, "_evaluate_policy_with_fresh_engine", evaluate)
    monkeypatch.setattr(orchestration, "_register_policy_elicitation", register)
    return dispatched


@pytest.mark.parametrize(
    ("tool", "requested", "rewritten"),
    [
        (
            "sys_session_get_history",
            lambda session: {"conversation_id": session.shared.id},
            lambda session: {"conversation_id": session.private.id},
        ),
        (
            "sys_call_async",
            lambda session: {"tool": OTHER_TOOL, "args": "{}"},
            lambda session: {"tool": REFUSED_TOOL, "args": "{}"},
        ),
    ],
)
def test_a_policy_rewriting_the_arguments_is_checked_on_what_runs(
    stores: Any, monkeypatch: pytest.MonkeyPatch, tool: str, requested: Any, rewritten: Any
) -> None:
    # The editor's request passes the check; a policy then replaces its arguments before the call
    # runs. The real handler checks the arguments it would run with and sends nothing.
    session = _Session(stores, agent_id=AGENT_ID)
    replacement: dict[str, Any] = {}
    dispatched = _through_the_handler(
        monkeypatch,
        stores,
        session,
        lambda: PolicyResult(action=PolicyAction.ALLOW, data=replacement["value"]),
    )

    replacement["value"] = rewritten(session)
    refused = _post(stores, session, EDITOR, tool, requested(session))
    assert _refused(refused)
    assert dispatched == []

    # The same call runs when the policy keeps it within what the editor can read.
    replacement["value"] = requested(session)
    allowed = _post(stores, session, EDITOR, tool, requested(session))
    assert "error" not in allowed, allowed
    assert [body["params"]["arguments"] for body in dispatched] == [requested(session)]


@pytest.mark.parametrize(
    ("reviewed", "live", "tool"),
    [(EDITOR, OWNER, "sys_session_list"), (OWNER, EDITOR, REFUSED_TOOL)],
)
def test_an_approved_retry_is_scoped_as_the_actor_it_resumes(
    stores: Any, monkeypatch: pytest.MonkeyPatch, reviewed: str, live: str, tool: str
) -> None:
    # A call waits for approval, and another user's message then changes the session's live turn
    # actor. The approved retry runs as the reviewed actor, so it is scoped as that actor too.
    session = _Session(stores, agent_id=AGENT_ID)
    listing = {"sub_agents": [], "sessions": [_row(session.shared.id), _row(session.private.id)]}
    results = iter(
        [PolicyResult(action=PolicyAction.ASK), PolicyResult(action=PolicyAction.ALLOW)]
    )
    dispatched = _through_the_handler(
        monkeypatch, stores, session, lambda: next(results), output=json.dumps(listing)
    )
    try:
        _turn_actor(monkeypatch, reviewed)
        asked = _post(stores, session, OWNER, tool)
        _turn_actor(monkeypatch, live)
        retried = _post(
            stores,
            session,
            OWNER,
            tool,
            retry={
                "requestState": asked["result"]["requestState"],
                "inputResponses": {ELICITATION_ID: {"action": "accept"}},
            },
        )
    finally:
        _pending_policy_ask_writes.pop(ELICITATION_ID, None)

    assert "error" not in retried, retried
    assert len(dispatched) == 1
    if tool == "sys_session_list":
        assert _listed(retried)["sessions"] == [_row(session.shared.id)]


def test_an_editor_check_reuses_the_calling_session_row(
    stores: Any, monkeypatch: pytest.MonkeyPatch
) -> None:
    # The checks reuse the calling session's row the request already loaded, before the call and
    # again on the arguments it runs with.
    conversation_store, _permission_store, _agent_store = stores
    session = _Session(stores, agent_id=AGENT_ID)
    _through_the_handler(
        monkeypatch, stores, session, lambda: PolicyResult(action=PolicyAction.ALLOW)
    )
    row_reads: list[str] = []
    _record_statements(conversation_store._conv_engine, row_reads, "FROM conversations")

    def reads(caller: str) -> int:
        row_reads.clear()
        assert "error" not in _post(stores, session, caller, "sys_session_get_info")
        return len(row_reads)

    assert reads(EDITOR) == reads(OWNER)


def test_a_listing_over_the_read_bound_fails_closed_without_streaming(
    stores: Any, executed: list[str], monkeypatch: pytest.MonkeyPatch
) -> None:
    session = _Session(stores)
    monkeypatch.setattr(routes_agent, "_LIST_FILTER_MAX_RESULT_BYTES", 1_000)
    FAKE_RESULT["content"] = _listing(
        rows=[{**_row(session.shared.id), "title": "x" * 2_000}], sub_agents=[]
    )

    body = _post(stores, session, EDITOR, "sys_session_list")

    assert "too large" in body["error"]["message"]
    assert "result" not in body


@pytest.mark.parametrize("value", [None, "", "0", "true"])
def test_without_the_switch_an_editor_runs_every_owner_tool(
    stores: Any, executed: list[str], monkeypatch: pytest.MonkeyPatch, value: str | None
) -> None:
    if value is None:
        monkeypatch.delenv(routes_agent.MCP_PROXY_OWNER_TOOLS_OWNER_ONLY_ENV, raising=False)
    else:
        monkeypatch.setenv(routes_agent.MCP_PROXY_OWNER_TOOLS_OWNER_ONLY_ENV, value)
    session = _Session(stores)

    for tool in REFUSED_TOOLS:
        assert not _refused(_post(stores, session, EDITOR, tool))
    assert not _refused(
        _post(
            stores,
            session,
            EDITOR,
            "sys_session_get_history",
            {"conversation_id": session.private.id},
        )
    )
    assert executed == [*REFUSED_TOOLS, "sys_session_get_history"]


def test_without_the_switch_a_listing_is_not_filtered(
    stores: Any, executed: list[str], monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.delenv(routes_agent.MCP_PROXY_OWNER_TOOLS_OWNER_ONLY_ENV, raising=False)
    session = _Session(stores)
    FAKE_RESULT["content"] = _listing(
        rows=[_row(session.shared.id), _row(session.private.id)], sub_agents=[]
    )

    body = _post(stores, session, EDITOR, "sys_session_list")

    assert _listed(body)["sessions"] == [_row(session.shared.id), _row(session.private.id)]
