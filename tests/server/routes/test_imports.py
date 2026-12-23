"""Tests for importing normalized local harness sessions."""

from __future__ import annotations

import asyncio
import json
import logging
from pathlib import Path
from types import SimpleNamespace
from typing import Any

import httpx
import pytest
from fastapi import FastAPI, Request
from fastapi.responses import JSONResponse

from omnigent.db.utils import builtin_agent_id
from omnigent.entities import MessageData, NewConversationItem
from omnigent.errors import ErrorCode, OmnigentError
from omnigent.runtime.agent_cache import AgentCache
from omnigent.server.app import _ensure_default_agents
from omnigent.server.auth import LEVEL_EDIT, LEVEL_OWNER, UnifiedAuthProvider
from omnigent.server.host_registry import HostRegistry
from omnigent.server.routes.imports import (
    LocalImportRequest,
    _stream_local_sessions_from_host,
    create_imports_router,
)
from omnigent.server.seeded_agents import SEEDED_AGENTS_ENV
from omnigent.session_import.errors import ImportErrorCode, LocalImportError
from omnigent.stores.agent_store.sqlalchemy_store import SqlAlchemyAgentStore
from omnigent.stores.artifact_store.local import LocalArtifactStore
from omnigent.stores.conversation_store.sqlalchemy_store import SqlAlchemyConversationStore
from omnigent.stores.host_store import HostStore
from omnigent.stores.permission_store.sqlalchemy_store import SqlAlchemyPermissionStore


def _render_omnigent_errors(app: FastAPI) -> FastAPI:
    """Send ``OmnigentError`` as the server does, so status and body are what's asserted."""

    @app.exception_handler(OmnigentError)
    async def _handle(_request: Request, exc: OmnigentError) -> JSONResponse:
        return JSONResponse(
            status_code=exc.http_status,
            content={"error": {**exc.fields, "code": exc.code, "message": exc.message}},
        )

    return app


def _seed_claude_agent(db_uri: str) -> str:
    """Seed the built-in agent because focused app tests skip lifespan startup."""
    agent_id = builtin_agent_id("claude-native-ui")
    SqlAlchemyAgentStore(db_uri).create(
        agent_id,
        name="claude-native-ui",
        bundle_location="builtin://claude-native-ui",
    )
    return agent_id


