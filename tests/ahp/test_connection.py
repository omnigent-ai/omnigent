"""One AHP connection over an in-memory session backend."""

from __future__ import annotations

import asyncio
import time
from collections.abc import AsyncIterator
from typing import Any

import pytest

from omnigent.ahp.connection import AhpConnection, AuthGrant
from omnigent.ahp.protocol import AhpError, AhpErrorCode, SessionStatus
from tests._helpers.polling import poll_until_async
from tests.ahp._fakes import Client, FakeBackend

SESSION = "ahp-session:/conv_1"
CHAT = "ahp-chat:/conv_1"
RESOURCE = {"resource": "api://omnigent-test", "scopes_supported": ["api://omnigent-test/x"]}


def _user(item_id: str, text: str) -> dict[str, Any]:
    return {
        "id": item_id,
        "type": "message",
        "role": "user",
        "content": [{"type": "input_text", "text": text}],
        "created_at": 1767225600,
    }


class _Authenticator:
    def __init__(self, expires_in: float | None = None) -> None:
        self.tokens: list[str] = []
        self.expires_in = expires_in

    def protected_resources(self) -> list[dict[str, Any]]:
        return [RESOURCE]

    async def authenticate(self, resource: str, token: str) -> AuthGrant:
        self.tokens.append(token)
        if token != "good-token":
            raise AhpError(AhpErrorCode.AUTH_REQUIRED, "Invalid or expired token")
        expires = None if self.expires_in is None else time.time() + self.expires_in
        return AuthGrant(user_id="dev@example.com", expires_at=expires)


@pytest.fixture
def backend() -> FakeBackend:
    backend = FakeBackend()
    backend.add_session("conv_1", items=[_user("msg_u1", "hello"), _user("msg_u2", "again")])
    return backend


@pytest.fixture
async def open_connection(backend: FakeBackend) -> AsyncIterator[tuple[AhpConnection, Client]]:
    client = Client()
    connection = AhpConnection(client.send, backend_factory=lambda _user_id: backend)
    yield connection, client
    await connection.close()


async def _initialize(connection: AhpConnection, client: Client, **params: Any) -> dict[str, Any]:
    response = await client.request(
        connection,
        "initialize",
        {"protocolVersions": ["1.0.0", "0.10.0"], "clientId": "vscode-1", **params},
    )
    assert "result" in response, response
    return response["result"]


async def test_initialize_lists_agents_and_reconnect_asks_for_a_fresh_start(
    open_connection: tuple[AhpConnection, Client],
) -> None:
    connection, client = open_connection

    result = await _initialize(connection, client)
    reconnect = await client.request(connection, "reconnect", {"lastSeenServerSeq": 1})

    assert result["protocolVersion"] == "1.0.0"
    root = result["snapshots"][0]
    assert root["resource"] == "ahp-root://"
    assert [agent["provider"] for agent in root["state"]["agents"]] == ["ag_coder"]
    assert reconnect["error"]["code"] == AhpErrorCode.NOT_FOUND
    # VS Code offers a folder picker for a remote host only with this.
    assert result["defaultDirectory"] == "file:///Users/dev"


async def test_unsupported_protocol_version_is_refused(
    open_connection: tuple[AhpConnection, Client],
) -> None:
    connection, client = open_connection

    response = await client.request(connection, "initialize", {"protocolVersions": ["0.1.0"]})

    assert response["error"]["code"] == AhpErrorCode.UNSUPPORTED_PROTOCOL_VERSION


async def test_open_session_send_message_and_stream_reply(
    open_connection: tuple[AhpConnection, Client], backend: FakeBackend
) -> None:
    connection, client = open_connection
    await _initialize(connection, client)

    listed = await client.request(connection, "listSessions")
    chat = await client.request(connection, "subscribe", {"channel": CHAT})
    await client.dispatch(
        connection,
        CHAT,
        {
            "type": "chat/turnStarted",
            "turnId": "turn_c1",
            "message": {"text": "Run the tests", "origin": {"kind": "user"}},
        },
    )
    await poll_until_async(lambda: backend.sent == [("conv_1", "Run the tests")])
    backend.publish(
        "conv_1", {"type": "response.output_item.done", "item": _user("msg_u3", "Run the tests")}
    )
    backend.publish(
        "conv_1",
        {"type": "response.output_text.delta", "message_id": "msg_a3", "delta": "All "},
    )
    backend.publish(
        "conv_1",
        {"type": "response.output_text.delta", "message_id": "msg_a3", "delta": "green."},
    )
    backend.publish("conv_1", {"type": "session.status", "status": "idle"})
    complete = await client.wait_for_action(CHAT, "chat/turnComplete")

    summaries = listed["result"]["items"]
    assert [(item["resource"], item["title"]) for item in summaries] == [
        (SESSION, "Fix the build")
    ]
    state = chat["result"]["snapshot"]["state"]
    assert [turn["id"] for turn in state["turns"]] == ["msg_u1", "msg_u2"]
    echo = client.actions(CHAT)[0]
    assert echo["action"]["type"] == "chat/turnStarted"
    assert echo["origin"] == {"clientId": "vscode-1", "clientSeq": 1}
    assert client.action_types(CHAT) == [
        "chat/turnStarted",
        "chat/responsePart",
        "chat/delta",
        "chat/turnComplete",
    ]
    assert complete["action"]["turnId"] == "turn_c1"
    assert complete["origin"] is None
    sequence = [envelope["serverSeq"] for envelope in client.actions()]
    assert sequence == sorted(sequence)
    assert len(set(sequence)) == len(sequence)


