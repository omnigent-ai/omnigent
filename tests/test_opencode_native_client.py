"""Tests for the OpenCode HTTP + SSE client against a fake server."""

from __future__ import annotations

import json
import re
import time
from collections.abc import Callable

import httpx
import pytest

from omnigent.harnesses.opencode_native.client import (
    OpenCodeClient,
    OpenCodeClientError,
    OpenCodeEvent,
    OpenCodeSession,
    _unwrap,
    new_message_id,
)

Handler = Callable[[httpx.Request], httpx.Response]


def _client(handler: Handler, **kwargs: object) -> OpenCodeClient:
    mock = httpx.AsyncClient(
        base_url="http://opencode.test",
        transport=httpx.MockTransport(handler),
    )
    return OpenCodeClient("http://opencode.test", client=mock, **kwargs)  # type: ignore[arg-type]


_SESSION = {
    "id": "ses_1",
    "projectID": "prj_1",
    "title": "omnigent:conv_1",
    "model": {"id": "big-pickle", "providerID": "opencode"},
    "location": {"directory": "/repo"},
    "cost": 0,
    "tokens": {"input": 0},
    "time": {"created": 1},
}


def test_unwrap_returns_data_or_bare_body() -> None:
    assert _unwrap({"data": [1], "cursor": {}}) == [1]
    assert _unwrap({"location": {"directory": "/r"}, "data": {"id": "m"}}) == {"id": "m"}
    assert _unwrap({"version": "2.0.18"}) == {"version": "2.0.18"}
    assert _unwrap(None) is None


async def test_info_reads_bare_server_info() -> None:
    def handler(request: httpx.Request) -> httpx.Response:
        assert (request.method, request.url.path) == ("GET", "/api/info")
        return httpx.Response(
            200, json={"version": "2.0.18", "pid": 7, "urls": [], "paths": {"tmp": "/t"}}
        )

    client = _client(handler)
    assert (await client.info())["version"] == "2.0.18"
    await client.aclose()


async def test_create_session_posts_v2_body() -> None:
    seen: dict[str, object] = {}

    def handler(request: httpx.Request) -> httpx.Response:
        seen["method"], seen["path"] = request.method, request.url.path
        seen["body"] = json.loads(request.content)
        return httpx.Response(200, json={"data": _SESSION})

    client = _client(handler)
    session = await client.create_session(
        title="omnigent:conv_1",
        directory="/repo",
        permissions=[{"action": "*", "resource": "*", "effect": "ask"}],
        metadata={"omnigent_conversation": "conv_1"},
    )
    assert (seen["method"], seen["path"]) == ("POST", "/api/session")
    assert seen["body"] == {
        "title": "omnigent:conv_1",
        "location": {"directory": "/repo"},
        "permissions": [{"action": "*", "resource": "*", "effect": "ask"}],
        "metadata": {"omnigent_conversation": "conv_1"},
    }
    assert session == OpenCodeSession(
        id="ses_1",
        title="omnigent:conv_1",
        parent_id=None,
        directory="/repo",
        model={"id": "big-pickle", "providerID": "opencode"},
        raw=_SESSION,
    )
    await client.aclose()


async def test_create_session_passes_initial_model_only_when_given() -> None:
    bodies: list[dict[str, object]] = []

    def handler(request: httpx.Request) -> httpx.Response:
        bodies.append(json.loads(request.content))
        return httpx.Response(200, json={"data": _SESSION})

    client = _client(handler)
    await client.create_session(title="t", directory="/repo")
    await client.create_session(
        title="t", directory="/repo", model={"id": "big-pickle", "providerID": "opencode"}
    )
    assert bodies[0] == {"title": "t", "location": {"directory": "/repo"}}
    assert bodies[1]["model"] == {"id": "big-pickle", "providerID": "opencode"}
    await client.aclose()


async def test_create_session_non_object_body_raises() -> None:
    client = _client(lambda _r: httpx.Response(200, json={"data": ["x"]}))
    with pytest.raises(OpenCodeClientError):
        await client.create_session(title="t", directory="/repo")
    await client.aclose()