@pytest.mark.parametrize(
    "owner,caller,expected_status",
    [
        ("alice@example.com", "alice@example.com", 201),
        ("alice@example.com", "bob@example.com", 403),
        (None, "alice@example.com", 404),
    ],
)
@pytest.mark.parametrize("wrapper", ["", "example-cli omni"], ids=["no-wrapper", "wrapper"])
async def test_import_checks_host_ownership_before_persisting(
    db_uri: str,
    owner: str | None,
    caller: str,
    expected_status: int,
    wrapper: str,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    if wrapper:
        monkeypatch.setenv("OMNIGENT_WRAPPER_COMMAND", wrapper)
    else:
        monkeypatch.delenv("OMNIGENT_WRAPPER_COMMAND", raising=False)
    _seed_claude_agent(db_uri)
    host_id = "0123456789abcdef0123456789abcdef"
    host_store = HostStore(db_uri)
    if owner is not None:
        host_store.upsert_on_connect(host_id, "laptop", owner)
    conversation_store = SqlAlchemyConversationStore(db_uri)
    app = FastAPI()
    app.include_router(
        create_imports_router(
            conversation_store,
            SqlAlchemyAgentStore(db_uri),
            host_store=host_store,
            auth_provider=UnifiedAuthProvider(source="header", local_single_user=False),
        ),
        prefix="/v1",
    )
    _render_omnigent_errors(app)
    async with httpx.AsyncClient(
        transport=httpx.ASGITransport(app=app), base_url="http://test"
    ) as import_client:
        response = await import_client.post(
            "/v1/imports",
            headers={"X-Forwarded-Email": caller},
            json={
                "source": "claude",
                "external_session_id": "owned-host-import",
                "workspace": "/workspace",
                "host_id": host_id,
                "items": [
                    {
                        "type": "message",
                        "response_id": "claude:turn-1",
                        "data": {
                            "role": "user",
                            "content": [{"type": "input_text", "text": "Hello"}],
                        },
                    }
                ],
            },
        )
    assert response.status_code == expected_status, response.text
    if expected_status == 404:
        # An unregistered host is refused with the connect hint, not a bare "host not found".
        assert response.json()["error"]["import_code"] == ImportErrorCode.HOST_NOT_CONNECTED
        # The hint names the CLI as this deployment spells it.
        assert f"Run `{wrapper or 'omnigent'} host --server" in response.json()["error"]["message"]
    conversation = conversation_store.find_conversation_by_external_session_id("owned-host-import")
    if expected_status == 201:
        assert conversation is not None
        assert conversation.host_id == host_id
    else:
        assert conversation is None


async def test_import_session_creates_normal_session_and_blocks_duplicate(
    client: httpx.AsyncClient,
    db_uri: str,
) -> None:
    """An import creates one native session and a retry is rejected."""
    agent_id = _seed_claude_agent(db_uri)
    payload = {
        "source": "claude",
        "external_session_id": "claude-session-1",
        "workspace": "/repo",
        "items": [
            {
                "type": "message",
                "response_id": "claude:turn-1",
                "data": {
                    "role": "user",
                    "content": [{"type": "input_text", "text": "inspect TODO.md"}],
                },
            },
            {
                "type": "message",
                "response_id": "claude:turn-1",
                "data": {
                    "role": "assistant",
                    "agent": "claude-native-ui",
                    "content": [{"type": "output_text", "text": "Done."}],
                },
            },
        ],
    }

    created = await client.post("/v1/imports", json=payload)
    repeated = await client.post("/v1/imports", json=payload)

    assert created.status_code == 201
    assert created.json()["status"] == "imported"
    assert repeated.status_code == 409
    assert created.json()["session_id"] in repeated.text
    assert "already exists" in repeated.text

    session_id = created.json()["session_id"]
    conversation = SqlAlchemyConversationStore(db_uri).get_conversation(session_id)
    assert conversation is not None
    assert conversation.agent_id == agent_id
    assert conversation.external_session_id == "claude-session-1"
    assert conversation.workspace == "/repo"
    assert conversation.title == "inspect TODO.md"
    assert conversation.labels["omnigent.wrapper"] == "claude-code-native-ui"
    items = await client.get(f"/v1/sessions/{session_id}/items")
    assert items.status_code == 200
    assert [item["type"] for item in items.json()["data"]] == ["message", "message"]


async def test_import_takes_the_browser_tools_mode_from_the_request_header(
    client: httpx.AsyncClient,
    db_uri: str,
) -> None:
    """An import from a desktop app is labeled like a create from it."""
    _seed_claude_agent(db_uri)
    user_message = {
        "type": "message",
        "response_id": "claude:turn-1",
        "data": {"role": "user", "content": [{"type": "input_text", "text": "hi"}]},
    }
    store = SqlAlchemyConversationStore(db_uri)
    for external_id, header, expected in [
        ("browser-on", "on", "on"),
        ("browser-trusted", "trusted", "trusted"),
        ("browser-none", None, None),
    ]:
        response = await client.post(
            "/v1/imports",
            json={"source": "claude", "external_session_id": external_id, "items": [user_message]},
            headers={} if header is None else {"X-Omnigent-Browser-Agent-Tools": header},
        )
        assert response.status_code == 201, response.text
        conversation = store.get_conversation(response.json()["session_id"])
        assert conversation is not None
        assert conversation.labels.get("omnigent.browser_agent_tools") == expected


async def test_import_dedupes_against_native_session(
    client: httpx.AsyncClient,
    db_uri: str,
) -> None:
    """Importing a session already run natively dedupes against the native row.

    A native run records the harness session id on the metadata column but
    carries no import-provenance labels. Dedup keys off that shared column, so
    re-importing the same transcript must find the native session, not spawn a
    duplicate.
    """
    agent_id = _seed_claude_agent(db_uri)
    store = SqlAlchemyConversationStore(db_uri)
    native = store.create_conversation(agent_id=agent_id, title="closing tickets")
    store.set_external_session_id(native.id, "9d74df82-native")

    resp = await client.post(
        "/v1/imports",
        json={
            "source": "claude",
            "external_session_id": "9d74df82-native",
            "items": [
                {
                    "type": "message",
                    "response_id": "claude:turn-1",
                    "data": {
                        "role": "user",
                        "content": [{"type": "input_text", "text": "hi"}],
                    },
                }
            ],
        },
    )

    assert resp.status_code == 409
    assert native.id in resp.text
    # Still exactly one row for the id: no duplicate was created.
    found = store.find_conversation_by_external_session_id("9d74df82-native")
    assert found is not None
    assert found.id == native.id


async def test_import_binds_session_to_supplied_host(
    client: httpx.AsyncClient,
    db_uri: str,
) -> None:
    """A CLI ``host_id`` binds the imported session to the origin machine.

    The transcript's workspace lives on that host, so resume defaults there.
    ``_persist_import`` binds only alongside a workspace (the check constraint).
    """
    _seed_claude_agent(db_uri)
    payload = {
        "source": "claude",
        "external_session_id": "claude-host-1",
        "workspace": "/repo",
        "host_id": "a1b2c3d4e5f67890abcdef1234567890",
        "items": [
            {
                "type": "message",
                "response_id": "claude:turn-1",
                "data": {
                    "role": "user",
                    "content": [{"type": "input_text", "text": "bind me"}],
                },
            }
        ],
    }

    created = await client.post("/v1/imports", json=payload)
    assert created.status_code == 201

    conversation = SqlAlchemyConversationStore(db_uri).get_conversation(
        created.json()["session_id"]
    )
    assert conversation is not None
    assert conversation.host_id == "a1b2c3d4e5f67890abcdef1234567890"
    assert conversation.workspace == "/repo"


async def test_import_host_id_without_workspace_stays_unbound(
    client: httpx.AsyncClient,
    db_uri: str,
) -> None:
    """No workspace means no host bind (the check constraint forbids it)."""
    _seed_claude_agent(db_uri)
    payload = {
        "source": "claude",
        "external_session_id": "claude-host-2",
        "host_id": "a1b2c3d4e5f67890abcdef1234567890",
        "items": [
            {
                "type": "message",
                "response_id": "claude:turn-1",
                "data": {
                    "role": "user",
                    "content": [{"type": "input_text", "text": "no workspace"}],
                },
            }
        ],
    }

    created = await client.post("/v1/imports", json=payload)
    assert created.status_code == 201

    conversation = SqlAlchemyConversationStore(db_uri).get_conversation(
        created.json()["session_id"]
    )
    assert conversation is not None
    assert conversation.host_id is None


async def test_import_session_uses_native_title_when_supplied(
    client: httpx.AsyncClient,
    db_uri: str,
) -> None:
    """A supplied harness title becomes the conversation title over the first message."""
    _seed_claude_agent(db_uri)
    payload = {
        "source": "claude",
        "external_session_id": "claude-titled-1",
        "title": "My renamed thread",
        "items": [
            {
                "type": "message",
                "response_id": "claude:turn-1",
                "data": {
                    "role": "user",
                    "content": [{"type": "input_text", "text": "inspect TODO.md"}],
                },
            }
        ],
    }

    created = await client.post("/v1/imports", json=payload)

    assert created.status_code == 201
    conversation = SqlAlchemyConversationStore(db_uri).get_conversation(
        created.json()["session_id"]
    )
    assert conversation is not None
    assert conversation.title == "My renamed thread"


async def test_concurrent_identical_imports_return_one_session(
    client: httpx.AsyncClient,
    db_uri: str,
) -> None:
    """Concurrent retries serialize on source identity and one is rejected."""
    _seed_claude_agent(db_uri)
    payload = {
        "source": "claude",
        "external_session_id": "claude-concurrent-1",
        "items": [
            {
                "type": "message",
                "response_id": "claude:turn-1",
                "data": {
                    "role": "user",
                    "content": [{"type": "input_text", "text": "hello"}],
                },
            }
        ],
    }

    first, second = await asyncio.gather(
        client.post("/v1/imports", json=payload),
        client.post("/v1/imports", json=payload),
    )

    assert {first.status_code, second.status_code} == {201, 409}
    imported = SqlAlchemyConversationStore(db_uri).find_conversation_by_external_session_id(
        "claude-concurrent-1"
    )
    assert imported is not None


@pytest.mark.parametrize("replacement", ["unbound", "managed", "native", "interrupted"])
async def test_force_import_replaces_existing_session(
    client: httpx.AsyncClient,
    db_uri: str,
    replacement: str,
    monkeypatch,
) -> None:
    """A forced retry replaces the transcript while retaining its stable id."""
    _seed_claude_agent(db_uri)
    payload: dict[str, Any] = {
        "source": "claude",
        "external_session_id": "claude-force-1",
        "workspace": "/repo/old",
        "items": [
            {
                "type": "message",
                "response_id": "claude:old",
                "data": {
                    "role": "user",
                    "content": [{"type": "input_text", "text": "old prompt"}],
                },
            }
        ],
    }
    host_id = "0123456789abcdef0123456789abcdef"
    hosts = HostStore(db_uri)
    managed_host = replacement != "unbound"
    if managed_host:
        from omnigent.db.utils import now_epoch

        hosts.register_managed_host(
            host_id=host_id,
            name="import-sandbox",
            user_id="local",
            token="import-token",
            provider="modal",
            sandbox_id="import-sandbox",
            token_expires_at=now_epoch() + 3600,
        )
        payload["host_id"] = host_id
    created = await client.post("/v1/imports", json=payload)
    assert created.status_code == 201, created.text
    store = SqlAlchemyConversationStore(db_uri)
    original_id = created.json()["session_id"]
    native_id = None
    if replacement == "native":
        native = store.fork_conversation(original_id, continue_source=True)
        native_id = native.id
        store.set_external_session_id(native.id, payload["external_session_id"])
        await store.delete_conversation(original_id)
    elif replacement == "interrupted":
        await store.delete_conversation(original_id, preserve_host_binding=host_id)

    original_delete = SqlAlchemyConversationStore.delete_conversation

    async def observe_replacement(self, session_id, **kwargs):
        deleted = await original_delete(self, session_id, **kwargs)
        if kwargs.get("preserve_host_binding") is not None:
            assert hosts.delete_host(host_id, keep_if_bound=True) is None
            assert hosts.resolve_launch_token(host_id, "import-token") is not None
        return deleted

    monkeypatch.setattr(SqlAlchemyConversationStore, "delete_conversation", observe_replacement)
    payload["force"] = True
    payload["workspace"] = "/repo/new"
    payload["items"] = [
        {
            "type": "message",
            "response_id": "claude:new",
            "data": {
                "role": "user",
                "content": [{"type": "input_text", "text": "new prompt"}],
            },
        }
    ]

    replaced = await client.post("/v1/imports", json=payload)

    assert created.status_code == 201
    assert replaced.status_code == 201
    assert replaced.json()["session_id"] == created.json()["session_id"]
    if native_id is not None:
        assert store.get_conversation(native_id) is None
    conversation = SqlAlchemyConversationStore(db_uri).get_conversation(
        replaced.json()["session_id"]
    )
    assert conversation is not None
    assert conversation.workspace == "/repo/new"
    assert conversation.title == "new prompt"
    if managed_host:
        assert conversation.host_id == host_id
        assert hosts.resolve_launch_token(host_id, "import-token") is not None
    items = await client.get(f"/v1/sessions/{conversation.id}/items")
    assert items.status_code == 200
    assert [item["content"][0]["text"] for item in items.json()["data"]] == ["new prompt"]


async def test_failed_delete_of_replaced_session_leaves_the_import_matched(
    client: httpx.AsyncClient,
    db_uri: str,
    monkeypatch,
) -> None:
    """Later imports match the import, not an older session whose replacing delete failed."""
    import omnigent.stores.conversation_store.sqlalchemy_store as store_mod

    # created_at is whole seconds; pin it so the native run is strictly the older match.
    clock = {"now": 1000}
    monkeypatch.setattr(store_mod, "now_epoch", lambda: clock["now"])
    _seed_claude_agent(db_uri)
    payload: dict[str, Any] = {
        "source": "claude",
        "external_session_id": "claude-force-failed-delete",
        "items": [
            {
                "type": "message",
                "response_id": "claude:old",
                "data": {
                    "role": "user",
                    "content": [{"type": "input_text", "text": "old prompt"}],
                },
            }
        ],
    }
    created = await client.post("/v1/imports", json=payload)
    assert created.status_code == 201, created.text
    import_id = created.json()["session_id"]
    store = SqlAlchemyConversationStore(db_uri)
    # A native run holds the source session's id, and is older than the forced import.
    clock["now"] = 2000
    native = store.fork_conversation(import_id, continue_source=True)
    store.set_external_session_id(native.id, payload["external_session_id"])
    await store.delete_conversation(import_id)

    original_delete = SqlAlchemyConversationStore.delete_conversation

    async def fail_deleting_native(self, session_id, **kwargs):
        if session_id == native.id:
            raise RuntimeError("database unavailable")
        return await original_delete(self, session_id, **kwargs)

    monkeypatch.setattr(SqlAlchemyConversationStore, "delete_conversation", fail_deleting_native)
    payload["force"] = True
    clock["now"] = 3000

    # The storage failure is classified as an internal error, not propagated.
    failed = await client.post("/v1/imports", json=payload)
    assert failed.status_code == 500, failed.text
    assert failed.json()["error"]["import_code"] == ImportErrorCode.INTERNAL
    assert store.get_conversation(native.id) is not None

    payload["force"] = False
    repeated = await client.post("/v1/imports", json=payload)
    assert repeated.status_code == 409
    assert import_id in repeated.text
    assert native.id not in repeated.text

    # Replaces the import in place instead of colliding with it while replacing the native run.
    payload["force"] = True
    reimported = await client.post("/v1/imports", json=payload)
    assert reimported.status_code == 201, reimported.text
    assert reimported.json()["session_id"] == import_id


@pytest.mark.parametrize("host_owner,expected_status", [(None, 404), ("bob@example.com", 403)])
async def test_rejected_force_import_preserves_existing_session(
    db_uri: str, host_owner: str | None, expected_status: int
) -> None:
    _seed_claude_agent(db_uri)
    caller = "alice@example.com"
    host_id = "0123456789abcdef0123456789abcdef"
    host_store = HostStore(db_uri)
    if host_owner is not None:
        host_store.upsert_on_connect(host_id, "laptop", host_owner)
    conversation_store = SqlAlchemyConversationStore(db_uri)
    permission_store = SqlAlchemyPermissionStore(db_uri)
    app = FastAPI()
    app.include_router(
        create_imports_router(
            conversation_store,
            SqlAlchemyAgentStore(db_uri),
            host_store=host_store,
            permission_store=permission_store,
            auth_provider=UnifiedAuthProvider(source="header", local_single_user=False),
        ),
        prefix="/v1",
    )
    _render_omnigent_errors(app)
    payload = {
        "source": "claude",
        "external_session_id": "claude-force-rejected",
        "workspace": "/repo/old",
        "items": [
            {
                "type": "message",
                "response_id": "claude:old",
                "data": {
                    "role": "user",
                    "content": [{"type": "input_text", "text": "original prompt"}],
                },
            }
        ],
    }
    async with httpx.AsyncClient(
        transport=httpx.ASGITransport(app=app),
        base_url="http://test",
        headers={"X-Forwarded-Email": caller},
    ) as import_client:
        created = await import_client.post("/v1/imports", json=payload)
        assert created.status_code == 201, created.text
        session_id = created.json()["session_id"]
        original = conversation_store.get_conversation(session_id)
        original_items = conversation_store.list_items(session_id).data
        assert original is not None
        assert len(original_items) == 1

        rejected = await import_client.post(
            "/v1/imports",
            json={**payload, "force": True, "host_id": host_id, "workspace": "/repo/new"},
        )

    assert rejected.status_code == expected_status, rejected.text
    assert conversation_store.get_conversation(session_id) == original
    assert conversation_store.list_items(session_id).data == original_items
    assert permission_store.get_permission_level(caller, session_id) == LEVEL_OWNER


async def test_import_into_a_native_agent_the_allowlist_trims(
    client: httpx.AsyncClient,
    db_uri: str,
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A fresh database trimmed to Claude still imports Codex transcripts."""
    monkeypatch.setenv(SEEDED_AGENTS_ENV, "claude-native-ui")
    artifact_store = LocalArtifactStore(str(tmp_path / "seed-artifacts"))
    suppressed = _ensure_default_agents(
        SqlAlchemyAgentStore(db_uri),
        artifact_store,
        AgentCache(artifact_store=artifact_store, cache_dir=tmp_path / "seed-cache"),
    )
    assert "codex-native-ui" in suppressed

    response = await client.post(
        "/v1/imports",
        json={
            "source": "codex",
            "external_session_id": "trimmed-codex-session",
            "items": [
                {
                    "type": "message",
                    "response_id": "codex:turn-1",
                    "data": {
                        "role": "user",
                        "content": [{"type": "input_text", "text": "Hello"}],
                    },
                }
            ],
        },
    )

    assert response.status_code == 201, response.text


async def test_import_session_rejects_empty_history(client: httpx.AsyncClient) -> None:
    """An empty parser result cannot create a permanently claimed session."""
    response = await client.post(
        "/v1/imports",
        json={
            "source": "codex",
            "external_session_id": "empty-codex-session",
            "items": [],
        },
    )

    assert response.status_code == 422


def test_imported_session_ref_allows_null_title() -> None:
    """A batch session with no synthesizable title must not fail the response.

    ``title_from_items`` returns None when there is no first user message to
    derive a title from; the /imports/local batch builds one ImportedSessionRef
    per new session, so a None title must validate instead of 500-ing the run.
    """
    from omnigent.server.routes.imports import ImportedSessionRef

    assert ImportedSessionRef(session_id="conv_x").title is None
    assert ImportedSessionRef(session_id="conv_y", title=None).title is None


def test_exact_local_import_requires_one_harness_and_trims_id() -> None:
    """An exact id is normalized and cannot be paired with the all selector."""
    request = LocalImportRequest(host_id="h1", source="claude", session_id="  exact-id  ")
    assert request.session_id == "exact-id"

    with pytest.raises(ValueError, match="requires a specific harness"):
        LocalImportRequest(host_id="h1", source="all", session_id="exact-id")

    with pytest.raises(ValueError, match="requires an exact session_id"):
        LocalImportRequest(host_id="h1", source="claude", force=True)


async def test_stream_local_sessions_yields_each_then_stops_on_done() -> None:
    """The streaming consumer yields one session per frame, then cleans up on done.

    Fakes the tunnel by having ``send_text`` push session frames + a terminal
    ``done`` onto the per-request queue the generator just registered.
    """
    conn = SimpleNamespace(host_id="h1", pending_import_local={})
    canned = [
        {
            "external_session_id": "c1",
            "workspace": None,
            "items": [],
            "title": "one",
            "source": "claude",
            "total": 2,
        },
        {
            "external_session_id": "c2",
            "workspace": None,
            "items": [],
            "title": None,
            "source": "codex",
            "total": 2,
        },
    ]

    class _Reg:
        def send_text(self, host_conn: object, frame: str) -> None:
            from omnigent.host.frames import HostImportLocalFrame, decode_host_frame

            decoded = decode_host_frame(frame)
            assert isinstance(decoded, HostImportLocalFrame)
            assert decoded.allow_session_chunks is True
            (queue,) = conn.pending_import_local.values()
            for session in canned:
                queue.put_nowait(("session", session))
            queue.put_nowait(("done", {"status": "ok", "error": None}))

    got = [
        session
        async for session in _stream_local_sessions_from_host(
            host_registry=_Reg(),  # type: ignore[arg-type]
            host_conn=conn,  # type: ignore[arg-type]
            source="all",
            limit=5,
        )
    ]

    assert [s["external_session_id"] for s in got] == ["c1", "c2"]
    # The per-request queue is removed once the stream ends.
    assert conn.pending_import_local == {}


async def test_stream_local_sessions_treats_chunk_progress_as_liveness() -> None:
    """Chunk heartbeats reset the wait without yielding malformed sessions."""
    conn = SimpleNamespace(host_id="h1", pending_import_local={})

    class _Reg:
        def send_text(self, host_conn: object, frame: str) -> None:
            (queue,) = conn.pending_import_local.values()
            queue.put_nowait(("progress", {}))
            queue.put_nowait(("done", {"status": "ok", "error": None}))

    got = [
        session
        async for session in _stream_local_sessions_from_host(
            host_registry=_Reg(),  # type: ignore[arg-type]
            host_conn=conn,  # type: ignore[arg-type]
            source="claude",
            limit=1,
        )
    ]

    assert got == []
    assert conn.pending_import_local == {}


async def test_stream_local_sessions_sends_exact_session_id() -> None:
    """The server carries an exact id through the host tunnel request."""
    from omnigent.host.frames import HostImportLocalByIdFrame, decode_host_frame

    conn = SimpleNamespace(host_id="h1", pending_import_local={})
    sent: list[HostImportLocalByIdFrame] = []

    class _Reg:
        def send_text(self, host_conn: object, frame: str) -> None:
            decoded = decode_host_frame(frame)
            assert isinstance(decoded, HostImportLocalByIdFrame)
            sent.append(decoded)
            (queue,) = conn.pending_import_local.values()
            queue.put_nowait(("done", {"status": "ok", "error": None}))

    got = [
        session
        async for session in _stream_local_sessions_from_host(
            host_registry=_Reg(),  # type: ignore[arg-type]
            host_conn=conn,  # type: ignore[arg-type]
            source="codex",
            limit=10,
            session_id="session-exact",
        )
    ]

    assert got == []
    assert sent[0].source == "codex"
    assert sent[0].session_id == "session-exact"
    assert sent[0].allow_session_chunks is True


async def test_stream_local_sessions_surfaces_host_failed_count() -> None:
    """The done frame's host-side unreadable count is exposed via ``stats``.

    Sessions the host enumerated but could not read send no session frame, only
    a count on the done frame; the consumer must surface it so the route folds
    it into ``failed`` instead of the batch silently under-reporting.
    """
    conn = SimpleNamespace(host_id="h1", pending_import_local={})

    class _Reg:
        def send_text(self, host_conn: object, frame: str) -> None:
            (queue,) = conn.pending_import_local.values()
            queue.put_nowait(("done", {"status": "ok", "error": None, "failed": 3}))

    stats: dict[str, int] = {}
    got = [
        session
        async for session in _stream_local_sessions_from_host(
            host_registry=_Reg(),  # type: ignore[arg-type]
            host_conn=conn,  # type: ignore[arg-type]
            source="all",
            limit=5,
            stats=stats,
        )
    ]

    assert got == []
    assert stats["host_failed"] == 3
    assert conn.pending_import_local == {}


@pytest.mark.parametrize(
    "done, expected_message",
    [
        # Unclassified text (a legacy host's str(exc)) can name local paths: not shown.
        (
            {"status": "failed", "error": "host blew up at /home/x/.codex"},
            "The machine couldn't read its local sessions.",
        ),
    ],
)
async def test_stream_local_sessions_raises_on_failed_done(
    done: dict[str, object], expected_message: str
) -> None:
    """A ``done`` frame with status='failed' ends the import instead of hanging."""
    conn = SimpleNamespace(host_id="h1", pending_import_local={})

    class _Reg:
        def send_text(self, host_conn: object, frame: str) -> None:
            (queue,) = conn.pending_import_local.values()
            queue.put_nowait(("done", done))

    with pytest.raises(LocalImportError) as raised:
        _ = [
            session
            async for session in _stream_local_sessions_from_host(
                host_registry=_Reg(),  # type: ignore[arg-type]
                host_conn=conn,  # type: ignore[arg-type]
                source="claude",
                limit=5,
            )
        ]
    assert raised.value.message == expected_message
    assert raised.value.import_code == ImportErrorCode.HOST_READ_FAILED
    assert conn.pending_import_local == {}


async def test_local_import_binds_session_to_importing_host(
    db_uri: str,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A host-mediated batch import binds each read session to that host.

    The transcript (and its recorded workspace) live on the importing host, so
    that host is the natural place to resume. A session whose transcript had no
    cwd stays unbound: the workspace-required check constraint forbids a host
    without one.
    """
    from fastapi import FastAPI

    from omnigent.server.routes import imports as imports_module

    _seed_claude_agent(db_uri)
    conversation_store = SqlAlchemyConversationStore(db_uri)

    async def _fake_stream(**_kwargs: object):
        yield {
            "external_session_id": "claude-with-cwd",
            "workspace": "/repo/on/host",
            "items": [
                {
                    "type": "message",
                    "response_id": "claude:turn-1",
                    "data": {
                        "role": "user",
                        "content": [{"type": "input_text", "text": "inspect TODO.md"}],
                    },
                }
            ],
            "title": "Bound thread",
            "source": "claude",
        }
        yield {
            "external_session_id": "claude-no-cwd",
            "workspace": None,
            "items": [
                {
                    "type": "message",
                    "response_id": "claude:turn-1",
                    "data": {
                        "role": "user",
                        "content": [{"type": "input_text", "text": "no workspace here"}],
                    },
                }
            ],
            "title": "Unbound thread",
            "source": "claude",
        }

    monkeypatch.setattr(imports_module, "_stream_local_sessions_from_host", _fake_stream)

    host_conn = SimpleNamespace(
        host_id="host_0123456789abcdef0123456789abcdef", pending_import_local={}
    )
    host_registry = SimpleNamespace(get=lambda host_id: host_conn)
    host_store = SimpleNamespace(get_host=lambda host_id: SimpleNamespace(user_id=None))

    app = FastAPI()
    app.include_router(
        imports_module.create_imports_router(
            conversation_store,
            SqlAlchemyAgentStore(db_uri),
            host_registry=host_registry,  # type: ignore[arg-type]
            host_store=host_store,  # type: ignore[arg-type]
        ),
        prefix="/v1",
    )

    transport = httpx.ASGITransport(app=app)
    async with httpx.AsyncClient(transport=transport, base_url="http://test") as c:
        resp = await c.post(
            "/v1/imports/local",
            json={
                "host_id": "host_0123456789abcdef0123456789abcdef",
                "source": "claude",
                "limit": 5,
            },
        )

    assert resp.status_code == 200
    body = resp.json()
    assert body["imported"] == 2
    by_title = {ref["title"]: ref["session_id"] for ref in body["sessions"]}

    bound = conversation_store.get_conversation(by_title["Bound thread"])
    assert bound is not None
    # The store canonicalizes host_id to bare 32-hex (the "host_" prefix is
    # stripped on read), matching every other host-bound conversation.
    assert bound.host_id == "0123456789abcdef0123456789abcdef"
    assert bound.workspace == "/repo/on/host"

    unbound = conversation_store.get_conversation(by_title["Unbound thread"])
    assert unbound is not None
    assert unbound.host_id is None
    assert unbound.workspace is None


async def test_local_import_stream_emits_ndjson_session_then_done(
    db_uri: str,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """The streaming endpoint emits one ``session`` line per import, then ``done``.

    Same import as the buffered ``/imports/local`` but wire-framed as NDJSON so
    the caller can list sessions as they land.
    """
    from fastapi import FastAPI

    from omnigent.server.routes import imports as imports_module

    _seed_claude_agent(db_uri)
    conversation_store = SqlAlchemyConversationStore(db_uri)

    async def _fake_stream(**_kwargs: object):
        for i in (1, 2):
            yield {
                "external_session_id": f"claude-stream-{i}",
                "workspace": "/repo/on/host",
                "items": [
                    {
                        "type": "message",
                        "response_id": "claude:turn-1",
                        "data": {
                            "role": "user",
                            "content": [{"type": "input_text", "text": f"thread {i}"}],
                        },
                    }
                ],
                "title": f"Streamed {i}",
                "source": "claude",
            }

    monkeypatch.setattr(imports_module, "_stream_local_sessions_from_host", _fake_stream)

    host_conn = SimpleNamespace(
        host_id="host_0123456789abcdef0123456789abcdef", pending_import_local={}
    )
    host_registry = SimpleNamespace(get=lambda host_id: host_conn)
    host_store = SimpleNamespace(get_host=lambda host_id: SimpleNamespace(user_id=None))

    app = FastAPI()
    app.include_router(
        imports_module.create_imports_router(
            conversation_store,
            SqlAlchemyAgentStore(db_uri),
            host_registry=host_registry,  # type: ignore[arg-type]
            host_store=host_store,  # type: ignore[arg-type]
        ),
        prefix="/v1",
    )

    transport = httpx.ASGITransport(app=app)
    async with httpx.AsyncClient(transport=transport, base_url="http://test") as c:
        resp = await c.post(
            "/v1/imports/local/stream",
            json={
                "host_id": "host_0123456789abcdef0123456789abcdef",
                "source": "claude",
                "limit": 5,
            },
        )

    assert resp.status_code == 200
    assert resp.headers["content-type"].startswith("application/x-ndjson")
    events = [json.loads(line) for line in resp.text.splitlines() if line.strip()]
    session_events = [e for e in events if e["event"] == "session"]
    assert [e["title"] for e in session_events] == ["Streamed 1", "Streamed 2"]
    # The terminal line carries the tally, the (here empty) failure and skipped lists,
    # and whether the batch finished; the host reported no total, so it is null.
    assert events[-1] == {
        "event": "done",
        "imported": 2,
        "already_imported": 0,
        "failed": 0,
        "failures": [],
        "skipped": 0,
        "skipped_sessions": [],
        "total": None,
        "complete": True,
    }
    # Each streamed session was actually persisted.
    for e in session_events:
        assert conversation_store.get_conversation(e["session_id"]) is not None


async def test_local_import_stream_reports_failure_reasons(
    db_uri: str,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Failed sessions surface a per-session reason, not just a count.

    Covers both failure origins: a session the server can't normalize (malformed
    frame, or more items than the import cap) and one the host couldn't read
    (reported on the done frame). Each gets a ``failed`` line, the tally counts
    them, and ``done.failures`` lists reasons.
    """
    from omnigent.server.routes import imports as imports_module

    _seed_claude_agent(db_uri)
    monkeypatch.setattr(imports_module, "MAX_IMPORT_ITEMS", 1)

    async def _fake_stream(**kwargs: object):
        stats = kwargs.get("stats")
        yield {
            "external_session_id": "ok-1",
            "workspace": None,
            "items": [
                {
                    "type": "message",
                    "response_id": "claude:1",
                    "data": {"role": "user", "content": [{"type": "input_text", "text": "hi"}]},
                }
            ],
            "title": "Good one",
            "source": "claude",
        }
        # Malformed: items is not a list → server-side failure with a reason.
        yield {
            "external_session_id": "bad-1",
            "workspace": None,
            "items": "not-a-list",
            "title": None,
            "source": "claude",
        }
        # Over the item cap, as a Codex thread with no compaction to trim to arrives.
        message = {
            "type": "message",
            "response_id": "codex:1",
            "data": {"role": "user", "content": [{"type": "input_text", "text": "hi"}]},
        }
        yield {
            "external_session_id": "too-big-1",
            "workspace": None,
            "items": [message, message],
            "title": "Too big",
            "source": "codex",
        }
        # A session the host enumerated but couldn't read (no frame, only a
        # reason on the terminal done frame).
        if isinstance(stats, dict):
            stats["host_failed"] = 1
            stats["host_failures"] = [
                {
                    "external_session_id": "unreadable-1",
                    "source": "codex",
                    "reason": "No visible messages to import.",
                }
            ]

    monkeypatch.setattr(imports_module, "_stream_local_sessions_from_host", _fake_stream)

    host_conn = SimpleNamespace(
        host_id="host_0123456789abcdef0123456789abcdef", pending_import_local={}
    )
    app = FastAPI()
    app.include_router(
        imports_module.create_imports_router(
            SqlAlchemyConversationStore(db_uri),
            SqlAlchemyAgentStore(db_uri),
            host_registry=SimpleNamespace(get=lambda _host_id: host_conn),  # type: ignore[arg-type]
            host_store=SimpleNamespace(  # type: ignore[arg-type]
                get_host=lambda _host_id: SimpleNamespace(user_id=None)
            ),
        ),
        prefix="/v1",
    )

    transport = httpx.ASGITransport(app=app)
    async with httpx.AsyncClient(transport=transport, base_url="http://test") as c:
        resp = await c.post(
            "/v1/imports/local/stream",
            json={
                "host_id": "host_0123456789abcdef0123456789abcdef",
                "source": "all",
                "limit": 5,
            },
        )

    assert resp.status_code == 200
    events = [json.loads(line) for line in resp.text.splitlines() if line.strip()]
    assert [e["title"] for e in events if e["event"] == "session"] == ["Good one"]
    failed = [e for e in events if e["event"] == "failed"]
    assert {f["reason"] for f in failed} == {
        "This session's transcript was malformed or too large to import.",
        "No visible messages to import.",
    }
    # The host-read failure keeps its source-session identity through the wire.
    assert {(f["external_session_id"], f["source"]) for f in failed} == {
        ("bad-1", "claude"),
        ("too-big-1", "codex"),
        ("unreadable-1", "codex"),
    }
    done = events[-1]
    assert done["event"] == "done"
    assert (done["imported"], done["failed"]) == (1, 3)
    assert len(done["failures"]) == 3


async def test_local_import_id_collision_counts_as_already_imported(
    db_uri: str,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A create that collides on the deterministic id is already-imported, not failed.

    A concurrent batch can persist the session (and its external id) after this
    batch's pre-check missed but before its create, so the create then hits the
    deterministic conversation id. That is the same source session, so it must
    count as already-imported and never as a failure or a duplicate.
    """
    from omnigent.server.routes import imports as imports_module
    from omnigent.server.routes.imports import _import_conversation_id

    agent_id = _seed_claude_agent(db_uri)
    store = SqlAlchemyConversationStore(db_uri)
    # A finished import holds the deterministic id; the pre-check misses it once,
    # as when the other batch finished between this batch's pre-check and create.
    finished = store.create_conversation(
        agent_id=agent_id,
        title="pre-existing",
        conversation_id=_import_conversation_id("claude", "race-1"),
    )
    store.append(
        finished.id,
        [
            NewConversationItem(
                type="message",
                response_id="claude:0",
                data=MessageData(role="user", content=[{"type": "input_text", "text": "hi"}]),
            )
        ],
    )
    store.set_external_session_id(finished.id, "race-1")
    real_find = SqlAlchemyConversationStore.find_conversation_by_external_session_id
    missed: list[str] = []

    def _find_after_the_race(self: SqlAlchemyConversationStore, external_session_id: str):
        if not missed:
            missed.append(external_session_id)
            return None
        return real_find(self, external_session_id)

    monkeypatch.setattr(
        SqlAlchemyConversationStore,
        "find_conversation_by_external_session_id",
        _find_after_the_race,
    )

    async def _fake_stream(**_kwargs: object):
        yield {
            "external_session_id": "race-1",
            "workspace": None,
            "items": [
                {
                    "type": "message",
                    "response_id": "claude:1",
                    "data": {"role": "user", "content": [{"type": "input_text", "text": "hi"}]},
                }
            ],
            "title": "Racing",
            "source": "claude",
        }

    monkeypatch.setattr(imports_module, "_stream_local_sessions_from_host", _fake_stream)

    host_conn = SimpleNamespace(
        host_id="host_0123456789abcdef0123456789abcdef", pending_import_local={}
    )
    app = FastAPI()
    app.include_router(
        imports_module.create_imports_router(
            store,
            SqlAlchemyAgentStore(db_uri),
            host_registry=SimpleNamespace(get=lambda _host_id: host_conn),  # type: ignore[arg-type]
            host_store=SimpleNamespace(  # type: ignore[arg-type]
                get_host=lambda _host_id: SimpleNamespace(user_id=None)
            ),
        ),
        prefix="/v1",
    )

    transport = httpx.ASGITransport(app=app)
    async with httpx.AsyncClient(transport=transport, base_url="http://test") as c:
        resp = await c.post(
            "/v1/imports/local",
            json={
                "host_id": "host_0123456789abcdef0123456789abcdef",
                "source": "claude",
                "limit": 5,
            },
        )

    assert resp.status_code == 200
    body = resp.json()
    assert (body["imported"], body["already_imported"], body["failed"]) == (0, 1, 0)
    assert body["failures"] == []


def _claude_message_records(turns: list[tuple[str, str]]) -> list[dict[str, object]]:
    """Normalized items for a Claude transcript of ``(role, text)`` turns."""
    records: list[dict[str, object]] = []
    for index, (role, text) in enumerate(turns):
        data: dict[str, object] = {"role": role}
        if role == "user":
            data["content"] = [{"type": "input_text", "text": text}]
        else:
            data["agent"] = "claude-native-ui"
            data["content"] = [{"type": "output_text", "text": text}]
        records.append({"type": "message", "response_id": f"claude:turn-{index}", "data": data})
    return records


async def test_local_import_by_id_force_refreshes_drifted_session(
    db_uri: str,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A plain re-import of a drifted session stays skipped; ``force`` refreshes it in place."""
    from omnigent.server.routes import imports as imports_module

    _seed_claude_agent(db_uri)
    store = SqlAlchemyConversationStore(db_uri)
    external_id = "claude-drift-1"
    pre_drift = [("user", "draft the release checklist"), ("assistant", "Checklist drafted.")]
    drifted_turn = "add the rollback step"
    post_drift = [*pre_drift, ("user", drifted_turn), ("assistant", "Rollback step added.")]
    host_transcript = {"turns": pre_drift}

    async def _fake_stream(**_kwargs: object):
        yield {
            "external_session_id": external_id,
            "workspace": "/repo",
            "items": _claude_message_records(host_transcript["turns"]),
            "title": "draft the release checklist",
            "source": "claude",
        }

    monkeypatch.setattr(imports_module, "_stream_local_sessions_from_host", _fake_stream)

    host_conn = SimpleNamespace(
        host_id="0123456789abcdef0123456789abcdef", pending_import_local={}
    )
    app = FastAPI()
    app.include_router(
        imports_module.create_imports_router(
            store,
            SqlAlchemyAgentStore(db_uri),
            host_registry=SimpleNamespace(get=lambda _host_id: host_conn),  # type: ignore[arg-type]
            host_store=SimpleNamespace(  # type: ignore[arg-type]
                get_host=lambda _host_id: SimpleNamespace(user_id=None)
            ),
        ),
        prefix="/v1",
    )

    def _stored_texts(conversation_id: str) -> list[str]:
        return [item.data.content[0]["text"] for item in store.list_items(conversation_id).data]

    exact = {"host_id": host_conn.host_id, "source": "claude", "session_id": external_id}
    transport = httpx.ASGITransport(app=app)
    async with httpx.AsyncClient(transport=transport, base_url="http://test") as c:
        first = await c.post("/v1/imports/local", json=exact)
        assert (first.json()["imported"], first.json()["already_imported"]) == (1, 0)
        conversation = store.find_conversation_by_external_session_id(external_id)
        assert conversation is not None

        host_transcript["turns"] = post_drift
        skipped = await c.post("/v1/imports/local", json=exact)
        assert (skipped.json()["imported"], skipped.json()["already_imported"]) == (0, 1)
        assert drifted_turn not in _stored_texts(conversation.id)

        refreshed = await c.post("/v1/imports/local", json={**exact, "force": True})

    assert refreshed.status_code == 200
    tally = refreshed.json()
    assert (tally["imported"], tally["already_imported"], tally["failed"]) == (1, 0, 0), tally
    assert tally["sessions"][0]["session_id"] == conversation.id
    assert _stored_texts(conversation.id) == [text for _role, text in post_drift]


_RESUMED_REFUSAL = "This session was resumed in Omnigent, so it can't be replaced."


@pytest.mark.parametrize(
    "case,expected_reason",
    [
        ("owner", None),
        ("resumed_in_omnigent", _RESUMED_REFUSAL),
        ("resumed_then_unbound", _RESUMED_REFUSAL),
        ("resumed_during_import", _RESUMED_REFUSAL),
        ("shared_editor", "Only the owner of the imported session can replace it."),
        ("no_access", "Only the owner of the imported session can replace it."),
        ("other_harness", "Only a session imported from this harness can be replaced."),
    ],
)
async def test_forced_local_import_replaces_only_an_unused_import_the_caller_owns(
    db_uri: str,
    monkeypatch: pytest.MonkeyPatch,
    case: str,
    expected_reason: str | None,
) -> None:
    """A forced re-import keeps a session it must not delete and reports why."""
    from omnigent.server.routes import imports as imports_module
    from omnigent.session_import import IMPORT_SOURCE_LABEL_KEY
    from omnigent.stores.conversation_store import (
        sqlalchemy_store as sqlalchemy_conversation_store,
    )

    _seed_claude_agent(db_uri)
    caller = "alice@example.com"
    host_id = "0123456789abcdef0123456789abcdef"
    host_store = HostStore(db_uri)
    host_store.upsert_on_connect(host_id, "laptop", caller)
    store = SqlAlchemyConversationStore(db_uri)
    permission_store = SqlAlchemyPermissionStore(db_uri)
    external_id = "claude-guarded-1"
    host_transcript = {"turns": [("user", "draft the release checklist")]}

    async def _fake_stream(**_kwargs: object):
        yield {
            "external_session_id": external_id,
            "workspace": "/repo",
            "items": _claude_message_records(host_transcript["turns"]),
            "title": None,
            "source": "claude",
        }

    monkeypatch.setattr(imports_module, "_stream_local_sessions_from_host", _fake_stream)
    host_conn = SimpleNamespace(host_id=host_id, pending_import_local={})
    app = FastAPI()
    app.include_router(
        create_imports_router(
            store,
            SqlAlchemyAgentStore(db_uri),
            permission_store=permission_store,
            auth_provider=UnifiedAuthProvider(source="header", local_single_user=False),
            host_registry=SimpleNamespace(get=lambda _host_id: host_conn),  # type: ignore[arg-type]
            host_store=host_store,
        ),
        prefix="/v1",
    )
    exact = {"host_id": host_id, "source": "claude", "session_id": external_id}
    async with httpx.AsyncClient(
        transport=httpx.ASGITransport(app=app),
        base_url="http://test",
        headers={"X-Forwarded-Email": caller},
    ) as c:
        first = await c.post("/v1/imports/local", json=exact)
        assert first.json()["imported"] == 1, first.text
        session_id = first.json()["sessions"][0]["session_id"]
        if case == "resumed_in_omnigent":
            assert store.set_runner_id(session_id, "runner_resumed")
        elif case == "resumed_then_unbound":
            assert store.set_runner_id(session_id, "runner_resumed")
            imported_at = store.list_items(session_id).data[0].created_at
            with monkeypatch.context() as later:
                later.setattr(sqlalchemy_conversation_store, "now_epoch", lambda: imported_at + 60)
                store.append(
                    session_id,
                    [
                        NewConversationItem(
                            type="message",
                            response_id="claude:omnigent-turn",
                            data=MessageData(
                                role="user", content=[{"type": "input_text", "text": "continue"}]
                            ),
                        )
                    ],
                )
            store.clear_runner_id(session_id)
        elif case == "resumed_during_import":
            resolve_create = imports_module.resolve_project_session_create

            async def _resume_then_resolve(**kwargs: Any) -> Any:
                assert store.set_runner_id(session_id, "runner_resumed")
                return await resolve_create(**kwargs)

            monkeypatch.setattr(
                imports_module, "resolve_project_session_create", _resume_then_resolve
            )
        elif case == "shared_editor":
            permission_store.grant(caller, session_id, LEVEL_EDIT)
        elif case == "no_access":
            assert permission_store.revoke(caller, session_id)
        elif case == "other_harness":
            store.set_labels(session_id, {IMPORT_SOURCE_LABEL_KEY: "codex"})
        original_items = store.list_items(session_id).data

        host_transcript["turns"] = [*host_transcript["turns"], ("assistant", "Checklist drafted.")]
        forced = await c.post("/v1/imports/local", json={**exact, "force": True})

    assert forced.status_code == 200, forced.text
    tally = forced.json()
    if expected_reason is None:
        assert (tally["imported"], tally["already_imported"], tally["failed"]) == (1, 0, 0)
        assert tally["sessions"][0]["session_id"] == session_id
        assert len(store.list_items(session_id).data) == 2
        assert permission_store.get_permission_level(caller, session_id) == LEVEL_OWNER
    else:
        assert (tally["imported"], tally["already_imported"], tally["failed"]) == (0, 0, 1)
        [failure] = tally["failures"]
        assert (failure["external_session_id"], failure["reason"], failure["code"]) == (
            external_id,
            expected_reason,
            ImportErrorCode.INVALID_REQUEST,
        )
        assert failure["retryable"] is False
        assert store.list_items(session_id).data == original_items


@pytest.mark.parametrize("stream", [False, True], ids=["buffered", "stream"])
async def test_local_import_endpoints_redact_host_error(
    db_uri: str,
    monkeypatch: pytest.MonkeyPatch,
    caplog: pytest.LogCaptureFixture,
    stream: bool,
) -> None:
    """Host failures retain diagnostics in logs but not either API response."""
    from omnigent.server.routes import imports as imports_module

    sensitive_detail = "host read failed at /private/transcripts/session.json\nTraceback: secret"

    async def _fake_stream(**_kwargs: object):
        yield {}
        raise OmnigentError(sensitive_detail, code=ErrorCode.CONFLICT)

    monkeypatch.setattr(imports_module, "_stream_local_sessions_from_host", _fake_stream)

    host_conn = SimpleNamespace(
        host_id="host_0123456789abcdef0123456789abcdef", pending_import_local={}
    )
    app = FastAPI()
    app.include_router(
        imports_module.create_imports_router(
            SqlAlchemyConversationStore(db_uri),
            SqlAlchemyAgentStore(db_uri),
            host_registry=SimpleNamespace(get=lambda _host_id: host_conn),  # type: ignore[arg-type]
            host_store=SimpleNamespace(  # type: ignore[arg-type]
                get_host=lambda _host_id: SimpleNamespace(user_id=None)
            ),
        ),
        prefix="/v1",
    )

    transport = httpx.ASGITransport(app=app)
    with caplog.at_level(logging.ERROR, logger=imports_module.__name__):
        async with httpx.AsyncClient(transport=transport, base_url="http://test") as client:
            response = await client.post(
                f"/v1/imports/local{'/stream' if stream else ''}",
                json={
                    "host_id": "host_0123456789abcdef0123456789abcdef",
                    "source": "claude",
                    "limit": 5,
                },
            )

    if stream:
        events = [json.loads(line) for line in response.text.splitlines() if line.strip()]
        # A degenerate session yielded before the raise surfaces as a benign
        # ``failed`` line; the host read error is a separate ``error`` line.
        error_events = [e for e in events if e["event"] == "error"]
        assert len(error_events) == 1
        error_payload = error_events[0]
    else:
        assert response.status_code == 409
        error_payload = response.json()["error"]
        assert error_payload["code"] == ErrorCode.CONFLICT

    error_id = error_payload["error_id"]
    assert error_id.startswith("err_")
    assert len(error_id) == 36
    int(error_id.removeprefix("err_"), 16)
    assert error_payload["message"] == (
        "The local session import stopped unexpectedly. "
        f"Retry the import or contact an administrator. Error ID: {error_id}."
    )
    assert sensitive_detail not in response.text
    assert sensitive_detail in caplog.text
    assert error_id in caplog.text
    error_record = next(record for record in caplog.records if error_id in record.getMessage())
    assert error_record.exc_info is not None
    assert isinstance(error_record.exc_info[1], OmnigentError)
    assert error_record.exc_info[2] is not None


def _host_import_client(db_uri: str, host_registry: HostRegistry) -> httpx.AsyncClient:
    """Mount only the imports router with host support wired, auth disabled.

    The default ``client`` fixture builds the app with ``host_store=None``, so
    ``/imports/local`` short-circuits before the host lookup. Here host_store is
    real (holds the seeded row) and the registry is caller-supplied (empty = the
    host's tunnel is not on this replica), which is what exercises the
    wrong-replica-vs-offline classification.
    """
    app = FastAPI()
    app.include_router(
        create_imports_router(
            SqlAlchemyConversationStore(db_uri),
            SqlAlchemyAgentStore(db_uri),
            host_registry=host_registry,
            host_store=HostStore(db_uri),
        ),
        prefix="/v1",
    )

    @app.exception_handler(OmnigentError)
    async def _handle(_request: Request, exc: OmnigentError) -> JSONResponse:
        return JSONResponse(
            status_code=exc.http_status,
            content={"error": {"code": exc.code, "message": exc.message}},
        )

    return httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url="http://test")


async def test_import_local_live_host_off_replica_is_wrong_replica(
    db_uri: str, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A live host absent from this replica is WRONG_REPLICA, not "not connected".

    Regression: the route used to flatten every registry miss into a 409
    CONFLICT, so a host live on another replica never got the 400 wrong_replica
    signal the client re-addresses on — the import failed permanently.

    Only a sharded (multi-replica) deployment has an "other replica" to
    re-address to, so force the sharded signal on — the test host stack is
    single-replica by default.
    """
    from omnigent.server.routes import _host_launch

    monkeypatch.setattr(_host_launch, "_deployment_is_sharded", lambda: True)
    host_id = "host_0123456789abcdef0123456789abcdef"
    HostStore(db_uri).upsert_on_connect(host_id, "laptop", "alice@example.com")
    async with _host_import_client(db_uri, HostRegistry()) as client:
        res = await client.post(
            "/v1/imports/local",
            json={"host_id": host_id, "source": "all", "limit": 5},
        )
    assert res.status_code == 400
    assert res.json()["error"]["code"] == ErrorCode.WRONG_REPLICA


async def test_import_local_live_host_single_replica_is_conflict(db_uri: str) -> None:
    """On a single-replica deployment a live-but-absent host is a 409, not a
    WRONG_REPLICA the client can never satisfy (no other replica to re-address
    to). Auto-detection reports single-replica when no lakebox module is present,
    which is the default in the test stack."""
    host_id = "host_0123456789abcdef0123456789abcded"
    HostStore(db_uri).upsert_on_connect(host_id, "laptop", "alice@example.com")
    async with _host_import_client(db_uri, HostRegistry()) as client:
        res = await client.post(
            "/v1/imports/local",
            json={"host_id": host_id, "source": "all", "limit": 5},
        )
    assert res.status_code == 409
    assert res.json()["error"]["code"] == ErrorCode.CONFLICT


async def test_import_local_offline_host_is_conflict(db_uri: str) -> None:
    """A genuinely offline host stays a 409 CONFLICT (not re-addressable)."""
    host_id = "host_fedcba9876543210fedcba9876543210"
    store = HostStore(db_uri)
    store.upsert_on_connect(host_id, "laptop", "alice@example.com")
    store.set_offline(host_id)
    async with _host_import_client(db_uri, HostRegistry()) as client:
        res = await client.post(
            "/v1/imports/local",
            json={"host_id": host_id, "source": "all", "limit": 5},
        )
    assert res.status_code == 409
    assert res.json()["error"]["code"] == ErrorCode.CONFLICT


async def test_local_import_archives_sessions_the_harness_had_archived(
    db_uri: str,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A host session flagged ``archived`` lands archived; one without the flag stays active."""
    from fastapi import FastAPI

    from omnigent.server.routes import imports as imports_module
    from omnigent.stores.conversation_store import ARCHIVED_AT_LABEL_KEY

    _seed_claude_agent(db_uri)
    conversation_store = SqlAlchemyConversationStore(db_uri)

    def _session(external_session_id: str, title: str, **extra: object) -> dict[str, object]:
        return {
            "external_session_id": external_session_id,
            "workspace": "/repo/on/host",
            "items": [
                {
                    "type": "message",
                    "response_id": "claude:turn-1",
                    "data": {
                        "role": "user",
                        "content": [{"type": "input_text", "text": "inspect TODO.md"}],
                    },
                }
            ],
            "title": title,
            "source": "claude",
            **extra,
        }

    async def _fake_stream(**_kwargs: object):
        yield _session("claude-archived", "Archived thread", archived=True)
        yield _session("claude-active", "Active thread")

    monkeypatch.setattr(imports_module, "_stream_local_sessions_from_host", _fake_stream)

    host_conn = SimpleNamespace(
        host_id="host_0123456789abcdef0123456789abcdef", pending_import_local={}
    )
    host_registry = SimpleNamespace(get=lambda host_id: host_conn)
    host_store = SimpleNamespace(get_host=lambda host_id: SimpleNamespace(user_id=None))

    app = FastAPI()
    app.include_router(
        imports_module.create_imports_router(
            conversation_store,
            SqlAlchemyAgentStore(db_uri),
            host_registry=host_registry,  # type: ignore[arg-type]
            host_store=host_store,  # type: ignore[arg-type]
        ),
        prefix="/v1",
    )

    transport = httpx.ASGITransport(app=app)
    async with httpx.AsyncClient(transport=transport, base_url="http://test") as c:
        resp = await c.post(
            "/v1/imports/local",
            json={
                "host_id": "host_0123456789abcdef0123456789abcdef",
                "source": "claude",
                "limit": 5,
            },
        )

    assert resp.status_code == 200
    body = resp.json()
    assert body["imported"] == 2
    by_title = {ref["title"]: ref["session_id"] for ref in body["sessions"]}

    archived = conversation_store.get_conversation(by_title["Archived thread"])
    assert archived is not None
    assert archived.archived is True
    assert ARCHIVED_AT_LABEL_KEY in archived.labels

    active = conversation_store.get_conversation(by_title["Active thread"])
    assert active is not None
    assert active.archived is False
    assert ARCHIVED_AT_LABEL_KEY not in active.labels


@pytest.mark.parametrize("force", [False, True], ids=["first-import", "force-replace"])
async def test_import_session_archives_when_requested(
    client: httpx.AsyncClient,
    db_uri: str,
    force: bool,
) -> None:
    """The CLI's ``archived`` flag files the imported session under Archived sessions.

    A forced re-import of an active copy replaces it with an archived one; a re-import
    without ``force`` is refused and leaves the archived copy as it is.
    """
    _seed_claude_agent(db_uri)
    payload: dict[str, object] = {
        "source": "claude",
        "external_session_id": "claude-archived-1",
        "items": [
            {
                "type": "message",
                "response_id": "claude:turn-1",
                "data": {
                    "role": "user",
                    "content": [{"type": "input_text", "text": "inspect TODO.md"}],
                },
            }
        ],
    }
    if force:
        active = await client.post("/v1/imports", json=payload)
        assert active.status_code == 201

    created = await client.post("/v1/imports", json={**payload, "archived": True, "force": force})

    assert created.status_code == 201
    if force:
        assert created.json()["session_id"] == active.json()["session_id"]
    conversation = SqlAlchemyConversationStore(db_uri).get_conversation(
        created.json()["session_id"]
    )
    assert conversation is not None
    assert conversation.archived is True
    again = await client.post("/v1/imports", json={**payload, "archived": False})
    assert again.status_code == 409
    conversation = SqlAlchemyConversationStore(db_uri).get_conversation(conversation.id)
    assert conversation is not None
    assert conversation.archived is True


@pytest.mark.parametrize(
    "before",
    [["turn"], [], ["turn", "compaction"], ["compaction"]],
    ids=["after-a-turn", "leading", "adjacent-compactions", "after-a-leading-compaction"],
)
async def test_import_anchors_compactions_to_the_item_before_them(
    client: httpx.AsyncClient,
    db_uri: str,
    before: list[str],
) -> None:
    """An imported compaction's cursor names a stored item, so history loads from it.

    A compaction imported first names itself, since nothing is stored before it, and
    one right after another compaction names that compaction, reusing its id when the
    earlier one already named itself.
    """
    from omnigent.runtime.workflow import _load_initial_history

    _seed_claude_agent(db_uri)

    def message(role: str, text: str) -> dict[str, object]:
        content_type = "input_text" if role == "user" else "output_text"
        data: dict[str, object] = {"role": role, "content": [{"type": content_type, "text": text}]}
        if role == "assistant":
            data["agent"] = "claude-native-ui"
        return {"type": "message", "response_id": "claude:turn", "data": data}

    def compaction(summary: str) -> dict[str, object]:
        return {
            "type": "compaction",
            "response_id": "claude:compaction",
            "data": {
                "summary": summary,
                "last_item_id": "import:compaction",
                "token_count": 0,
                "compacted_messages": [
                    {
                        "type": "message",
                        "role": "user",
                        "content": [{"type": "input_text", "text": summary}],
                    }
                ],
            },
        }

    prefix = {
        "turn": [message("user", "before compaction"), message("assistant", "answer")],
        "compaction": [compaction("earlier summary")],
    }
    payload = {
        "source": "claude",
        "external_session_id": f"claude-compacted-{'-'.join(before)}",
        "items": [
            *(item for kind in before for item in prefix[kind]),
            compaction("summary of the first turn"),
            message("user", "after compaction"),
            message("assistant", "answer after compaction"),
        ],
    }

    created = await client.post("/v1/imports", json=payload)

    assert created.status_code == 201, created.text
    store = SqlAlchemyConversationStore(db_uri)
    session_id = created.json()["session_id"]
    stored = store.list_items(session_id, limit=10, order="asc").data
    compactions = [index for index, item in enumerate(stored) if item.type == "compaction"]
    assert len(compactions) == before.count("compaction") + 1
    for index in compactions:
        boundary = stored[index - 1] if index else stored[index]
        assert stored[index].data.last_item_id == boundary.id
    loaded = _load_initial_history(store, session_id)
    assert loaded.last_compaction_created_at is not None
    assert [item.id for item in loaded.items[-2:]] == [item.id for item in stored[-2:]]


def _stream_test_app(
    db_uri: str,
    fake_stream: object,
    monkeypatch: pytest.MonkeyPatch,
) -> tuple[object, SqlAlchemyConversationStore]:
    """A buffered/stream import app whose host stream is replaced by *fake_stream*."""
    from fastapi import FastAPI

    from omnigent.server.routes import imports as imports_module

    _seed_claude_agent(db_uri)
    conversation_store = SqlAlchemyConversationStore(db_uri)
    monkeypatch.setattr(imports_module, "_stream_local_sessions_from_host", fake_stream)
    host_conn = SimpleNamespace(
        host_id="host_0123456789abcdef0123456789abcdef", pending_import_local={}
    )
    host_registry = SimpleNamespace(get=lambda host_id: host_conn)
    host_store = SimpleNamespace(get_host=lambda host_id: SimpleNamespace(user_id=None))
    app = FastAPI()
    app.include_router(
        imports_module.create_imports_router(
            conversation_store,
            SqlAlchemyAgentStore(db_uri),
            host_registry=host_registry,  # type: ignore[arg-type]
            host_store=host_store,  # type: ignore[arg-type]
        ),
        prefix="/v1",
    )
    return app, conversation_store


def _streamed_claude_session(external_id: str, text: str) -> dict[str, object]:
    return {
        "external_session_id": external_id,
        "workspace": "/repo/on/host",
        "items": [
            {
                "type": "message",
                "response_id": "claude:turn-1",
                "data": {"role": "user", "content": [{"type": "input_text", "text": text}]},
            }
        ],
        "title": external_id,
        "source": "claude",
    }


async def test_local_import_storage_error_fails_only_its_session(
    db_uri: str,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A storage error while saving one session fails that session; the batch continues."""
    import httpx

    original_append = SqlAlchemyConversationStore.append

    def _failing_append(self: SqlAlchemyConversationStore, conversation_id: str, items: object):
        if any("explode" in str(item) for item in items):  # type: ignore[attr-defined]
            raise RuntimeError("storage backend went away")
        return original_append(self, conversation_id, items)  # type: ignore[arg-type]

    monkeypatch.setattr(SqlAlchemyConversationStore, "append", _failing_append)

    async def _fake_stream(**_kwargs: object):
        yield _streamed_claude_session("claude-explode", "explode")
        yield _streamed_claude_session("claude-fine", "a fine prompt")

    app, _store = _stream_test_app(db_uri, _fake_stream, monkeypatch)
    async with httpx.AsyncClient(
        transport=httpx.ASGITransport(app=app), base_url="http://test"
    ) as c:
        resp = await c.post(
            "/v1/imports/local/stream",
            json={"host_id": "host_0123456789abcdef0123456789abcdef", "source": "claude"},
        )
    assert resp.status_code == 200
    events = [json.loads(line) for line in resp.text.splitlines() if line.strip()]
    assert [e["external_session_id"] for e in events if e["event"] == "failed"] == [
        "claude-explode"
    ]
    done = events[-1]
    assert done["event"] == "done"
    assert done["imported"] == 1
    assert done["failed"] == 1


async def test_local_import_writes_external_session_id_last(
    db_uri: str,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """The external id is the dedupe key, so it is written only after the items and owner grant."""
    import httpx

    order: list[str] = []
    original_append = SqlAlchemyConversationStore.append
    original_set_external = SqlAlchemyConversationStore.set_external_session_id

    def _recording_append(self: SqlAlchemyConversationStore, conversation_id: str, items: object):
        order.append("append")
        return original_append(self, conversation_id, items)  # type: ignore[arg-type]

    def _recording_set_external(
        self: SqlAlchemyConversationStore, conversation_id: str, external_session_id: str
    ):
        order.append("external_session_id")
        return original_set_external(self, conversation_id, external_session_id)

    monkeypatch.setattr(SqlAlchemyConversationStore, "append", _recording_append)
    monkeypatch.setattr(
        SqlAlchemyConversationStore, "set_external_session_id", _recording_set_external
    )

    async def _fake_stream(**_kwargs: object):
        yield _streamed_claude_session("claude-order", "a prompt")

    app, _store = _stream_test_app(db_uri, _fake_stream, monkeypatch)
    async with httpx.AsyncClient(
        transport=httpx.ASGITransport(app=app), base_url="http://test"
    ) as c:
        resp = await c.post(
            "/v1/imports/local",
            json={"host_id": "host_0123456789abcdef0123456789abcdef", "source": "claude"},
        )
    assert resp.status_code == 200, resp.text
    assert order[-1] == "external_session_id"
    assert order.index("append") < order.index("external_session_id")


async def test_exact_local_import_can_replace_a_session_that_grew_on_the_host(
    db_uri: str, monkeypatch: pytest.MonkeyPatch
) -> None:
    """An exact-id import can refresh an earlier batch import; plain re-imports still dedupe."""
    host_id = "host_0123456789abcdef0123456789abcdef"
    host_sessions = [_streamed_claude_session("claude-drift", "draft the checklist")]

    async def _fake_stream(**_kwargs: object):
        for session in host_sessions:
            yield session

    def _done(resp: httpx.Response) -> dict[str, Any]:
        assert resp.status_code == 200, resp.text
        events = [json.loads(line) for line in resp.text.splitlines() if line.strip()]
        assert events[-1]["event"] == "done", events
        return events[-1]

    app, store = _stream_test_app(db_uri, _fake_stream, monkeypatch)
    exact = {"host_id": host_id, "source": "claude", "session_id": "claude-drift"}
    async with httpx.AsyncClient(
        transport=httpx.ASGITransport(app=app), base_url="http://test"
    ) as c:
        batch = await c.post(
            "/v1/imports/local/stream", json={"host_id": host_id, "source": "claude", "limit": 25}
        )
        assert _done(batch)["imported"] == 1
        imported = store.find_conversation_by_external_session_id("claude-drift")
        assert imported is not None

        grown = _streamed_claude_session("claude-drift", "draft the checklist")
        grown["items"].append(  # type: ignore[union-attr]
            {
                "type": "message",
                "response_id": "claude:turn-2",
                "data": {
                    "role": "user",
                    "content": [{"type": "input_text", "text": "add the rollback step"}],
                },
            }
        )
        host_sessions[:] = [grown]

        plain = _done(await c.post("/v1/imports/local/stream", json=exact))
        assert (plain["imported"], plain["already_imported"]) == (0, 1)

        replaced = _done(await c.post("/v1/imports/local/stream", json={**exact, "force": True}))

    assert (replaced["imported"], replaced["already_imported"], replaced["failed"]) == (1, 0, 0)
    refreshed = store.find_conversation_by_external_session_id("claude-drift")
    assert refreshed is not None
    assert refreshed.id == imported.id
    texts = [item.data.content[0]["text"] for item in store.list_items(refreshed.id).data]
    assert texts == ["draft the checklist", "add the rollback step"]


@pytest.mark.parametrize("finished", [True, False], ids=["finished", "half-written"])
async def test_create_collision_names_the_import_without_another_lookup(
    db_uri: str, monkeypatch: pytest.MonkeyPatch, finished: bool
) -> None:
    """A create that collides on the import's id answers by that row; no external-id scan runs.

    A finished row is a duplicate that names its import; a row that never got its
    external id is a half-written import, which is not a duplicate.
    """
    from fastapi import FastAPI

    from omnigent.server.routes import imports as imports_module
    from omnigent.server.routes.imports import _import_conversation_id

    agent_id = _seed_claude_agent(db_uri)
    store = SqlAlchemyConversationStore(db_uri)
    conversation_id = _import_conversation_id("claude", "race-2")
    store.create_conversation(agent_id=agent_id, title="other", conversation_id=conversation_id)
    if finished:
        store.set_external_session_id(conversation_id, "race-2")
    real_get = SqlAlchemyConversationStore.get_conversation
    finds: list[str] = []

    def _get_misses_once(self: SqlAlchemyConversationStore, cid: str, **kwargs: Any):
        # The pre-check misses the row, as when another import created it meanwhile.
        if cid == conversation_id and not finds:
            return None
        return real_get(self, cid, **kwargs)

    def _counted_find(self: SqlAlchemyConversationStore, external_session_id: str):
        # The pre-check misses the external id too, so only the create can find the row.
        finds.append(external_session_id)
        return

    monkeypatch.setattr(SqlAlchemyConversationStore, "get_conversation", _get_misses_once)
    monkeypatch.setattr(
        SqlAlchemyConversationStore, "find_conversation_by_external_session_id", _counted_find
    )
    app = _render_omnigent_errors(FastAPI())
    app.include_router(
        imports_module.create_imports_router(store, SqlAlchemyAgentStore(db_uri)), prefix="/v1"
    )
    async with httpx.AsyncClient(
        transport=httpx.ASGITransport(app=app), base_url="http://test"
    ) as c:
        response = await c.post(
            "/v1/imports",
            json={
                "source": "claude",
                "external_session_id": "race-2",
                "items": [
                    {
                        "type": "message",
                        "response_id": "claude:1",
                        "data": {
                            "role": "user",
                            "content": [{"type": "input_text", "text": "hi"}],
                        },
                    }
                ],
            },
        )
    assert response.status_code == 409, response.text
    error = response.json()["error"]
    if finished:
        assert (error["import_code"], error["session_id"]) == (
            ImportErrorCode.ALREADY_IMPORTED,
            conversation_id,
        )
    else:
        assert error["import_code"] == ImportErrorCode.IMPORT_INCOMPLETE
        assert "did not finish" in error["message"]
    # Only the pre-check looked the external id up.
    assert finds == ["race-2"]


@pytest.mark.parametrize(
    "wrapper, command", [("", "omnigent host"), ("example-cli omni", "example-cli omni host")]
)
def test_host_recovery_hints_spell_the_configured_cli(
    monkeypatch: pytest.MonkeyPatch, wrapper: str, command: str
) -> None:
    """An installation that requires a wrapper refuses a bare ``omnigent host``."""
    from omnigent.server.routes import imports as imports_module
    from tests._helpers.import_host_harness import host_record

    if wrapper:
        monkeypatch.setenv("OMNIGENT_WRAPPER_COMMAND", wrapper)
    else:
        monkeypatch.delenv("OMNIGENT_WRAPPER_COMMAND", raising=False)
    offline = imports_module._host_offline_error(host_record(age_s=600))
    assert f"Start `{command}` on that machine" in offline.message
    messages = [offline.message]
    for code in (
        ImportErrorCode.HOST_DISCONNECTED,
        ImportErrorCode.HOST_UNRESPONSIVE,
        ImportErrorCode.HOST_UNREACHABLE,
    ):
        restated = imports_module._interrupted_import_error(
            LocalImportError("lost", import_code=code), host=None, processed=1, imported=1, total=2
        )
        assert f"`{command}`" in restated.message
        messages.append(restated.message)
    if wrapper:
        assert not [message for message in messages if "`omnigent host`" in message]


async def test_host_disconnect_marker_ends_the_import_as_host_disconnected() -> None:
    """A tunnel that drops mid-import ends the stream with the retryable disconnect code."""
    from omnigent.server.routes import imports as imports_module
    from omnigent.session_import.errors import ImportErrorCode

    host_conn = SimpleNamespace(host_id="host_disc", pending_import_local={})
    host_registry = SimpleNamespace(send_text=lambda conn, text: None)
    stream = imports_module._stream_local_sessions_from_host(
        host_registry=host_registry,  # type: ignore[arg-type]
        host_conn=host_conn,  # type: ignore[arg-type]
        source="claude",
        limit=5,
    )
    first = asyncio.ensure_future(stream.__anext__())
    while not host_conn.pending_import_local:
        await asyncio.sleep(0)
    (queue,) = host_conn.pending_import_local.values()
    queue.put_nowait(("disconnected", {}))
    with pytest.raises(LocalImportError) as raised:
        await first
    assert raised.value.import_code == ImportErrorCode.HOST_DISCONNECTED
    assert raised.value.retryable is True
    # The status and global code a dropped host has always answered with.
    assert (raised.value.code, raised.value.http_status) == (ErrorCode.INTERNAL_ERROR, 500)