async def test_second_turn_while_running_is_rejected(
    open_connection: tuple[AhpConnection, Client], backend: FakeBackend
) -> None:
    connection, client = open_connection
    await _initialize(connection, client)
    await client.request(connection, "subscribe", {"channel": CHAT})
    first = {"type": "chat/turnStarted", "turnId": "t1", "message": {"text": "one"}}
    second = {"type": "chat/turnStarted", "turnId": "t2", "message": {"text": "two"}}

    await client.dispatch(connection, CHAT, first)
    await client.dispatch(connection, CHAT, second)
    await poll_until_async(lambda: len(client.actions(CHAT)) == 2)

    echoes = client.actions(CHAT)
    assert "rejectionReason" not in echoes[0]
    assert echoes[1]["rejectionReason"] == "A turn is already running"
    await poll_until_async(lambda: backend.sent == [("conv_1", "one")])


async def test_approval_answered_in_the_client_resolves_the_prompt(
    open_connection: tuple[AhpConnection, Client], backend: FakeBackend
) -> None:
    connection, client = open_connection
    prompt = {
        "type": "response.elicitation_request",
        "elicitation_id": "el_1",
        "params": {"message": "Run deploy.sh?", "policy_name": "shell"},
    }
    backend.add_session(
        "conv_2",
        status="waiting",
        items=[_user("msg_u1", "deploy")],
        pending_elicitations=[prompt],
    )
    await _initialize(connection, client)
    await client.request(connection, "subscribe", {"channel": "ahp-session:/conv_2"})
    chat = await client.request(connection, "subscribe", {"channel": "ahp-chat:/conv_2"})

    await client.dispatch(
        connection,
        "ahp-chat:/conv_2",
        {
            "type": "chat/toolCallConfirmed",
            "turnId": "msg_u1",
            "toolCallId": "elicitation:el_1",
            "approved": True,
            "confirmed": "user-action",
        },
    )
    await poll_until_async(lambda: backend.resolved == [("conv_2", "el_1", "accept")])

    active = chat["result"]["snapshot"]["state"]["activeTurn"]
    assert active["responseParts"][-1]["toolCall"]["status"] == "pending-confirmation"
    assert client.action_types("ahp-session:/conv_2") == [
        "session/inputNeededRemoved",
        "session/chatUpdated",
    ]


async def test_cancel_interrupts_the_session(
    open_connection: tuple[AhpConnection, Client], backend: FakeBackend
) -> None:
    connection, client = open_connection
    backend.add_session("conv_3", status="running", items=[_user("msg_u1", "long job")])
    await _initialize(connection, client)
    await client.request(connection, "subscribe", {"channel": "ahp-chat:/conv_3"})

    await client.dispatch(
        connection, "ahp-chat:/conv_3", {"type": "chat/turnCancelled", "turnId": "msg_u1"}
    )
    await poll_until_async(lambda: backend.interrupted == ["conv_3"])

    assert client.action_types("ahp-chat:/conv_3") == ["chat/turnCancelled"]
    assert "rejectionReason" not in client.actions("ahp-chat:/conv_3")[0]


