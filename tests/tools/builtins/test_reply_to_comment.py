"""Comment-thread tool storage and native-runner transports."""

import json

import httpx
import pytest

from omnigent.runner.identity import ORCHESTRATION_SOURCE_HEADER
from omnigent.runner.tool_dispatch import _execute_comment_tool, filter_server_tool_schemas
from omnigent.server.feature_flags import FEATURES_ENV_VAR
from omnigent.stores.comment_store.sqlalchemy_store import SqlAlchemyCommentStore
from omnigent.tools.base import ToolContext
from omnigent.tools.builtins.list_comments import ListCommentsTool
from omnigent.tools.builtins.reply_to_comment import ReplyToCommentTool

_REPLY_SERVER_INFO = {"comment_replies": True}
_REPLY_TOOL_SCHEMA = {"name": "reply_to_comment"}


def test_reply_tool_and_list_context(db_uri: str, monkeypatch: pytest.MonkeyPatch) -> None:
    store = SqlAlchemyCommentStore(db_uri)
    monkeypatch.setattr("omnigent.runtime.get_comment_store", lambda: store)
    parent = store.add("1" * 32, "file.py", "Why?", 0, 1)
    ctx = ToolContext(
        task_id="task-test", agent_id="ag-test", conversation_id=parent.conversation_id
    )
    tool = ReplyToCommentTool()
    monkeypatch.delenv(FEATURES_ENV_VAR, raising=False)
    disabled = json.loads(tool.invoke(json.dumps({"comment_id": parent.id, "body": "No"}), ctx))
    assert "not enabled" in disabled["error"]
    assert store.get(parent.id, parent.conversation_id).reply_count == 0
    monkeypatch.setenv(FEATURES_ENV_VAR, "comment_replies")
    for index in range(21):
        output = json.loads(
            tool.invoke(json.dumps({"comment_id": parent.id, "body": f"Answer {index}"}), ctx)
        )
        assert output["reply"]["author_kind"] == "agent" and output["reply"]["created_by"] is None
    listed = json.loads(ListCommentsTool().invoke("{}", ctx))["comments"][0]
    assert listed["reply_count"] == 21
    assert len(listed["replies"]) == 20
    assert listed["replies"][0]["body"] == "Answer 1"
    assert listed["replies"][-1]["body"] == "Answer 20"
    other = ToolContext(task_id="task-test", agent_id="ag-test", conversation_id="2" * 32)
    assert "error" in json.loads(
        tool.invoke(json.dumps({"comment_id": parent.id, "body": "Wrong"}), other)
    )
    for args in ("[", "[]", "{}", json.dumps({"comment_id": parent.id, "body": " "})):
        assert "error" in json.loads(tool.invoke(args, ctx))
    no_session = ToolContext(task_id="task-test", agent_id="ag-test")
    assert "error" in json.loads(tool.invoke("{}", no_session))