async def test_get_session_unwraps_and_reads_location() -> None:
    def handler(request: httpx.Request) -> httpx.Response:
        assert request.url.path == "/api/session/ses_1"
        return httpx.Response(200, json={"data": {**_SESSION, "parentID": "ses_0"}})

    client = _client(handler)
    session = await client.get_session("ses_1")
    assert session is not None
    assert session.parent_id == "ses_0"
    assert session.directory == "/repo"
    await client.aclose()


async def test_get_session_404_returns_none() -> None:
    client = _client(
        lambda _r: httpx.Response(
            404,
            json={"_tag": "SessionNotFoundError", "sessionID": "ses_x", "message": "nope"},
        )
    )
    assert await client.get_session("ses_x") is None
    await client.aclose()


async def test_list_messages_follows_cursor_pages() -> None:
    pages = {
        None: {"data": [{"id": "msg_1", "type": "user"}], "cursor": {"next": "c2"}},
        "c2": {"data": [{"id": "msg_2", "type": "assistant"}], "cursor": {"next": None}},
    }
    seen: list[dict[str, str]] = []

    def handler(request: httpx.Request) -> httpx.Response:
        assert request.url.path == "/api/session/ses_1/message"
        seen.append(dict(request.url.params))
        return httpx.Response(200, json=pages[request.url.params.get("cursor")])

    client = _client(handler)
    messages = await client.list_messages("ses_1")
    assert [m["id"] for m in messages] == ["msg_1", "msg_2"]
    assert seen == [{"order": "asc"}, {"cursor": "c2"}]
    await client.aclose()


async def test_list_messages_after_id_returns_only_newer() -> None:
    body = {"data": [{"id": "msg_1"}, {"id": "msg_2"}, {"id": "msg_3"}], "cursor": {}}
    client = _client(lambda _r: httpx.Response(200, json=body))
    newer = await client.list_messages("ses_1", after_id="msg_1")
    assert [m["id"] for m in newer] == ["msg_2", "msg_3"]
    unknown = await client.list_messages("ses_1", after_id="msg_unknown")
    assert [m["id"] for m in unknown] == ["msg_1", "msg_2", "msg_3"]
    await client.aclose()


async def test_list_messages_stops_on_repeated_cursor() -> None:
    body = {"data": [{"id": "msg_1"}], "cursor": {"next": "same"}}
    client = _client(lambda _r: httpx.Response(200, json=body))
    assert [m["id"] for m in await client.list_messages("ses_1")] == ["msg_1", "msg_1"]
    await client.aclose()


async def test_list_root_sessions_queries_newest_roots() -> None:
    seen: dict[str, object] = {}

    def handler(request: httpx.Request) -> httpx.Response:
        seen["method"], seen["path"] = request.method, request.url.path
        seen["params"] = dict(request.url.params)
        return httpx.Response(
            200,
            json={
                "data": [_SESSION, {**_SESSION, "id": "ses_0"}, "junk"],
                "cursor": {"next": None},
            },
        )

    client = _client(handler)
    sessions = await client.list_root_sessions(limit=5)
    assert (seen["method"], seen["path"]) == ("GET", "/api/session")
    assert seen["params"] == {"parentID": "null", "order": "desc", "limit": "5"}
    assert [s.id for s in sessions] == ["ses_1", "ses_0"]
    assert sessions[0].directory == "/repo"
    await client.aclose()


async def test_list_root_sessions_raises_on_error() -> None:
    client = _client(lambda request: httpx.Response(401, json={"error": "unauthorized"}))
    with pytest.raises(OpenCodeClientError):
        await client.list_root_sessions()
    await client.aclose()


async def test_get_context_unwraps_list() -> None:
    def handler(request: httpx.Request) -> httpx.Response:
        assert request.url.path == "/api/session/ses_1/context"
        return httpx.Response(200, json={"data": [{"id": "msg_9", "type": "compaction"}]})

    client = _client(handler)
    assert await client.get_context("ses_1") == [{"id": "msg_9", "type": "compaction"}]
    await client.aclose()


async def test_error_carries_status_code() -> None:
    client = _client(
        lambda _r: httpx.Response(500, json={"_tag": "UnknownError", "message": "boom"})
    )
    with pytest.raises(OpenCodeClientError) as exc_info:
        await client.info()
    assert exc_info.value.status_code == 500
    await client.aclose()