async def test_create_session_keeps_the_client_uri(
    open_connection: tuple[AhpConnection, Client], backend: FakeBackend
) -> None:
    connection, client = open_connection
    uri = "ahp-session:/6f1c2b9e-0000-4000-8000-000000000001"
    await _initialize(connection, client)

    created = await client.request(
        connection,
        "createSession",
        {
            "channel": uri,
            "provider": "ag_coder",
            "workingDirectories": ["file:///Users/dev/My%20Project"],
        },
    )
    session = await client.request(connection, "subscribe", {"channel": uri})
    assert session["result"]["snapshot"]["state"]["lifecycle"] == "ready"
    # VS Code creates a session when its New Session view opens; nothing is
    # created in Omnigent until the first message.
    assert backend.created == []
    chat = uri.replace("ahp-session:", "ahp-chat:")
    await client.request(connection, "subscribe", {"channel": chat})
    await client.dispatch(
        connection,
        chat,
        {
            "type": "chat/turnStarted",
            "turnId": "turn_1",
            "message": {"text": "hello", "origin": {"kind": "user"}, "model": {"id": "opus"}},
        },
    )
    added = await client.wait_for(lambda frame: frame.get("method") == "root/sessionAdded")
    await poll_until_async(lambda: backend.sent == [("conv_new0", "hello")])
    listed = await client.request(connection, "listSessions")
    unknown = await client.request(
        connection,
        "createSession",
        {"channel": "ahp-session:/other", "provider": "ag_missing"},
    )

    assert created["result"] is None
    assert backend.created == [("ag_coder", {"ahp_session_uri": uri}, "/Users/dev/My Project")]
    # The picked model is applied before the first message, without a
    # "model changed" note in a brand new session.
    assert backend.model_changes == [("conv_new0", "opus")]
    assert backend.silent_model_changes == [True]
    assert added["params"]["summary"]["resource"] == uri
    # VS Code groups sessions by this folder; without it they show under "Unknown".
    folder = ["file:///Users/dev/My%20Project"]
    assert added["params"]["summary"]["workingDirectories"] == folder
    listed_item = next(item for item in listed["result"]["items"] if item["resource"] == uri)
    assert listed_item["workingDirectories"] == folder
    assert session["result"]["snapshot"]["state"]["workingDirectories"] == folder
    assert unknown["error"]["code"] == AhpErrorCode.PROVIDER_NOT_FOUND


async def test_session_stream_stops_when_the_chat_is_unsubscribed(
    open_connection: tuple[AhpConnection, Client], backend: FakeBackend
) -> None:
    connection, client = open_connection
    await _initialize(connection, client)
    await client.request(connection, "subscribe", {"channel": CHAT})
    await poll_until_async(lambda: backend.stream_count("conv_1") == 1)

    await connection.handle_text(
        '{"jsonrpc": "2.0", "method": "unsubscribe", "params": {"channel": "ahp-chat:/conv_1"}}'
    )

    await poll_until_async(lambda: backend.stream_count("conv_1") == 0)


async def test_an_expired_sign_in_stops_the_connection(backend: FakeBackend) -> None:
    client = Client()
    expired: list[bool] = []

    async def on_expired() -> None:
        expired.append(True)

    connection = AhpConnection(
        client.send,
        backend_factory=lambda _user_id: backend,
        authenticator=_Authenticator(expires_in=0.3),
        on_auth_expired=on_expired,
    )
    try:
        await _initialize(connection, client)
        await client.request(
            connection, "authenticate", {"resource": RESOURCE["resource"], "token": "good-token"}
        )
        await client.request(connection, "subscribe", {"channel": CHAT})
        await poll_until_async(lambda: backend.stream_count("conv_1") == 1)
        # The token is about to expire, so the client is asked for a new one at once.
        asked = await client.wait_for(lambda frame: frame.get("method") == "auth/required")
        await poll_until_async(lambda: expired == [True])
        refused = await client.request(connection, "listSessions")
    finally:
        await connection.close()

    assert asked["params"]["reason"] == "expired"
    assert refused["error"]["code"] == AhpErrorCode.AUTH_REQUIRED
    assert backend.stream_count("conv_1") == 0
    assert backend.closed


async def test_a_new_token_keeps_the_connection_signed_in(backend: FakeBackend) -> None:
    client = Client()
    expired: list[bool] = []
    authenticator = _Authenticator(expires_in=0.5)

    async def on_expired() -> None:
        expired.append(True)

    connection = AhpConnection(
        client.send,
        backend_factory=lambda _user_id: backend,
        authenticator=authenticator,
        on_auth_expired=on_expired,
    )
    try:
        await _initialize(connection, client)
        sign_in = {"resource": RESOURCE["resource"], "token": "good-token"}
        await client.request(connection, "authenticate", sign_in)
        authenticator.expires_in = 3600
        await client.wait_for(lambda frame: frame.get("method") == "auth/required")
        await client.request(connection, "authenticate", sign_in)
        await asyncio.sleep(0.8)
        listed = await client.request(connection, "listSessions")
    finally:
        await connection.close()

    assert expired == []
    assert "result" in listed


