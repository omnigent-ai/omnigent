# Guards: a native item retried after a 5xx that followed its save is stored once.
"""Crash-window grid: each native forwarder's item, retried after a lost response.

The server appends the item, then its response is replaced by a 503. The
forwarder re-posts the same harness record, rebuilt from scratch as a restarted
forwarder would re-read it, and the events route must keep exactly one copy.
Only the harness side and the failing response are faked: the item builders and
post functions are the forwarders' own, and the events route and store are real.
"""

from __future__ import annotations

import contextlib
import json
import sqlite3
from collections.abc import Awaitable, Callable
from pathlib import Path

import httpx
import pytest
from fastapi import FastAPI

from omnigent.harnesses.claude_native import forwarder as claude_forwarder
from omnigent.harnesses.cursor_native import forwarder as cursor_forwarder
from omnigent.harnesses.kiro_native import session_forwarder as kiro_forwarder
from omnigent.harnesses.opencode_native import forwarder as opencode_forwarder
from omnigent.harnesses.qwen_native import forwarder as qwen_forwarder
from tests.server.helpers import create_test_agent

PostAttempt = Callable[[httpx.AsyncClient, str, Path], Awaitable[None]]


class _SaveThenFailTransport(httpx.AsyncBaseTransport):
    """Forward to the real app, then replace the first item response with a 503.

    The server has already appended the item when the 503 is returned: this is
    the crash window a forwarder re-posts across.
    """

    def __init__(self, inner: httpx.AsyncBaseTransport) -> None:
        self._inner = inner
        self.faults_injected = 0

    async def handle_async_request(self, request: httpx.Request) -> httpx.Response:
        """Forward the request; lose the response of the first conversation-item POST."""
        response = await self._inner.handle_async_request(request)
        if self.faults_injected or not _is_item_post(request):
            return response
        await response.aread()
        self.faults_injected += 1
        return httpx.Response(503, json={"detail": "response lost"}, request=request)


def _is_item_post(request: httpx.Request) -> bool:
    """Whether *request* persists a transcript item or compaction boundary."""
    if request.method != "POST" or not request.url.path.endswith("/events"):
        return False
    return json.loads(request.content).get("type") in {
        "external_conversation_item",
        "compaction",
    }


async def _post_claude_compaction(
    client: httpx.AsyncClient, session_id: str, tmp_path: Path
) -> None:
    """Persist a claude compaction boundary whose id comes from pending-state recovery.

    The pending token is written as an old bridge would have it, without a
    boundary id, so the first attempt mints and saves one and every retry reuses it.
    """
    state_file = tmp_path / claude_forwarder._COMPACTION_STATE_FILE
    if not state_file.exists():
        pending = {"seq": 1, "claude_session_id": "claude-session-1"}
        state_file.write_text(json.dumps({"last_seq": 1, "pending": pending}))
    (tmp_path / "state.json").write_text(json.dumps({"claude_session_id": "claude-session-1"}))
    await claude_forwarder._persist_native_compaction_item(
        client,
        session_id=session_id,
        bridge_dir=tmp_path,
        summary_override="claude-compaction-marker",
        allow_snapshot_fallback=True,
        boundary_source_id=await claude_forwarder._boundary_source_id(tmp_path, 1),
    )


async def _post_cursor(client: httpx.AsyncClient, session_id: str, tmp_path: Path) -> None:
    """Build the cursor blob's item and post it."""
    blob = json.dumps(
        {
            "role": "user",
            "content": [{"type": "text", "text": "<user_query>\ncursor-marker\n</user_query>"}],
        }
    )
    item = cursor_forwarder._blob_to_item(1, "blob-cursor-1", blob, "cursor")
    assert item is not None
    await cursor_forwarder._post_conversation_item(client, session_id=session_id, item=item)


async def _post_qwen(client: httpx.AsyncClient, session_id: str, tmp_path: Path) -> None:
    """Build the qwen event's item and post it."""
    event = {
        "type": "assistant",
        "uuid": "qwen-uuid-1",
        "message": {"content": [{"type": "text", "text": "qwen-marker"}]},
    }
    item = qwen_forwarder._event_to_item(event, "qwen")
    assert item is not None
    await qwen_forwarder._post_conversation_item(client, session_id=session_id, item=item)