@pytest.mark.parametrize(
    ("directory", "header"),
    [("/repo", "%2Frepo"), ("/home/josé/projekt", "%2Fhome%2Fjos%C3%A9%2Fprojekt")],
)
async def test_auth_and_directory_headers_applied(directory: str, header: str) -> None:
    captured: dict[str, str] = {}

    def handler(request: httpx.Request) -> httpx.Response:
        captured["auth"] = request.headers.get("authorization", "")
        captured["dir"] = request.headers.get("x-opencode-directory", "")
        return httpx.Response(200, json={"data": [], "cursor": {}})

    client = _client(handler, headers={"Authorization": "Basic abc"}, directory=directory)
    await client.list_messages("ses_1")
    assert captured["auth"] == "Basic abc"
    assert captured["dir"] == header
    await client.aclose()


async def test_reply_permission_posts_decision() -> None:
    seen: dict[str, object] = {}

    def handler(request: httpx.Request) -> httpx.Response:
        seen["path"] = request.url.path
        seen["body"] = json.loads(request.content)
        return httpx.Response(204)

    client = _client(handler)
    assert await client.reply_permission("ses_1", "per_1", "once") is True
    assert seen["path"] == "/api/session/ses_1/permission/per_1/reply"
    assert seen["body"] == {"decision": "once"}
    await client.aclose()


async def test_reply_permission_plain_reject_omits_message() -> None:
    """A reject with feedback lets the model continue, so a plain reject sends none."""
    bodies: list[object] = []

    def handler(request: httpx.Request) -> httpx.Response:
        bodies.append(json.loads(request.content))
        return httpx.Response(204)

    client = _client(handler)
    await client.reply_permission("ses_1", "per_1", "reject")
    await client.reply_permission("ses_1", "per_2", "reject", message="use the test runner")
    assert bodies == [
        {"decision": "reject"},
        {"decision": "reject", "message": "use the test runner"},
    ]
    await client.aclose()


async def test_reply_permission_refuses_always() -> None:
    requests: list[str] = []

    def handler(request: httpx.Request) -> httpx.Response:
        requests.append(request.url.path)
        return httpx.Response(204)

    client = _client(handler)
    with pytest.raises(ValueError):
        await client.reply_permission("ses_1", "per_1", "always")
    assert requests == []
    await client.aclose()


async def test_reply_permission_http_error_raises() -> None:
    client = _client(
        lambda _r: httpx.Response(
            404,
            json={"_tag": "PermissionNotFoundError", "requestID": "per_x", "message": "gone"},
        )
    )
    with pytest.raises(OpenCodeClientError) as exc_info:
        await client.reply_permission("ses_1", "per_x", "reject", message="denied by policy")
    assert exc_info.value.status_code == 404
    await client.aclose()


async def test_reply_form_posts_typed_answer() -> None:
    seen: dict[str, object] = {}

    def handler(request: httpx.Request) -> httpx.Response:
        seen["path"] = request.url.path
        seen["body"] = json.loads(request.content)
        return httpx.Response(204)

    client = _client(handler)
    answer = {"indent": "tabs", "count": 3, "confirm": True, "langs": ["py", "ts"]}
    assert await client.reply_form("ses_1", "frm_1", answer) is True
    assert seen["path"] == "/api/session/ses_1/form/frm_1/reply"
    assert seen["body"] == {"answer": answer}
    await client.aclose()


async def test_cancel_form_deletes() -> None:
    seen: dict[str, str] = {}

    def handler(request: httpx.Request) -> httpx.Response:
        seen["method"], seen["path"] = request.method, request.url.path
        return httpx.Response(204)

    client = _client(handler)
    assert await client.cancel_form("ses_1", "frm_1") is True
    assert seen == {"method": "DELETE", "path": "/api/session/ses_1/form/frm_1"}
    await client.aclose()


async def test_list_models_unwraps_location_envelope() -> None:
    def handler(request: httpx.Request) -> httpx.Response:
        assert request.url.path == "/api/model"
        return httpx.Response(
            200,
            json={
                "location": {"directory": "/repo"},
                "data": [{"id": "big-pickle", "providerID": "opencode", "name": "Big Pickle"}],
            },
        )

    client = _client(handler)
    assert await client.list_models() == [
        {"id": "big-pickle", "providerID": "opencode", "name": "Big Pickle"}
    ]
    await client.aclose()