async def test_sessions_need_sign_in_when_an_authenticator_is_set(backend: FakeBackend) -> None:
    client = Client()
    authenticator = _Authenticator()
    users: list[str | None] = []

    def factory(user_id: str | None) -> FakeBackend:
        users.append(user_id)
        return backend

    connection = AhpConnection(client.send, backend_factory=factory, authenticator=authenticator)
    try:
        result = await _initialize(connection, client, initialSubscriptions=[CHAT])
        before = await client.request(connection, "listSessions")
        rejected = await client.request(
            connection, "authenticate", {"resource": RESOURCE["resource"], "token": "bad"}
        )
        accepted = await client.request(
            connection, "authenticate", {"resource": RESOURCE["resource"], "token": "good-token"}
        )
        changed = await client.wait_for_action("ahp-root://", "root/agentsChanged")
        after = await client.request(connection, "listSessions")
    finally:
        await connection.close()

    placeholder = result["snapshots"][0]["state"]["agents"]
    assert [agent["protectedResources"] for agent in placeholder] == [[RESOURCE]]
    assert len(result["snapshots"]) == 1
    assert before["error"]["code"] == AhpErrorCode.AUTH_REQUIRED
    assert before["error"]["data"] == {"resources": [RESOURCE]}
    assert rejected["error"]["code"] == AhpErrorCode.AUTH_REQUIRED
    assert accepted["result"] == {}
    assert [agent["provider"] for agent in changed["action"]["agents"]] == ["ag_coder"]
    assert len(after["result"]["items"]) == 1
    assert users == ["dev@example.com"]
    assert backend.closed


async def test_new_session_setup_and_folder_browsing(
    open_connection: tuple[AhpConnection, Client], backend: FakeBackend
) -> None:
    connection, client = open_connection
    await _initialize(connection, client)
    backend.denied.add("/Users/other")

    config = await client.request(
        connection,
        "resolveSessionConfig",
        {"channel": "ahp-root://", "provider": "ag_coder", "config": {"mode": "x"}},
    )
    completions = await client.request(
        connection,
        "sessionConfigCompletions",
        {"channel": "ahp-root://", "property": "branch", "query": "ma"},
    )
    home = await client.request(
        connection, "resourceList", {"channel": "ahp-root://", "uri": "file:///Users/dev"}
    )
    folder = await client.request(
        connection,
        "resourceResolve",
        {"channel": "ahp-root://", "uri": "file:///Users/dev/My%20Project"},
    )
    file = await client.request(
        connection,
        "resourceResolve",
        {"channel": "ahp-root://", "uri": "file:///Users/dev/notes.txt"},
    )
    missing = await client.request(
        connection, "resourceList", {"channel": "ahp-root://", "uri": "file:///nope"}
    )
    denied = await client.request(
        connection, "resourceList", {"channel": "ahp-root://", "uri": "file:///Users/other"}
    )
    remote = await client.request(
        connection,
        "resourceList",
        {"channel": "ahp-root://", "uri": "https://github.com/example/repo"},
    )

    # VS Code asks for session options before createSession and fails the
    # session when the host does not answer.
    assert config["result"] == {
        "schema": {"type": "object", "properties": {}},
        "values": {"mode": "x"},
    }
    assert completions["result"] == {"items": []}
    assert home["result"]["entries"] == [
        {"name": "My Project", "type": "directory"},
        {"name": "notes.txt", "type": "file"},
    ]
    assert folder["result"] == {"uri": "file:///Users/dev/My%20Project", "type": "directory"}
    assert file["result"] == {
        "uri": "file:///Users/dev/notes.txt",
        "type": "file",
        "size": 12,
        "mtime": "2026-01-01T00:00:00.000Z",
    }
    assert missing["error"]["code"] == AhpErrorCode.NOT_FOUND
    assert denied["error"]["code"] == AhpErrorCode.PERMISSION_DENIED
    assert remote["error"]["code"] == AhpErrorCode.NOT_FOUND