async def _post_kiro(client: httpx.AsyncClient, session_id: str, tmp_path: Path) -> None:
    """Parse the kiro transcript line and post its message."""
    line = json.dumps(
        {
            "kind": "Prompt",
            "data": {
                "message_id": "kiro-msg-1",
                "content": [{"kind": "text", "data": "kiro-marker"}],
            },
        }
    )
    message = kiro_forwarder.parse_kiro_jsonl_line(line)
    assert message is not None
    await kiro_forwarder._post_conversation_message(
        client, session_id=session_id, agent_name="kiro", message=message
    )


async def _post_opencode(client: httpx.AsyncClient, session_id: str, tmp_path: Path) -> None:
    """Mirror an opencode tool call, the item type a live turn posts most."""
    forwarder = opencode_forwarder.OpenCodeNativeForwarder(
        session_id=session_id,
        opencode_session_id="ses_1",
        opencode_client=None,  # type: ignore[arg-type]
        server_client=client,
    )
    turn = opencode_forwarder._SessionTurn(session_id="ses_1", conversation_id=session_id)
    await forwarder._post_tool_call(
        turn, "call_1", "opencode-marker", {"command": "ls"}, message_id="msg_1"
    )


_CASES: dict[str, PostAttempt] = {
    "claude-compaction": _post_claude_compaction,
    "cursor": _post_cursor,
    "qwen": _post_qwen,
    "kiro": _post_kiro,
    "opencode": _post_opencode,
}

_MARKERS = {
    "claude-compaction": "claude-compaction-marker",
    "cursor": "cursor-marker",
    "qwen": "qwen-marker",
    "kiro": "kiro-marker",
    "opencode": "opencode-marker",
}


@pytest.mark.parametrize("name", sorted(_CASES))
async def test_retried_native_item_is_stored_once(
    name: str, client: httpx.AsyncClient, app: FastAPI, tmp_path: Path
) -> None:
    """The item the server saved before a 5xx is not stored again on retry."""
    post = _CASES[name]
    agent = await create_test_agent(client, name=f"crash-{name}")
    created = await client.post("/v1/sessions", json={"agent_id": agent["id"]})
    assert created.status_code == 201, created.text
    session_id = created.json()["id"]
    transport = _SaveThenFailTransport(httpx.ASGITransport(app=app))
    async with httpx.AsyncClient(transport=transport, base_url="http://test") as native_client:
        # The first attempt saves the item and then fails; the retry re-posts it.
        with contextlib.suppress(httpx.HTTPStatusError):
            await post(native_client, session_id, tmp_path)
        await post(native_client, session_id, tmp_path)

    assert transport.faults_injected == 1
    items = (await client.get(f"/v1/sessions/{session_id}/items")).json()["data"]
    stored = [item for item in items if _MARKERS[name] in json.dumps(item)]
    assert len(stored) == 1, stored


async def test_cursor_identical_messages_in_two_chats_store_separately(
    client: httpx.AsyncClient, app: FastAPI, tmp_path: Path
) -> None:
    """Two cursor chats whose user turn has the same content keep both messages.

    Cursor blob ids are content hashes, so equal text in two chats gets the same
    blob id. The chat directory scopes the item id, so both turns are stored.
    """
    from omnigent.harnesses.cursor_native import forwarder as cursor_forwarder

    agent = await create_test_agent(client, name="crash-cursor-two-chats")
    created = await client.post("/v1/sessions", json={"agent_id": agent["id"]})
    assert created.status_code == 201, created.text
    session_id = created.json()["id"]
    blob = {
        "role": "user",
        "content": [{"type": "text", "text": "<user_query>\nyes\n</user_query>"}],
    }
    transport = httpx.ASGITransport(app=app)
    async with httpx.AsyncClient(transport=transport, base_url="http://test") as native:
        for chat_id in ("chat-a", "chat-b"):
            store = tmp_path / chat_id / "store.db"
            store.parent.mkdir(parents=True)
            con = sqlite3.connect(store)
            con.execute("CREATE TABLE blobs(id TEXT PRIMARY KEY, data BLOB)")
            con.execute(
                "INSERT INTO blobs(id, data) VALUES(?, ?)", ("same-blob", json.dumps(blob))
            )
            con.commit()
            con.close()
            (item,) = cursor_forwarder._read_new_items(store, 0, "cursor", chat_scoped=True)
            await cursor_forwarder._post_conversation_item(
                native, session_id=session_id, item=item
            )

    stored = (await client.get(f"/v1/sessions/{session_id}/items")).json()["data"]
    assert sum(item.get("type") == "message" for item in stored) == 2