class _RecordingHandler:
    """MockTransport handler that records each request and returns one response."""

    def __init__(self, response: httpx.Response) -> None:
        self.response = response
        self.requests: list[httpx.Request] = []

    def __call__(self, request: httpx.Request) -> httpx.Response:
        self.requests.append(request)
        return self.response


@pytest.mark.parametrize(
    ("method", "path", "item"),
    [
        ("list_providers", "/api/provider", {"id": "opencode"}),
        (
            "list_integrations",
            "/api/integration",
            {"id": "openai", "connections": [{"type": "credential", "id": "cred_1"}]},
        ),
    ],
    ids=["providers", "integrations"],
)
async def test_list_providers(method: str, path: str, item: dict[str, object]) -> None:
    """Both list routes unwrap the response and skip non-object entries."""
    handler = _RecordingHandler(
        httpx.Response(200, json={"location": {"directory": "/repo"}, "data": [item, "junk"]})
    )
    client = _client(handler)
    assert await getattr(client, method)() == [item]
    assert [(r.method, r.url.path) for r in handler.requests] == [("GET", path)]
    await client.aclose()


async def test_connect_provider_key() -> None:
    """Send only the key by default and include supplied key form fields."""
    handler = _RecordingHandler(httpx.Response(204))
    client = _client(handler)
    assert await client.connect_provider_key("anthropic", "sk-test") is True
    assert (
        await client.connect_provider_key(
            "azure", "sk-test", label="API key", answer={"resourceName": "res"}
        )
        is True
    )
    anthropic, azure = handler.requests
    assert anthropic.method == azure.method == "POST"
    assert anthropic.url.path == "/api/integration/anthropic/connect/key"
    assert json.loads(anthropic.content) == {"key": "sk-test"}
    assert azure.url.path == "/api/integration/azure/connect/key"
    assert json.loads(azure.content) == {
        "key": "sk-test",
        "label": "API key",
        "answer": {"resourceName": "res"},
    }
    await client.aclose()


async def test_stream_events_parses_v2_frames_and_skips_heartbeats() -> None:
    sse_body = (
        'data: {"id": "evt_0", "created": 1, "type": "server.connected", "data": {}}\n'
        "\n"
        ": heartbeat\n"
        "\n"
        'data: {"id": "evt_1", "created": 2, "type": "session.text.delta", '
        '"location": {"directory": "/repo"}, '
        '"data": {"sessionID": "ses_1", "ordinal": 0, "delta": "hel"}}\n'
        "\n"
    )

    def handler(request: httpx.Request) -> httpx.Response:
        assert request.url.path == "/api/event"
        return httpx.Response(200, text=sse_body, headers={"content-type": "text/event-stream"})

    client = _client(handler)
    events = [event async for event in client.stream_events()]
    assert [e.type for e in events] == ["server.connected", "session.text.delta"]
    assert events[0].location is None
    assert events[1] == OpenCodeEvent(
        id="evt_1",
        type="session.text.delta",
        data={"sessionID": "ses_1", "ordinal": 0, "delta": "hel"},
        location={"directory": "/repo"},
    )
    await client.aclose()


async def test_stream_events_heartbeat_inside_frame_does_not_split_it() -> None:
    sse_body = (
        'data: {"id": "evt_1", "type": "session.text.delta",\n'
        ": heartbeat\n"
        'data:  "data": {"delta": "x"}}\n'
        "\n"
    )
    client = _client(lambda _r: httpx.Response(200, text=sse_body))
    events = [event async for event in client.stream_events()]
    assert [(e.id, e.type, e.data) for e in events] == [
        ("evt_1", "session.text.delta", {"delta": "x"})
    ]
    await client.aclose()


async def test_stream_events_skips_non_json_and_non_object_frames() -> None:
    sse_body = (
        "data: not-json\n\n"
        "data: [1, 2]\n\n"
        'data: {"id": "evt_2", "type": "session.status", "data": {"type": "idle"}}\n\n'
    )
    client = _client(lambda _r: httpx.Response(200, text=sse_body))
    assert [e.type async for e in client.stream_events()] == ["session.status"]
    await client.aclose()