@pytest.mark.asyncio
async def test_runner_comment_reply_transport() -> None:
    calls = []

    def respond(request: httpx.Request) -> httpx.Response:
        if request.url.path == "/v1/info":
            return httpx.Response(200, json=_REPLY_SERVER_INFO)
        calls.append(request)
        if request.method == "POST":
            return httpx.Response(
                200, json={"id": "3" * 32, "author_kind": "agent", "created_by": None}
            )
        if request.url.path.endswith("/replies"):
            return httpx.Response(
                200,
                json={
                    "replies": [
                        {"author_kind": "agent", "body": f"Reply {index}", "created_at": index}
                        for index in range(20, 0, -1)
                    ],
                    "next_cursor": None,
                },
            )
        return httpx.Response(200, json=[{"id": "2" * 32, "status": "draft", "reply_count": 21}])

    async with httpx.AsyncClient(
        transport=httpx.MockTransport(respond), base_url="http://test"
    ) as client:
        reply = await _execute_comment_tool(
            "reply_to_comment",
            json.dumps({"comment_id": "2" * 32, "body": "Answer"}),
            conversation_id="1" * 32,
            server_client=client,
        )
        assert json.loads(reply)["reply"]["author_kind"] == "agent"
        assert calls[0].url.path.endswith("/replies/agent")
        assert calls[0].headers[ORCHESTRATION_SOURCE_HEADER] == "1" * 32
        listed = await _execute_comment_tool(
            "list_comments", "{}", conversation_id="1" * 32, server_client=client
        )
        assert calls[-1].url.params == httpx.QueryParams({"order": "desc", "limit": "20"})
        replies = json.loads(listed)["comments"][0]["replies"]
        assert len(replies) == 20 and replies[0]["body"] == "Reply 1"
        assert await filter_server_tool_schemas([_REPLY_TOOL_SCHEMA], client) == [
            _REPLY_TOOL_SCHEMA
        ]


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("info", "reply_response"),
    [
        ({}, None),
        ({"comment_replies": False}, None),
        # A server that advertises replies but has no route answers like an older one.
        (_REPLY_SERVER_INFO, httpx.Response(404, json={"detail": "Not Found"})),
    ],
    ids=["absent", "false", "unrouted"],
)
async def test_runner_comment_reply_requires_server_support(
    info: dict[str, object], reply_response: httpx.Response | None
) -> None:
    posts = []

    def respond(request: httpx.Request) -> httpx.Response:
        if request.url.path == "/v1/info":
            return httpx.Response(200, json=info)
        posts.append(request)
        assert reply_response is not None, "reply sent to a server without reply support"
        return reply_response

    async with httpx.AsyncClient(
        transport=httpx.MockTransport(respond), base_url="http://test"
    ) as client:
        advertised = await filter_server_tool_schemas([_REPLY_TOOL_SCHEMA], client)
        assert advertised == ([_REPLY_TOOL_SCHEMA] if reply_response is not None else [])
        error = json.loads(
            await _execute_comment_tool(
                "reply_to_comment",
                json.dumps({"comment_id": "2" * 32, "body": "Answer"}),
                conversation_id="1" * 32,
                server_client=client,
            )
        )
    assert "does not support comment replies" in error["error"]
    assert len(posts) == (1 if reply_response is not None else 0)


@pytest.mark.asyncio
async def test_runner_comment_context_degrades_per_thread() -> None:
    calls = []

    def respond(request: httpx.Request) -> httpx.Response:
        if request.url.path == "/v1/info":
            return httpx.Response(200, json=_REPLY_SERVER_INFO)
        calls.append(request)
        if request.method == "POST":
            return httpx.Response(409, json={"detail": "A comment can have at most 200 replies"})
        if request.url.path.endswith(f"{'2' * 32}/replies"):
            return httpx.Response(503)
        if request.url.path.endswith("/replies"):
            reply = {"author_kind": "user", "body": "Recovered", "created_at": 1}
            return httpx.Response(200, json={"replies": [reply], "next_cursor": None})
        return httpx.Response(
            200,
            json=[
                {"id": "2" * 32, "reply_count": 1},
                {"id": "3" * 32, "reply_count": 1},
                # An older server omits reply_count and has no thread route.
                {"id": "4" * 32},
            ],
        )

    async with httpx.AsyncClient(
        transport=httpx.MockTransport(respond), base_url="http://test"
    ) as client:
        listed = json.loads(
            await _execute_comment_tool(
                "list_comments", "{}", conversation_id="1" * 32, server_client=client
            )
        )
        assert len(calls) == 3
        assert listed["comments"][0]["replies"] == []
        assert "503" in listed["comments"][0]["replies_note"]
        assert listed["comments"][1]["replies"] == [
            {"author_kind": "user", "body": "Recovered", "created_at": 1}
        ]
        assert "replies_note" not in listed["comments"][1]
        assert listed["comments"][2]["replies"] == []
        error = json.loads(
            await _execute_comment_tool(
                "reply_to_comment",
                json.dumps({"comment_id": "2" * 32, "body": "Answer"}),
                conversation_id="1" * 32,
                server_client=client,
            )
        )
        assert "at most 200 replies" in error["error"]

    # Threads switched off after replies existed: keep the count, skip thread reads and advice.
    disabled_calls = []

    def respond_disabled(request: httpx.Request) -> httpx.Response:
        if request.url.path == "/v1/info":
            return httpx.Response(200, json={"comment_replies": False})
        disabled_calls.append(request)
        return httpx.Response(200, json=[{"id": "2" * 32, "reply_count": 3}])

    async with httpx.AsyncClient(
        transport=httpx.MockTransport(respond_disabled), base_url="http://test"
    ) as client:
        comment = json.loads(
            await _execute_comment_tool(
                "list_comments", "{}", conversation_id="1" * 32, server_client=client
            )
        )["comments"][0]
    assert [request.url.path for request in disabled_calls] == [
        f"/v1/sessions/{'1' * 32}/comments"
    ]
    assert comment["reply_count"] == 3 and comment["replies"] == []
    assert "replies_note" not in comment