async def test_model_picker_switches_the_session_model(
    open_connection: tuple[AhpConnection, Client], backend: FakeBackend
) -> None:
    connection, client = open_connection
    result = await _initialize(connection, client)
    chat = await client.request(connection, "subscribe", {"channel": CHAT})

    for turn_id, model in (("turn_1", "opus"), ("turn_2", "opus")):
        await client.dispatch(
            connection,
            CHAT,
            {
                "type": "chat/turnStarted",
                "turnId": turn_id,
                "message": {"text": "hi", "origin": {"kind": "user"}, "model": {"id": model}},
            },
        )
        await poll_until_async(lambda turn_id=turn_id: len(backend.sent) == int(turn_id[-1]))
        backend.publish("conv_1", {"type": "session.status", "status": "idle"})
        await poll_until_async(
            lambda turn_id=turn_id: any(
                frame["action"]["type"] == "chat/turnComplete"
                and frame["action"]["turnId"] == turn_id
                for frame in client.actions(CHAT)
            )
        )

    agent = result["snapshots"][0]["state"]["agents"][0]
    assert [model["id"] for model in agent["models"]] == ["default", "opus"]
    # The picker starts at the session's current model.
    assert chat["result"]["snapshot"]["state"]["draft"]["model"] == {"id": "default"}
    # Switched once; the second message on the same model changes nothing.
    assert backend.model_changes == [("conv_1", "opus")]
    assert backend.silent_model_changes == [False]


async def test_title_changes_reach_the_chat_and_the_list(
    open_connection: tuple[AhpConnection, Client], backend: FakeBackend
) -> None:
    connection, client = open_connection
    await _initialize(connection, client)
    await client.request(connection, "subscribe", {"channel": SESSION})
    await client.request(connection, "subscribe", {"channel": CHAT})
    await poll_until_async(lambda: backend.stream_count("conv_1") == 1)

    backend.publish("conv_1", {"type": "session.title", "title": "Fix the flaky build"})
    await client.wait_for_action(SESSION, "session/titleChanged")
    listed = await client.wait_for(
        lambda frame: (
            frame.get("method") == "root/sessionSummaryChanged"
            and frame["params"]["changes"].get("title") == "Fix the flaky build"
        )
    )

    chat_updates = [
        frame["action"]
        for frame in client.actions(SESSION)
        if frame["action"]["type"] == "session/chatUpdated"
    ]
    # VS Code's chat header reads the chat summary's title, not the session's.
    assert {
        "type": "session/chatUpdated",
        "chat": CHAT,
        "changes": {"title": "Fix the flaky build"},
    } in chat_updates
    assert listed["params"]["session"] == SESSION


async def test_archive_and_read_state_reach_the_session(
    open_connection: tuple[AhpConnection, Client], backend: FakeBackend
) -> None:
    connection, client = open_connection
    await _initialize(connection, client)
    await client.request(connection, "listSessions")

    await client.dispatch(
        connection, SESSION, {"type": "session/isArchivedChanged", "isArchived": True}
    )
    await client.dispatch(connection, SESSION, {"type": "session/isReadChanged", "isRead": False})
    summary = await client.wait_for(
        lambda frame: frame.get("method") == "root/sessionSummaryChanged"
    )
    await poll_until_async(lambda: backend.read == [("conv_1", False)])

    assert backend.archived == [("conv_1", True)]
    assert summary["params"]["changes"]["status"] & SessionStatus.IS_ARCHIVED
    assert client.action_types(SESSION)[:2] == [
        "session/isArchivedChanged",
        "session/isReadChanged",
    ]


async def test_a_session_that_cannot_be_created_fails_its_first_turn(
    open_connection: tuple[AhpConnection, Client], backend: FakeBackend
) -> None:
    connection, client = open_connection
    uri = "ahp-session:/6f1c2b9e-0000-4000-8000-000000000002"
    chat = uri.replace("ahp-session:", "ahp-chat:")
    await _initialize(connection, client)
    backend.create_error = ValueError("Open a folder first")

    await client.request(connection, "createSession", {"channel": uri, "provider": "ag_coder"})
    await client.request(connection, "subscribe", {"channel": chat})
    await client.dispatch(
        connection,
        chat,
        {"type": "chat/turnStarted", "turnId": "turn_1", "message": {"text": "hi"}},
    )
    error = await client.wait_for_action(chat, "chat/error")

    assert error["action"]["turnId"] == "turn_1"
    assert error["action"]["part"]["error"]["message"] == "Open a folder first"
    assert backend.sent == []


async def test_read_change_updates_the_list_without_moving_the_session(
    open_connection: tuple[AhpConnection, Client], backend: FakeBackend
) -> None:
    connection, client = open_connection
    await _initialize(connection, client)
    await client.request(connection, "listSessions")

    await client.dispatch(connection, CHAT, {"type": "chat/isReadChanged", "isRead": False})
    summary = await client.wait_for(
        lambda frame: frame.get("method") == "root/sessionSummaryChanged"
    )

    assert not summary["params"]["changes"]["status"] & SessionStatus.IS_READ
    assert "modifiedAt" not in summary["params"]["changes"]