async def test_stream_events_flushes_trailing_frame_without_blank_line() -> None:
    sse_body = 'data: {"id": "evt_3", "type": "session.idle", "data": {}}'
    client = _client(lambda _r: httpx.Response(200, text=sse_body))
    assert [e.id async for e in client.stream_events()] == ["evt_3"]
    await client.aclose()


async def test_stream_events_http_error_raises() -> None:
    client = _client(
        lambda _r: httpx.Response(401, json={"_tag": "UnauthorizedError", "message": "no"})
    )
    with pytest.raises(OpenCodeClientError) as exc_info:
        async for _event in client.stream_events():
            pass
    assert exc_info.value.status_code == 401
    await client.aclose()


async def test_get_session_server_error_raises() -> None:
    client = _client(lambda _r: httpx.Response(500, json={"error": "boom"}))
    with pytest.raises(OpenCodeClientError):
        await client.get_session("ses_1")
    await client.aclose()


async def test_get_session_non_object_returns_none() -> None:
    client = _client(lambda _r: httpx.Response(200, json=["x"]))
    assert await client.get_session("ses_1") is None
    await client.aclose()


async def test_list_messages_non_list_returns_empty() -> None:
    client = _client(lambda _r: httpx.Response(200, json={"not": "a list"}))
    assert await client.list_messages("ses_1") == []
    await client.aclose()


async def test_fork_non_object_body_raises() -> None:
    client = _client(lambda _r: httpx.Response(200, json="nope"))
    with pytest.raises(OpenCodeClientError):
        await client.fork("ses_1")
    await client.aclose()


async def test_fork_empty_session_raises_with_status() -> None:
    """2.0.18 rejects forking a session with no messages yet."""
    client = _client(
        lambda _r: httpx.Response(
            400, json={"_tag": "InvalidRequestError", "kind": "empty_session"}
        )
    )
    with pytest.raises(OpenCodeClientError) as exc_info:
        await client.fork("ses_1")
    assert exc_info.value.status_code == 400
    await client.aclose()


async def test_prompt_posts_v2_body_and_unwraps() -> None:
    seen: dict[str, object] = {}

    def handler(request: httpx.Request) -> httpx.Response:
        seen["path"] = request.url.path
        seen["body"] = json.loads(request.content)
        return httpx.Response(
            200, json={"data": {"id": "msg_1", "sessionID": "ses_1", "type": "user"}}
        )

    client = _client(handler)
    result = await client.prompt(
        "ses_1",
        text="hi",
        files=[{"uri": "data:image/png;base64,AAAA", "name": "shot.png"}],
        delivery="queue",
        message_id="msg_1",
    )
    assert seen["path"] == "/api/session/ses_1/prompt"
    assert seen["body"] == {
        "text": "hi",
        "delivery": "queue",
        "files": [{"uri": "data:image/png;base64,AAAA", "name": "shot.png"}],
        "id": "msg_1",
    }
    assert result["id"] == "msg_1"
    await client.aclose()


def test_new_message_id_sorts_by_creation_time(monkeypatch: pytest.MonkeyPatch) -> None:
    """Minted ids use OpenCode's layout, so they order with the ids it creates."""
    readings = iter(
        [1_700_000_000_000_001_000, 1_700_000_000_000_002_000, 1_700_000_000_001_000_000]
    )
    monkeypatch.setattr(time, "time_ns", lambda: next(readings))
    ids = [new_message_id() for _ in range(3)]
    assert ids[0].startswith(f"msg_{(1_700_000_000_000 * 0x1000 + 1) & 0xFFFF_FFFF_FFFF:012x}")
    assert all(re.fullmatch(r"msg_[0-9a-f]{12}[0-9A-Za-z]{14}", message_id) for message_id in ids)
    assert ids == sorted(ids)


async def test_prompt_defaults_to_steer_without_files() -> None:
    seen: dict[str, object] = {}

    def handler(request: httpx.Request) -> httpx.Response:
        seen["body"] = json.loads(request.content)
        return httpx.Response(200, json={"data": {"id": "msg_1"}})

    client = _client(handler)
    await client.prompt("ses_1", text="hi", files=[])
    assert seen["body"] == {"text": "hi", "delivery": "steer"}
    await client.aclose()


async def test_seed_context_posts_synthetic_without_resuming() -> None:
    requests: list[tuple[str, object]] = []

    def handler(request: httpx.Request) -> httpx.Response:
        requests.append((request.url.path, json.loads(request.content)))
        return httpx.Response(200, json={"data": {"id": "msg_1", "type": "synthetic"}})

    client = _client(handler)
    await client.seed_context("ses_1", "prior transcript", description="Restored")
    # A user prompt with resume=false stays pending and joins the next turn.
    assert requests == [
        (
            "/api/session/ses_1/synthetic",
            {"text": "prior transcript", "description": "Restored", "resume": False},
        )
    ]
    await client.aclose()


async def test_seed_context_raises_on_rejection() -> None:
    def handler(request: httpx.Request) -> httpx.Response:
        return httpx.Response(404, json={"_tag": "SessionNotFoundError", "message": "gone"})

    client = _client(handler)
    with pytest.raises(OpenCodeClientError):
        await client.seed_context("ses_1", "ctx", description="Restored")
    await client.aclose()


async def test_set_model_posts_model_ref() -> None:
    seen: dict[str, object] = {}

    def handler(request: httpx.Request) -> httpx.Response:
        seen["path"] = request.url.path
        seen["body"] = json.loads(request.content)
        return httpx.Response(204)

    client = _client(handler)
    await client.set_model("ses_1", provider_id="opencode", model_id="big-pickle", variant="high")
    assert seen["path"] == "/api/session/ses_1/model"
    assert seen["body"] == {
        "model": {"id": "big-pickle", "providerID": "opencode", "variant": "high"}
    }
    await client.aclose()


@pytest.mark.parametrize("interrupted", [True, False])
async def test_interrupt_reads_bare_flag(interrupted: bool) -> None:
    def handler(request: httpx.Request) -> httpx.Response:
        assert (request.method, request.url.path) == ("POST", "/api/session/ses_1/interrupt")
        return httpx.Response(200, json={"interrupted": interrupted})

    client = _client(handler)
    assert await client.interrupt("ses_1") is interrupted
    await client.aclose()


async def test_compact_posts_without_model() -> None:
    seen: dict[str, object] = {}

    def handler(request: httpx.Request) -> httpx.Response:
        seen["path"] = request.url.path
        seen["body"] = json.loads(request.content)
        return httpx.Response(200, json={"data": {"id": "msg_c", "type": "compaction"}})

    client = _client(handler)
    assert (await client.compact("ses_1"))["type"] == "compaction"
    assert seen == {"path": "/api/session/ses_1/compact", "body": {}}
    await client.aclose()


async def test_fork_before_message() -> None:
    bodies: list[object] = []

    def handler(request: httpx.Request) -> httpx.Response:
        assert request.url.path == "/api/session/ses_1/fork"
        bodies.append(json.loads(request.content))
        return httpx.Response(200, json={"data": {**_SESSION, "id": "ses_2"}})

    client = _client(handler)
    assert (await client.fork("ses_1", before="msg_3")).id == "ses_2"
    assert (await client.fork("ses_1")).id == "ses_2"
    assert bodies == [{"before": "msg_3"}, {}]
    await client.aclose()


async def test_request_json_http_error_raises() -> None:
    client = _client(lambda _r: httpx.Response(503, json={"error": "down"}))
    with pytest.raises(OpenCodeClientError):
        await client.list_messages("ses_1")
    await client.aclose()


@pytest.mark.parametrize(
    ("method", "path", "item"),
    [
        ("list_pending_permissions", "/api/session/ses_1/permission", {"id": "per_1"}),
        ("list_pending_forms", "/api/session/ses_1/form", {"id": "frm_1"}),
    ],
)
async def test_list_pending_requests_unwraps_data(
    method: str, path: str, item: dict[str, object]
) -> None:
    seen: list[str] = []

    def handler(request: httpx.Request) -> httpx.Response:
        seen.append(request.url.path)
        return httpx.Response(200, json={"data": [item, "not-an-object"]})

    client = _client(handler)
    assert await getattr(client, method)("ses_1") == [item]
    assert seen == [path]
    await client.aclose()
