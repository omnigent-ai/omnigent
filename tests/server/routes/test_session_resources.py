"""Tests for server session resource endpoints (Phase 1a + 1b + 1c)."""

from __future__ import annotations

import asyncio
import base64
import contextlib
import copy
import dataclasses
import hashlib
import json
import logging
import ntpath
import random
import re
import threading
import time
import uuid
from collections.abc import AsyncIterator, Callable, Iterator, Sequence
from io import BytesIO
from pathlib import Path
from typing import Any, cast
from unittest.mock import Mock
from urllib.parse import quote

import httpx
import pytest
from fastapi import FastAPI, HTTPException, Request
from fastapi.responses import FileResponse, JSONResponse
from PIL import Image
from starlette.types import Message, Receive, Scope, Send

from omnigent.entities import DEFAULT_ENVIRONMENT_ID, Conversation, ConversationItem, PagedList
from omnigent.errors import ErrorCode, OmnigentError
from omnigent.harnesses.claude_native.bridge import ClaudeTranscriptItem
from omnigent.harnesses.claude_native.forwarder import _post_external_conversation_item
from omnigent.host.frames import HOST_CAPABILITIES, HostHelloFrame
from omnigent.host.workspace_tokens import TOKEN_TTL_S, WorkspaceGrant, verify_token
from omnigent.native.image_content import image_file_id
from omnigent.native.native_coding_agents import CLAUDE_NATIVE_AGENT_NAME
from omnigent.runtime import (
    _globals,
    session_stream,
    set_runner_client,
    set_runner_direct_attach_resolver,
    set_runner_router,
)
from omnigent.server._runner_ws_tunnel import DirectAttachEndpoint
from omnigent.server.auth import (
    LEVEL_EDIT,
    LEVEL_MANAGE,
    LEVEL_OWNER,
    LEVEL_READ,
    UnifiedAuthProvider,
)
from omnigent.server.feature_flags import Feature, FeatureFlags
from omnigent.server.host_registry import HostRegistry
from omnigent.server.routes._gzip_route import (
    GZIP_COMPRESSLEVEL,
    GZIP_MINIMUM_SIZE,
    OFF_LOOP_MIN_BYTES,
    SKIP_GZIP_STATE_KEY,
    _StateAwareGZipResponder,
)
from omnigent.server.routes.sessions import _ancestor_session_ids, create_sessions_router
from omnigent.server.schemas import SessionEventInput
from omnigent.stores.conversation_store import DeliveryClaim
from omnigent.stores.conversation_store.sqlalchemy_store import SqlAlchemyConversationStore
from omnigent.stores.host_store import HostStore
from tests._helpers.polling import poll_until_async
from tests.budgets import budget
from tests.debug_log_helpers import capture_debug_rows
from tests.server.helpers import (
    SessionStreamCollector,
    record_calling_threads,
    start_session_stream_collector,
)
from tests.server.routes.test_shell_permission_gate import _StubPermissionStore


class _ConversationStore:
    """Minimal in-memory conversation store for tests.

    :param conversations: Map of conversation_id to Conversation.
    """

    def __init__(self) -> None:
        """
        Initialize the canned conversations used by route tests.

        :returns: None.
        """
        self._conversations = {
            "79b22ebd2309e48fdeb450c65611d51b": Conversation(
                id="79b22ebd2309e48fdeb450c65611d51b",
                created_at=1,
                updated_at=1,
                root_conversation_id="79b22ebd2309e48fdeb450c65611d51b",
                agent_id="087b7cb7ac30abf4debfaa578d052ec6",
            ),
            "5d29bee4350489d66feafecfebd94a97": Conversation(
                id="5d29bee4350489d66feafecfebd94a97",
                created_at=1,
                updated_at=1,
                root_conversation_id="5d29bee4350489d66feafecfebd94a97",
                agent_id="087b7cb7ac30abf4debfaa578d052ec6",
            ),
            "64a784c3aa907d1774f44313546947c6": Conversation(
                id="64a784c3aa907d1774f44313546947c6",
                created_at=1,
                updated_at=1,
                root_conversation_id="64a784c3aa907d1774f44313546947c6",
                agent_id="087b7cb7ac30abf4debfaa578d052ec6",
                labels={
                    "omnigent.ui": "terminal",
                    "omnigent.wrapper": "claude-code-native-ui",
                },
            ),
            "823dbd1aab969b5a813fac59bb977a77": Conversation(
                id="823dbd1aab969b5a813fac59bb977a77",
                created_at=1,
                updated_at=1,
                root_conversation_id="823dbd1aab969b5a813fac59bb977a77",
                agent_id="2c515637c67d0717ad0bebc2747b71bc",
                labels={
                    "omnigent.ui": "terminal",
                    "omnigent.wrapper": "kiro-native-ui",
                },
            ),
            # A spec-driven native sub-agent child (e.g. a nessie
            # claude_code reviewer): kind="sub_agent" with a parent
            # ref and the regular native wrapper label (NOT the
            # internal "-subagent" label), so the native message
            # bypass runs on its first message.
            "01d6217454439d2ce8fdace0d4e089b2": Conversation(
                id="01d6217454439d2ce8fdace0d4e089b2",
                created_at=1,
                updated_at=1,
                root_conversation_id="ead6d59a6b650d19dbdf61ec32426f4e",
                kind="sub_agent",
                parent_conversation_id="ead6d59a6b650d19dbdf61ec32426f4e",
                agent_id="087b7cb7ac30abf4debfaa578d052ec6",
                labels={
                    "omnigent.ui": "terminal",
                    "omnigent.wrapper": "claude-code-native-ui",
                },
            ),
            # A three-level spawn lineage for the file-copy tests:
            # conv_gp (root) -> conv_p (child) -> conv_c (grandchild).
            "46b658cc1407206c877965810133b32f": Conversation(
                id="46b658cc1407206c877965810133b32f",
                created_at=1,
                updated_at=1,
                root_conversation_id="46b658cc1407206c877965810133b32f",
                agent_id="087b7cb7ac30abf4debfaa578d052ec6",
            ),
            "b460374fc8e697b296708f52dc9d8179": Conversation(
                id="b460374fc8e697b296708f52dc9d8179",
                created_at=1,
                updated_at=1,
                root_conversation_id="46b658cc1407206c877965810133b32f",
                kind="sub_agent",
                parent_conversation_id="46b658cc1407206c877965810133b32f",
                agent_id="087b7cb7ac30abf4debfaa578d052ec6",
            ),
            "405bfe154d5c0e795a2b87021bc897bf": Conversation(
                id="405bfe154d5c0e795a2b87021bc897bf",
                created_at=1,
                updated_at=1,
                root_conversation_id="46b658cc1407206c877965810133b32f",
                kind="sub_agent",
                parent_conversation_id="b460374fc8e697b296708f52dc9d8179",
                agent_id="087b7cb7ac30abf4debfaa578d052ec6",
            ),
        }
        self.appended_items: list[Any] = []
        # Items appended with a stable_id, keyed by it — the real store uses the
        # stable_id as the row id, which ``get_item`` looks up.
        self.persisted_by_stable_id: dict[str, Any] = {}

    def get_conversation(self, conversation_id: str, **_kwargs: Any) -> Conversation | None:
        """Return the conversation or None."""
        return self._conversations.get(conversation_id)

    def get_item(self, conversation_id: str, item_id: str) -> Any:
        """Return an appended item by stable id or fake id, else ``None``."""
        del conversation_id
        if item_id in self.persisted_by_stable_id:
            return self.persisted_by_stable_id[item_id]
        return next((item for item in self.appended_items if item.id == item_id), None)

    def list_conversations(
        self,
        *,
        limit: int = 20,
        after: str | None = None,
        kind: str | None = None,
        root_conversation_id: str | None = None,
        **_kwargs: Any,
    ) -> PagedList[Conversation]:
        """Minimal list for policy-builder subtree walk.

        :param limit: Max items per page.
        :param after: Cursor for pagination.
        :param kind: Conversation kind filter (ignored when ``None``).
        :param root_conversation_id: Filter by root tree id.
        :returns: A :class:`PagedList` of matching conversations.
        """
        convs = list(self._conversations.values())
        if root_conversation_id is not None:
            convs = [c for c in convs if c.root_conversation_id == root_conversation_id]
        if kind is not None:
            convs = [c for c in convs if c.kind == kind]
        return PagedList(data=convs, has_more=False)

    def update_conversation(
        self,
        conversation_id: str,
        *,
        title: str | None = None,
        **kwargs: Any,
    ) -> Conversation | None:
        """Update the stored conversation title.

        :param conversation_id: Conversation id to update.
        :param title: Optional title to set.
        :param kwargs: Additional conversation fields used by relay tests.
        :returns: Updated conversation, or ``None`` if absent.
        """
        conv = self._conversations.get(conversation_id)
        if conv is None:
            return None
        if title is not None:
            conv.title = title
        if "reported_model" in kwargs:
            conv.reported_model = kwargs["reported_model"]
        return conv

    def set_labels(
        self,
        conversation_id: str,
        updates: dict[str, str],
        updated_at: int | None = None,
    ) -> None:
        """Merge label updates into an in-memory conversation."""
        del updated_at
        conv = self._conversations[conversation_id]
        conv.labels.update(updates)

    def set_host_id(
        self,
        conversation_id: str,
        host_id: str,
        workspace: str | None = None,
        git_branch: str | None = None,
    ) -> Conversation:
        """Set a conversation's host placement fields."""
        conv = self._conversations[conversation_id]
        conv.host_id = host_id
        if workspace is not None:
            conv.workspace = workspace
        if git_branch is not None:
            conv.git_branch = git_branch
        return conv

    def append(
        self,
        conversation_id: str,
        items: list[Any],
        *,
        delivery_claim: DeliveryClaim | None = None,
    ) -> list[Any]:
        """Record appended items and return them with fake ids.

        :param conversation_id: The conversation id.
        :param items: Items to append.
        :returns: Items with fake ids assigned.
        """
        import time

        from omnigent.entities import ConversationItem

        result = []
        for item in items:
            persisted = ConversationItem(
                id=f"item_{len(self.appended_items)}",
                type=item.type,
                status="completed",
                response_id=item.response_id,
                created_at=int(time.time()),
                data=item.data,
                created_by=getattr(item, "created_by", None),
            )
            self.appended_items.append(persisted)
            if getattr(item, "stable_id", None):
                self.persisted_by_stable_id[item.stable_id] = persisted
            result.append(persisted)
        return result

    def list_items(
        self,
        conversation_id: str,
        limit: int = 100,
        after: str | None = None,
        before: str | None = None,
        order: str = "asc",
        type: str | None = None,
    ) -> PagedList[ConversationItem]:
        """Return appended items with the store interface shape.

        :param conversation_id: Conversation id to read.
        :param limit: Maximum number of items to return.
        :param after: Cursor after which to read (ignored).
        :param before: Cursor before which to read (ignored).
        :param order: Sort order, ``"asc"`` or ``"desc"``.
        :param type: Optional item type filter.
        :returns: A page of matching in-memory items.
        """
        del conversation_id, after, before
        items = [
            item
            for item in self.appended_items
            if type is None or getattr(item, "type", None) == type
        ]
        if order == "desc":
            items = list(reversed(items))
        items = items[:limit]
        return PagedList(
            data=items,
            first_id=items[0].id if items else None,
            last_id=items[-1].id if items else None,
            has_more=False,
        )


class _FakeRunnerClient:
    """Fake httpx.AsyncClient that records calls and returns canned responses.

    Supports per-path response overrides via ``responses`` dict.

    :param payload: Default JSON payload for all requests.
    :param status_code: Default HTTP status code.
    :param exc: If set, raise this on every call.
    :param responses: Optional map of URL path → (status, payload)
        for per-path overrides.
    :param text_responses: Optional map of URL path → (status,
        body text, headers) for non-JSON overrides.
    """

    def __init__(
        self,
        *,
        payload: dict[str, object] | list[object] | None = None,
        status_code: int = 200,
        exc: Exception | None = None,
        exc_paths: dict[str, Exception] | None = None,
        responses: dict[str, tuple[int, dict[str, Any]]] | None = None,
        text_responses: dict[str, tuple[int, str, dict[str, str]]] | None = None,
    ) -> None:
        """
        Initialize a fake runner HTTP client.

        :param payload: Default JSON payload for every response.
        :param status_code: Default HTTP status code.
        :param exc: Exception to raise on every request.
        :param exc_paths: Per-URL exception overrides — raise only when
            the request targets that exact path, e.g.
            ``{"/v1/sessions/8af356d908005a65f872c246158c6293/events": ConnectionError("boom")}``.
            Lets a test pass one stage (terminal ensure) and fail the
            next (message forward) on the same client.
        :param responses: Per-URL JSON response overrides.
        :param text_responses: Per-URL text response overrides.
        :returns: None.
        """
        self._payload = payload
        self._status_code = status_code
        self._exc = exc
        self._exc_paths = exc_paths or {}
        self._responses = responses or {}
        self._text_responses = text_responses or {}
        self.calls: list[tuple[str, str]] = []
        self.post_json_calls: list[tuple[str, Any]] = []
        # Each PUT's body as sent: ``("json", obj)`` or ``("content", bytes)``.
        self.put_bodies: list[tuple[str, Any]] = []
        # Headers passed to each PUT, in call order.
        self.put_headers: list[dict[str, str] | None] = []
        # Query params passed to each GET, in call order. ``None`` when
        # the caller sent no params — lets tests assert that a proxy
        # forwarded (or deliberately dropped) the incoming query string.
        self.get_params: list[dict[str, str] | None] = []

    def _make_response(
        self,
        method: str,
        url: str,
    ) -> httpx.Response:
        """Build a canned response for the given method + url.

        :param method: HTTP method, e.g. ``"GET"``.
        :param url: Request URL path.
        :returns: The canned httpx.Response.
        """
        self.calls.append((method, url))
        if self._exc is not None:
            raise self._exc
        if url in self._exc_paths:
            raise self._exc_paths[url]
        if url in self._text_responses:
            status, text, headers = self._text_responses[url]
            return httpx.Response(
                status_code=status,
                text=text,
                headers=headers,
                request=httpx.Request(method, url),
            )
        if url in self._responses:
            status, body = self._responses[url]
            return httpx.Response(
                status_code=status,
                json=body,
                request=httpx.Request(method, url),
            )
        return httpx.Response(
            status_code=self._status_code,
            json=self._payload,
            request=httpx.Request(method, url),
        )

    async def get(
        self,
        url: str,
        *,
        params: dict[str, str] | None = None,
        timeout: float | None = None,
    ) -> httpx.Response:
        """
        Record and return a GET response.

        :param url: Request URL path.
        :param params: Query params forwarded by the proxy (e.g. the
            resources route's ``{"type": "environment"}``); recorded in
            ``get_params`` for forwarding assertions, ignored by the
            canned-response lookup.
        :param timeout: Request timeout (ignored).
        :returns: The canned response.
        """
        del timeout
        self.get_params.append(params)
        return self._make_response("GET", url)

    async def post(
        self,
        url: str,
        *,
        json: Any = None,
        timeout: float | None = None,
    ) -> httpx.Response:
        """
        Record and return a POST response.

        :param url: Request URL path.
        :param json: JSON body passed to the fake client.
        :param timeout: Request timeout (ignored).
        :returns: The canned response.
        """
        del timeout
        self.post_json_calls.append((url, json))
        return self._make_response("POST", url)

    async def put(
        self,
        url: str,
        *,
        json: Any = None,
        content: bytes | None = None,
        headers: dict[str, str] | None = None,
        timeout: float | None = None,
    ) -> httpx.Response:
        """Record and return a PUT response."""
        del timeout
        self.put_headers.append(headers)
        self.put_bodies.append(("content", content) if content is not None else ("json", json))
        return self._make_response("PUT", url)

    async def patch(
        self,
        url: str,
        *,
        json: Any = None,
        timeout: float | None = None,
    ) -> httpx.Response:
        """Record and return a PATCH response."""
        del json, timeout
        return self._make_response("PATCH", url)

    async def delete(self, url: str, *, timeout: float | None = None) -> httpx.Response:
        """Record and return a DELETE response."""
        del timeout
        return self._make_response("DELETE", url)


class _RoutedRunner:
    def __init__(self, client: _FakeRunnerClient) -> None:
        self.runner_id = "runner_one"
        self.client = client


class _FakeRunnerRouter:
    def __init__(self, client: _FakeRunnerClient, *, capabilities: tuple[str, ...] = ()) -> None:
        self.client = client
        self.resource_calls: list[str] = []
        self.resource_conversations: list[Conversation | None] = []
        self.capabilities = capabilities

    def runner_has_capability(self, runner_id: str, capability: str) -> bool:
        del runner_id
        return capability in self.capabilities

    def client_for_session_control(
        self, conversation_id: str, *, conversation: Conversation | None = None
    ) -> _RoutedRunner:
        return self.client_for_session_resources(conversation_id, conversation=conversation)

    def client_for_session_resources(
        self,
        session_id: str,
        *,
        conversation: Conversation | None = None,
    ) -> _RoutedRunner:
        self.resource_calls.append(session_id)
        self.resource_conversations.append(conversation)
        return _RoutedRunner(self.client)


@pytest.fixture
def runner_globals_reset() -> Iterator[None]:
    from omnigent.server.routes._sessions.common import (
        get_server_runner_router,
        set_server_runner_router,
    )

    prior_client = _globals._runner_client
    prior_router = _globals._runner_router
    prior_direct = _globals._runner_direct_attach_resolver
    prior_server_router = get_server_runner_router()
    set_runner_client(None)
    set_runner_router(None)
    set_runner_direct_attach_resolver(None)
    set_server_runner_router(None)
    yield
    set_runner_client(prior_client)
    set_runner_router(prior_router)
    set_runner_direct_attach_resolver(prior_direct)
    set_server_runner_router(prior_server_router)


@pytest.fixture
def app(runner_globals_reset: None) -> FastAPI:
    del runner_globals_reset
    return _sessions_app(_ConversationStore())


def _sessions_app(conversation_store: _ConversationStore, **router_options: Any) -> FastAPI:
    app = FastAPI()
    host_registry = HostRegistry()
    app.state.test_conversation_store = conversation_store
    app.state.test_host_registry = host_registry

    @app.exception_handler(OmnigentError)
    async def _handle_omnigent_error(
        request: Request,
        exc: OmnigentError,
    ) -> JSONResponse:
        del request
        return JSONResponse(
            status_code=exc.http_status,
            content={"error": {"code": exc.code, "message": exc.message}},
        )

    class _StubAgentStore:
        """Minimal agent store stub for tests that don't exercise agents."""

        def get(self, agent_id):
            """
            :param agent_id: Agent id.
            :returns: None (no agents in stub).
            """
            return

    app.include_router(
        create_sessions_router(
            conversation_store,  # type: ignore[arg-type]
            _StubAgentStore(),  # type: ignore[arg-type]
            host_registry=host_registry,
            **router_options,
        ),
        prefix="/v1",
    )
    return app


@pytest.fixture
async def client(app: FastAPI) -> AsyncIterator[httpx.AsyncClient]:
    transport = httpx.ASGITransport(app=app)
    async with httpx.AsyncClient(transport=transport, base_url="http://server") as c:
        yield c


def _runner_payload() -> dict[str, object]:
    return {
        "object": "list",
        "data": [
            {
                "id": DEFAULT_ENVIRONMENT_ID,
                "object": "session.resource",
                "type": "environment",
                "session_id": "79b22ebd2309e48fdeb450c65611d51b",
                "name": "Primary environment",
                "metadata": {
                    "environment_type": "caller_process",
                    "role": "primary",
                },
            },
            {
                "id": "terminal_runner_s1",
                "object": "session.resource",
                "type": "terminal",
                "session_id": "79b22ebd2309e48fdeb450c65611d51b",
                "name": "runner:s1",
                "environment": DEFAULT_ENVIRONMENT_ID,
                "metadata": {
                    "terminal_name": "runner",
                    "session_key": "s1",
                    "running": True,
                },
            },
        ],
        "first_id": DEFAULT_ENVIRONMENT_ID,
        "last_id": "terminal_runner_s1",
        "has_more": False,
    }


@pytest.mark.asyncio
async def test_get_session_labels_uses_labels_only_path(
    client: httpx.AsyncClient,
) -> None:
    """
    Labels endpoint must not build the full session snapshot.

    The test app's conversation store intentionally has no ``list_items``
    method. If this endpoint regresses to the full snapshot builder, the
    request fails before returning labels. A runner client is also seeded
    to prove the route does not query runner status or skills.

    :param client: HTTP client for the test app.
    :returns: None.
    """
    fake_runner = _FakeRunnerClient(payload={"status": "running"})
    set_runner_client(fake_runner)  # type: ignore[arg-type]

    resp = await client.get("/v1/sessions/64a784c3aa907d1774f44313546947c6/labels")

    assert resp.status_code == 200
    assert resp.headers["cache-control"] == "no-store"
    assert resp.json() == {
        "id": "64a784c3aa907d1774f44313546947c6",
        "labels": {
            "omnigent.ui": "terminal",
            "omnigent.wrapper": "claude-code-native-ui",
        },
    }
    assert fake_runner.calls == []


@pytest.mark.asyncio
async def test_list_session_resources_proxies_to_bound_runner(
    client: httpx.AsyncClient,
) -> None:
    """Resource listing delegates runner selection to the runner router."""
    fake_runner = _FakeRunnerClient(payload=_runner_payload())
    fake_router = _FakeRunnerRouter(fake_runner)
    set_runner_router(fake_router)  # type: ignore[arg-type]

    resp = await client.get("/v1/sessions/79b22ebd2309e48fdeb450c65611d51b/resources")

    assert resp.status_code == 200
    assert fake_router.resource_calls == ["79b22ebd2309e48fdeb450c65611d51b"]
    assert [conv.id for conv in fake_router.resource_conversations if conv is not None] == [
        "79b22ebd2309e48fdeb450c65611d51b"
    ]
    assert fake_runner.calls == [
        ("GET", "/v1/sessions/79b22ebd2309e48fdeb450c65611d51b/resources")
    ]
    body = resp.json()
    ids = [resource["id"] for resource in body["data"]]
    assert ids == [DEFAULT_ENVIRONMENT_ID, "terminal_runner_s1"]


@pytest.mark.asyncio
async def test_list_session_resources_validates_session_before_proxy(
    client: httpx.AsyncClient,
) -> None:
    fake_runner = _FakeRunnerClient(payload=_runner_payload())
    fake_router = _FakeRunnerRouter(fake_runner)
    set_runner_router(fake_router)  # type: ignore[arg-type]

    resp = await client.get("/v1/sessions/5eca720dc2bc6cdc3a99028d7bd0f917/resources")

    assert resp.status_code == 404
    assert resp.json()["error"]["code"] == "not_found"
    assert not fake_router.resource_calls
    assert not fake_runner.calls


@pytest.mark.asyncio
async def test_list_session_resources_rejects_malformed_runner_response(
    client: httpx.AsyncClient,
) -> None:
    fake_runner = _FakeRunnerClient(
        payload={"object": "list", "data": [], "has_more": False},
    )
    set_runner_router(_FakeRunnerRouter(fake_runner))  # type: ignore[arg-type]

    resp = await client.get("/v1/sessions/79b22ebd2309e48fdeb450c65611d51b/resources")

    assert resp.status_code == 502
    assert resp.json()["detail"] == "runner session-resources endpoint returned malformed response"


@pytest.mark.asyncio
async def test_list_session_resources_missing_session_agent_returns_typed_410(
    client: httpx.AsyncClient,
) -> None:
    """A runner 410 ``session_agent_missing`` passes through typed, not as 502.

    The session's bound agent was deleted or rebound — a session-lifecycle
    condition the client resolves by recreating the agent or starting a new
    session. The list proxy re-derives the typed 410 from the runner body's
    error code instead of flattening the non-200 to a generic 502 gateway
    failure, so the public contract matches the runner's classification.
    """
    fake_runner = _FakeRunnerClient(
        responses={
            "/v1/sessions/79b22ebd2309e48fdeb450c65611d51b/resources": (
                410,
                {
                    "error": {
                        "code": "session_agent_missing",
                        "message": (
                            "session spec resolver: agent 'ag_gone' for "
                            "session 'conv_test' was not found"
                        ),
                    }
                },
            ),
        },
    )
    set_runner_router(_FakeRunnerRouter(fake_runner))  # type: ignore[arg-type]

    resp = await client.get("/v1/sessions/79b22ebd2309e48fdeb450c65611d51b/resources")

    assert resp.status_code == 410
    body = resp.json()
    assert body["error"]["code"] == "session_agent_missing"
    # The client-safe message must not leak the internal resolver text or
    # the raw agent id — matching the native-terminal payload's hygiene.
    message = body["error"]["message"]
    assert "session spec resolver" not in message
    assert "ag_gone" not in message
    assert "no longer exists" in message


@pytest.mark.asyncio
async def test_list_session_resources_local_fallback_lists_default(
    client: httpx.AsyncClient,
) -> None:
    resp = await client.get("/v1/sessions/5d29bee4350489d66feafecfebd94a97/resources")

    assert resp.status_code == 200
    body = resp.json()
    assert body["data"] == [
        {
            "id": DEFAULT_ENVIRONMENT_ID,
            "object": "session.resource",
            "type": "environment",
            "session_id": "5d29bee4350489d66feafecfebd94a97",
            "name": "Primary environment",
            "metadata": {
                "environment_type": "caller_process",
                "role": "primary",
            },
        }
    ]


@pytest.mark.asyncio
@pytest.mark.parametrize("stable_id", [None, "a" * 32, "private-invalid-id"])
async def test_claude_native_message_forwards_to_runner_without_persisting(
    client: httpx.AsyncClient,
    caplog: pytest.LogCaptureFixture,
    stable_id: str | None,
) -> None:
    """
    Claude-native web-chat input is runner injection, not Omnigent persistence.

    This fails if the route regresses to the legacy create-or-steer
    path, which would either start a duplicate Omnigent agent task or make
    the web UI render a non-terminal-originated user message.
    """
    fake_runner = _FakeRunnerClient(payload={})
    caplog.set_level(logging.INFO)
    set_runner_router(_FakeRunnerRouter(fake_runner))  # type: ignore[arg-type]
    set_runner_client(fake_runner)  # type: ignore[arg-type]

    resp = await client.post(
        "/v1/sessions/64a784c3aa907d1774f44313546947c6/events",
        json={
            "type": "message",
            "data": {
                "role": "user",
                **({"stable_id": stable_id} if stable_id is not None else {}),
                "content": [{"type": "input_text", "text": "hello claude"}],
            },
        },
    )

    assert resp.status_code == 202, resp.text
    # Native message bypass returns queued=True plus a pending-input id: the
    # message isn't persisted AP-side (the transcript forwarder is the single
    # writer), so the server records a pending-input entry for the optimistic
    # bubble and hands back its id (see pending_inputs.record).
    body = resp.json()
    assert body["queued"] is True
    assert body["pending_id"].startswith("pending_")
    assert fake_runner.calls == [
        ("POST", "/v1/sessions/64a784c3aa907d1774f44313546947c6/resources/terminals"),
        ("POST", "/v1/sessions/64a784c3aa907d1774f44313546947c6/events"),
    ]
    forwarded = fake_runner.post_json_calls[1][1]
    assert re.fullmatch(r"[0-9a-f]{32}", forwarded["delivery_attempt_id"])
    assert isinstance(forwarded["input_enqueued_at_ms"], int)
    assert forwarded["input_enqueued_at_ms"] > 0
    user_authored = forwarded.pop("user_authored")
    if stable_id is None:
        assert user_authored is False
    assert fake_runner.post_json_calls == [
        (
            "/v1/sessions/64a784c3aa907d1774f44313546947c6/resources/terminals",
            {
                "terminal": "claude",
                "session_key": "main",
                "ensure_native_terminal": True,
                "persist_resource_event": True,
            },
        ),
        (
            "/v1/sessions/64a784c3aa907d1774f44313546947c6/events",
            {
                "type": "message",
                "role": "user",
                "content": [{"type": "input_text", "text": "hello claude"}],
                "model": "claude-native-ui",
                "harness": "claude-native",
                # Forwarded so the runner resolves the harness spec on the
                # first message (before POST /v1/sessions caches it).
                "agent_id": "087b7cb7ac30abf4debfaa578d052ec6",
                "pending_id": body["pending_id"],
                "delivery_attempt_id": forwarded["delivery_attempt_id"],
                "input_enqueued_at_ms": forwarded["input_enqueued_at_ms"],
                **(
                    {"stable_id": stable_id, "input_stable_id": stable_id}
                    if stable_id == "a" * 32
                    else {}
                ),
            },
        ),
    ]
    received = [
        record
        for record in caplog.records
        if getattr(record, "event_name", None) == "native_input_received"
    ]
    assert len(received) == 1
    assert received[0].session_id == "64a784c3aa907d1774f44313546947c6"
    attrs = received[0].attributes
    assert attrs["input_received_at_ms"] <= forwarded["input_enqueued_at_ms"]
    assert attrs.get("input_stable_id") == (stable_id if stable_id == "a" * 32 else None)
    assert "hello claude" not in json.dumps(attrs)
    assert "private-invalid-id" not in json.dumps(attrs)
    lifecycle = [getattr(record, "event_name", None) for record in caplog.records]
    assert lifecycle.index("native_input_received") < lifecycle.index("native_input_enqueued")


@pytest.mark.asyncio
async def test_claude_native_assistant_message_rejected_not_forwarded(
    client: httpx.AsyncClient,
) -> None:
    """Only user messages are injectable into a claude-native terminal;
    an assistant-role message is rejected (400) before any runner call."""
    fake_runner = _FakeRunnerClient(payload={})
    set_runner_router(_FakeRunnerRouter(fake_runner))  # type: ignore[arg-type]
    set_runner_client(fake_runner)  # type: ignore[arg-type]

    resp = await client.post(
        "/v1/sessions/64a784c3aa907d1774f44313546947c6/events",
        json={
            "type": "message",
            "data": {
                "role": "assistant",
                "content": [{"type": "output_text", "text": "hi"}],
            },
        },
    )

    assert resp.status_code == 400, resp.text
    assert fake_runner.calls == [], f"nothing should reach runner; saw {fake_runner.calls!r}"


@pytest.mark.asyncio
async def test_claude_native_message_surfaces_runner_sse_failure(
    client: httpx.AsyncClient,
) -> None:
    """
    Runner SSE ``response.failed`` means terminal injection failed.

    This fails if the Omnigent route treats the runner's streaming HTTP 200
    as success while the harness reports that ``tmux send-keys`` did
    not deliver the message.
    """
    sse = (
        "event: response.failed\n"
        'data: {"type":"response.failed","error":{"message":"tmux target missing"}}\n\n'
    )
    fake_runner = _FakeRunnerClient(
        text_responses={
            "/v1/sessions/64a784c3aa907d1774f44313546947c6/events": (
                200,
                sse,
                {"content-type": "text/event-stream"},
            )
        }
    )
    set_runner_router(_FakeRunnerRouter(fake_runner))  # type: ignore[arg-type]
    set_runner_client(fake_runner)  # type: ignore[arg-type]

    resp = await client.post(
        "/v1/sessions/64a784c3aa907d1774f44313546947c6/events",
        json={
            "type": "message",
            "data": {
                "role": "user",
                "content": [{"type": "input_text", "text": "hello claude"}],
            },
        },
    )

    assert resp.status_code == 502, resp.text
    assert resp.json()["detail"] == (
        "Claude terminal message delivery failed: tmux target missing"
    )
    assert fake_runner.calls == [
        ("POST", "/v1/sessions/64a784c3aa907d1774f44313546947c6/resources/terminals"),
        ("POST", "/v1/sessions/64a784c3aa907d1774f44313546947c6/events"),
    ]


@pytest.mark.asyncio
async def test_claude_native_message_tunnel_close_mid_forward_returns_502(
    client: httpx.AsyncClient,
) -> None:
    """
    A WS-tunnel drop between terminal ensure and message forward is a 502.

    WSTunnelTransport raises bare ``ConnectionError`` — not an
    ``httpx.HTTPError`` — when the runner tunnel closes mid-request.
    Before this fix the exception escaped the forward's
    ``except httpx.HTTPError`` clause to the global catch-all and the
    client saw an opaque 500 ``internal_error``; it must map to the
    same 502 as any other transport failure on the forward leg.
    """
    fake_runner = _FakeRunnerClient(
        payload={},
        exc_paths={
            # Ensure (terminals POST) succeeds via the default payload;
            # only the message-forward leg drops the tunnel.
            "/v1/sessions/64a784c3aa907d1774f44313546947c6/events": ConnectionError(
                "tunnel closed before request completed"
            ),
        },
    )
    set_runner_router(_FakeRunnerRouter(fake_runner))  # type: ignore[arg-type]
    set_runner_client(fake_runner)  # type: ignore[arg-type]

    resp = await client.post(
        "/v1/sessions/64a784c3aa907d1774f44313546947c6/events",
        json={
            "type": "message",
            "data": {
                "role": "user",
                "content": [{"type": "input_text", "text": "hello claude"}],
            },
        },
    )

    # 502 is the designed transport-failure mapping; a 500 here means
    # the bare ConnectionError escaped to the catch-all again.
    assert resp.status_code == 502, resp.text
    assert resp.json()["detail"] == "Claude terminal message delivery failed"
    # Ensure ran (and passed) before the forward leg hit the drop.
    assert fake_runner.calls == [
        ("POST", "/v1/sessions/64a784c3aa907d1774f44313546947c6/resources/terminals"),
        ("POST", "/v1/sessions/64a784c3aa907d1774f44313546947c6/events"),
    ]


@pytest.mark.asyncio
async def test_native_subagent_terminal_boot_failure_wakes_parent(
    client: httpx.AsyncClient,
) -> None:
    """
    A native sub-agent's failed terminal boot must wake its parent.

    The parent's runner spawned this child and posted its first
    message; the native bypass returns HTTP 202 even when the
    terminal cannot boot, so the parent's ``spawn`` call sees success
    and parks a ``running`` work entry. No harness boots, so the Stop
    hook that drives the normal terminal-completion edge never fires.
    The route must therefore forward ``external_session_status: failed``
    (carrying the boot error as ``output``) to the child's runner,
    which maps it to ``mark_subagent_work_terminal(status="failed")``
    and wakes the parent. Without that forward the parent hangs
    forever and a retry of the same (agent, title) hits the busy guard.

    This fails (RED) if the failure path stops at
    ``_publish_status("failed")`` — which writes only the SSE / status
    cache — and omits the runner forward the normal completion path
    performs.
    """
    # The runner accepts the terminal-ensure POST with a definitive
    # 503 + structured error (e.g. the native CLI is missing), so
    # ``_ensure_native_terminal_ready`` returns ErrorData and the
    # bypass takes the terminal-failure branch.
    fake_runner = _FakeRunnerClient(
        responses={
            "/v1/sessions/01d6217454439d2ce8fdace0d4e089b2/resources/terminals": (
                503,
                {
                    "error": {
                        "code": "native_terminal_start_failed",
                        "message": "Native Claude requires the 'claude' CLI on PATH.",
                    }
                },
            ),
        }
    )
    set_runner_router(_FakeRunnerRouter(fake_runner))  # type: ignore[arg-type]
    set_runner_client(fake_runner)  # type: ignore[arg-type]

    resp = await client.post(
        "/v1/sessions/01d6217454439d2ce8fdace0d4e089b2/events",
        json={
            "type": "message",
            "data": {
                "role": "user",
                "content": [{"type": "input_text", "text": "review the PR"}],
            },
        },
    )

    # The route still acknowledges the message (202) — the failure is
    # reported to the parent out-of-band, not by failing this request.
    assert resp.status_code == 202, resp.text

    # Exactly two runner POSTs: the failed terminal-ensure, then the
    # parent-wake status forward. A third call, or the forward missing,
    # both indicate a regression.
    assert fake_runner.calls == [
        ("POST", "/v1/sessions/01d6217454439d2ce8fdace0d4e089b2/resources/terminals"),
        ("POST", "/v1/sessions/01d6217454439d2ce8fdace0d4e089b2/events"),
    ], f"expected ensure + status-forward; saw {fake_runner.calls!r}"

    # The second POST is the parent-wake edge. It must be a failed
    # external_session_status carrying the boot error as ``output`` so
    # the runner delivers the real cause into the parent's inbox
    # (runner: ``output or "...turn failed"``). Asserting the exact
    # payload proves the parent is notified — not left running forever.
    forward_url, forward_body = fake_runner.post_json_calls[-1]
    assert forward_url == "/v1/sessions/01d6217454439d2ce8fdace0d4e089b2/events"
    assert forward_body == {
        "type": "external_session_status",
        "data": {
            "status": "failed",
            "output": "Native Claude requires the 'claude' CLI on PATH.",
        },
    }


@pytest.mark.asyncio
async def test_native_subagent_terminal_boot_failure_answers_rejected_when_the_wake_cannot_land(
    client: httpx.AsyncClient,
    caplog: pytest.LogCaptureFixture,
) -> None:
    """
    A boot failure answers with its rejected turn even when the parent-wake forward can't land.

    The message is already stored as a failed turn when the forward runs, so a 503 would only
    invite the sender to resend it, and each resend would store it again. Here the
    terminal-ensure POST fails definitively (so the failure branch runs), and the
    status-forward POST raises a transport error (no runner reachable). The forward is still
    attempted, and its failure is logged.
    """
    fake_runner = _FakeRunnerClient(
        responses={
            "/v1/sessions/01d6217454439d2ce8fdace0d4e089b2/resources/terminals": (
                503,
                {
                    "error": {
                        "code": "native_terminal_start_failed",
                        "message": "Native Claude requires the 'claude' CLI on PATH.",
                    }
                },
            ),
        },
    )

    # Make only the status-forward POST fail at the transport layer.
    # The terminal-ensure POST must still return its canned 503 so the
    # failure branch is reached before the unreachable forward.
    original_post = fake_runner.post

    async def _post(url: str, *, json: Any = None, timeout: float | None = None) -> httpx.Response:
        """
        Forward to the canned client, but raise on the status forward.

        :param url: Request URL path.
        :param json: JSON body (an ``external_session_status`` edge on
            the forward POST).
        :param timeout: Request timeout (ignored).
        :returns: The canned response for non-forward POSTs.
        :raises httpx.ConnectError: On the parent-wake status forward.
        """
        if isinstance(json, dict) and json.get("type") == "external_session_status":
            fake_runner.post_json_calls.append((url, json))
            raise httpx.ConnectError("runner gone", request=httpx.Request("POST", url))
        return await original_post(url, json=json, timeout=timeout)

    fake_runner.post = _post  # type: ignore[method-assign]
    set_runner_router(_FakeRunnerRouter(fake_runner))  # type: ignore[arg-type]
    set_runner_client(fake_runner)  # type: ignore[arg-type]

    resp = await client.post(
        "/v1/sessions/01d6217454439d2ce8fdace0d4e089b2/events",
        json={
            "type": "message",
            "data": {
                "role": "user",
                "content": [{"type": "input_text", "text": "review the PR"}],
            },
        },
    )

    # The message was consumed into a failed turn, and the answer says so.
    assert resp.status_code == 202, resp.text
    assert resp.json()["rejected"] is True
    assert "wasn't told" in caplog.text
    # The forward was attempted on the child's events endpoint.
    assert (
        fake_runner.post_json_calls[-1][0]
        == "/v1/sessions/01d6217454439d2ce8fdace0d4e089b2/events"
    )
    assert fake_runner.post_json_calls[-1][1]["type"] == "external_session_status"
    assert fake_runner.post_json_calls[-1][1]["data"]["status"] == "failed"


# ── Phase 1b: typed collections & single-resource proxy tests ────


def _env_only_payload() -> dict[str, object]:
    """Runner response for GET /resources/environments."""
    return {
        "object": "list",
        "data": [
            {
                "id": DEFAULT_ENVIRONMENT_ID,
                "object": "session.resource",
                "type": "environment",
                "session_id": "79b22ebd2309e48fdeb450c65611d51b",
                "name": "Primary environment",
                "metadata": {"environment_type": "caller_process", "role": "primary"},
            },
        ],
        "first_id": DEFAULT_ENVIRONMENT_ID,
        "last_id": DEFAULT_ENVIRONMENT_ID,
        "has_more": False,
    }


def _single_resource_payload() -> dict[str, object]:
    """Runner response for GET /resources/{id}."""
    return {
        "id": DEFAULT_ENVIRONMENT_ID,
        "object": "session.resource",
        "type": "environment",
        "session_id": "79b22ebd2309e48fdeb450c65611d51b",
        "name": "Primary environment",
        "metadata": {"environment_type": "caller_process", "role": "primary"},
    }


@pytest.mark.asyncio
async def test_list_environments_proxies_to_runner(
    client: httpx.AsyncClient,
) -> None:
    """GET /resources/environments validates session then proxies."""
    fake_runner = _FakeRunnerClient(payload=_env_only_payload())
    set_runner_router(_FakeRunnerRouter(fake_runner))  # type: ignore[arg-type]

    resp = await client.get("/v1/sessions/79b22ebd2309e48fdeb450c65611d51b/resources/environments")

    assert resp.status_code == 200
    assert resp.json()["object"] == "list"
    assert fake_runner.calls == [
        ("GET", "/v1/sessions/79b22ebd2309e48fdeb450c65611d51b/resources/environments"),
    ]


@pytest.mark.asyncio
async def test_list_terminals_forwards_pagination_params_to_runner(
    client: httpx.AsyncClient,
) -> None:
    """GET /resources/terminals forwards order/limit to the runner.

    The web terminal tabs request ``order=asc`` so the session's own
    terminal (created first, e.g. claude-native's ``claude/main``)
    stays in the first tab slot; a proxy that drops the query string
    silently re-applies the runner's ``desc`` default and flips the tab
    order on every page refresh.
    """
    fake_runner = _FakeRunnerClient(payload={"object": "list", "data": []})
    set_runner_router(_FakeRunnerRouter(fake_runner))  # type: ignore[arg-type]

    resp = await client.get(
        "/v1/sessions/79b22ebd2309e48fdeb450c65611d51b/resources/terminals?order=asc&limit=1000&bogus=1",
    )

    assert resp.status_code == 200
    assert fake_runner.calls == [
        ("GET", "/v1/sessions/79b22ebd2309e48fdeb450c65611d51b/resources/terminals"),
    ]
    # Exactly the runner endpoint's supported pagination params are
    # forwarded; an unknown param (``bogus``) must be dropped so the
    # proxy can't be used to smuggle arbitrary query strings. A ``None``
    # here means the proxy dropped the whole query string — the
    # refresh-flips-tab-order regression.
    assert fake_runner.get_params == [{"order": "asc", "limit": "1000"}]


def _terminals_only_payload() -> dict[str, object]:
    return {
        "object": "list",
        "data": [
            {
                "id": "terminal_runner_s1",
                "object": "session.resource",
                "type": "terminal",
                "session_id": "79b22ebd2309e48fdeb450c65611d51b",
                "name": "runner:s1",
                "metadata": {
                    "terminal_name": "runner",
                    "session_key": "s1",
                    "running": True,
                },
            },
        ],
        "first_id": "terminal_runner_s1",
        "last_id": "terminal_runner_s1",
        "has_more": False,
    }


@pytest.mark.asyncio
async def test_list_terminals_adds_direct_attach_url_when_advertised(
    client: httpx.AsyncClient,
) -> None:
    """A runner-advertised loopback listener surfaces per-terminal URLs.

    Permissions are disabled in this harness (single-user mode), which
    the disclosure gate treats as owner — mirroring the relay's
    write-attach behavior.
    """
    fake_runner = _FakeRunnerClient(payload=_terminals_only_payload())
    set_runner_router(_FakeRunnerRouter(fake_runner))  # type: ignore[arg-type]
    set_runner_direct_attach_resolver(
        lambda conversation_id: DirectAttachEndpoint(port=54321, token="tok_abc")
    )

    resp = await client.get("/v1/sessions/79b22ebd2309e48fdeb450c65611d51b/resources/terminals")

    assert resp.status_code == 200
    (item,) = resp.json()["data"]
    assert item["metadata"]["direct_attach_url"] == (
        "ws://127.0.0.1:54321/v1/sessions/79b22ebd2309e48fdeb450c65611d51b"
        "/resources/terminals/terminal_runner_s1/attach?token=tok_abc"
    )


@pytest.mark.asyncio
async def test_list_terminals_without_resolver_leaves_payload_untouched(
    client: httpx.AsyncClient,
) -> None:
    fake_runner = _FakeRunnerClient(payload=_terminals_only_payload())
    set_runner_router(_FakeRunnerRouter(fake_runner))  # type: ignore[arg-type]

    resp = await client.get("/v1/sessions/79b22ebd2309e48fdeb450c65611d51b/resources/terminals")

    assert resp.status_code == 200
    (item,) = resp.json()["data"]
    assert "direct_attach_url" not in item["metadata"]


@pytest.mark.asyncio
async def test_list_terminals_without_runner_advert_leaves_payload_untouched(
    client: httpx.AsyncClient,
) -> None:
    """A resolver miss (runner offline / no listener) adds nothing."""
    fake_runner = _FakeRunnerClient(payload=_terminals_only_payload())
    set_runner_router(_FakeRunnerRouter(fake_runner))  # type: ignore[arg-type]
    set_runner_direct_attach_resolver(lambda conversation_id: None)

    resp = await client.get("/v1/sessions/79b22ebd2309e48fdeb450c65611d51b/resources/terminals")

    assert resp.status_code == 200
    (item,) = resp.json()["data"]
    assert "direct_attach_url" not in item["metadata"]


_DIRECT_ACCESS_SESSION = "79b22ebd2309e48fdeb450c65611d51b"
_DIRECT_ACCESS_URL = f"/v1/sessions/{_DIRECT_ACCESS_SESSION}/workspace/direct-access"
_DIRECT_ACCESS_KEY = "direct-access-test-key-0123456789abcdef"


def _offer_direct_access(
    app: FastAPI,
    monkeypatch: pytest.MonkeyPatch,
    *,
    flag: bool = True,
    host: bool = True,
    socket: bool = True,
    sandbox: str | None = "none",
) -> None:
    """Bind the canned session to a host; each keyword can break one precondition."""
    from omnigent.server.routes import sessions as sessions_module

    if flag:
        app.state.feature_flags = FeatureFlags(frozenset({Feature.WORKSPACE_DIRECT_ACCESS}))
    conv = app.state.test_conversation_store._conversations[_DIRECT_ACCESS_SESSION]
    conv.host_id = "host_direct"
    conv.workspace = "/workspace"
    if host:
        app.state.test_host_registry.register(
            conv.host_id,
            object(),  # type: ignore[arg-type]
            HostHelloFrame(
                version="0.1.0-test",
                frame_protocol_version=1,
                name="direct",
                workspace_socket="/tmp/omnigent-workspace-t/workspace.sock" if socket else None,
                workspace_token_key=_DIRECT_ACCESS_KEY if socket else None,
            ),
            owner=None,
        )
    spec = _direct_access_spec(sandbox)
    monkeypatch.setattr(sessions_module, "_load_agent_spec_for_session", lambda *_: spec)


def _direct_access_spec(sandbox: str | None) -> Any:
    """An agent spec that is unconfined for ``"none"`` and confined for ``None``."""
    from omnigent.inner.datamodel import OSEnvSandboxSpec, OSEnvSpec
    from omnigent.spec.types import AgentSpec

    os_env = OSEnvSpec(sandbox=OSEnvSandboxSpec(type=sandbox) if sandbox else None)
    return AgentSpec(spec_version=1, os_env=os_env)


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("child_sandbox", "status"), [("none", 200), (None, 404)], ids=["unconfined", "confined"]
)
async def test_direct_access_for_a_hostless_child_uses_its_own_workspace_and_sandbox(
    app: FastAPI,
    client: httpx.AsyncClient,
    monkeypatch: pytest.MonkeyPatch,
    child_sandbox: str | None,
    status: int,
) -> None:
    """A sub-agent runs on its parent's host but keeps its own workspace and spec."""
    import dataclasses

    from omnigent.server.routes import sessions as sessions_module

    _offer_direct_access(app, monkeypatch)
    conversations = app.state.test_conversation_store._conversations
    parent = conversations[_DIRECT_ACCESS_SESSION]
    child = dataclasses.replace(
        parent,
        id="child_session",
        kind="sub_agent",
        parent_conversation_id=parent.id,
        root_conversation_id=parent.id,
        host_id=None,
        workspace="/workspace/child",
    )
    conversations[child.id] = child
    specs = {parent.id: _direct_access_spec("none"), child.id: _direct_access_spec(child_sandbox)}
    monkeypatch.setattr(
        sessions_module, "_load_agent_spec_for_session", lambda conv, *_: specs[conv.id]
    )

    resp = await client.post(f"/v1/sessions/{child.id}/workspace/direct-access")

    assert resp.status_code == status, resp.text
    if status == 200:
        grant = verify_token(_DIRECT_ACCESS_KEY, resp.json()["token"], host_id="host_direct")
        assert grant == WorkspaceGrant(session_id=child.id, workspace="/workspace/child")


@pytest.mark.asyncio
async def test_direct_access_gives_the_owner_a_token_the_host_accepts(
    app: FastAPI, client: httpx.AsyncClient, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Single-user mode is owner mode; the token names this session's workspace."""
    _offer_direct_access(app, monkeypatch)

    resp = await client.post(_DIRECT_ACCESS_URL)

    assert resp.status_code == 200, resp.text
    body = resp.json()
    assert body["host_id"] == "host_direct"
    assert body["socket_path"] == "/tmp/omnigent-workspace-t/workspace.sock"
    assert verify_token(_DIRECT_ACCESS_KEY, body["token"], host_id="host_direct") == (
        WorkspaceGrant(session_id=_DIRECT_ACCESS_SESSION, workspace="/workspace")
    )
    assert 0 < body["expires_at"] - time.time() <= TOKEN_TTL_S


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "broken",
    [{"flag": False}, {"host": False}, {"socket": False}, {"sandbox": None}],
    ids=["flag-off", "host-offline", "host-without-socket", "confined-session"],
)
async def test_direct_access_refuses_when_a_precondition_fails(
    app: FastAPI,
    client: httpx.AsyncClient,
    monkeypatch: pytest.MonkeyPatch,
    broken: dict[str, Any],
) -> None:
    """Every refusal is a 404, so the client keeps using the server route."""
    _offer_direct_access(app, monkeypatch, **broken)

    resp = await client.post(_DIRECT_ACCESS_URL)

    assert resp.status_code == 404, resp.text
    assert "token" not in resp.text


@pytest.mark.asyncio
async def test_direct_access_readdresses_a_host_on_another_replica(
    app: FastAPI, client: httpx.AsyncClient, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A host live on another replica gets the wrong-replica retry signal, not a 404."""
    from types import SimpleNamespace

    from omnigent.errors import WrongReplicaError

    _offer_direct_access(app, monkeypatch, host=False)
    app.state.host_store = SimpleNamespace(get_host=lambda _host_id: object())
    monkeypatch.setattr(
        "omnigent.server.routes.sessions.routes_resources.host_absent_error",
        lambda _host: WrongReplicaError("host is on another replica", host_id="host_direct"),
    )

    resp = await client.post(_DIRECT_ACCESS_URL)

    assert resp.status_code == 400, resp.text
    assert resp.json()["error"]["code"] == "wrong_replica"


@pytest.mark.asyncio
async def test_list_environments_rejects_unknown_session(
    client: httpx.AsyncClient,
) -> None:
    """GET /resources/environments 404s for nonexistent session."""
    fake_runner = _FakeRunnerClient(payload=_env_only_payload())
    set_runner_router(_FakeRunnerRouter(fake_runner))  # type: ignore[arg-type]

    resp = await client.get("/v1/sessions/5eca720dc2bc6cdc3a99028d7bd0f917/resources/environments")

    assert resp.status_code == 404
    assert not fake_runner.calls


@pytest.mark.asyncio
async def test_get_resource_by_id_proxies_to_runner(
    client: httpx.AsyncClient,
) -> None:
    """GET /resources/{id} validates session then proxies."""
    fake_runner = _FakeRunnerClient(payload=_single_resource_payload())
    set_runner_router(_FakeRunnerRouter(fake_runner))  # type: ignore[arg-type]

    resp = await client.get(
        f"/v1/sessions/79b22ebd2309e48fdeb450c65611d51b/resources/{DEFAULT_ENVIRONMENT_ID}"
    )

    assert resp.status_code == 200
    assert resp.json()["id"] == DEFAULT_ENVIRONMENT_ID
    assert fake_runner.calls == [
        (
            "GET",
            f"/v1/sessions/79b22ebd2309e48fdeb450c65611d51b/resources/{DEFAULT_ENVIRONMENT_ID}",
        ),
    ]


@pytest.mark.asyncio
async def test_get_resource_by_id_404_from_runner(
    client: httpx.AsyncClient,
) -> None:
    """GET /resources/{id} surfaces runner 404."""
    fake_runner = _FakeRunnerClient(
        responses={
            "/v1/sessions/79b22ebd2309e48fdeb450c65611d51b/resources/nonexistent": (
                404,
                {"error": {"code": "not_found", "message": "Resource 'nonexistent' not found"}},
            ),
        },
    )
    set_runner_router(_FakeRunnerRouter(fake_runner))  # type: ignore[arg-type]

    resp = await client.get("/v1/sessions/79b22ebd2309e48fdeb450c65611d51b/resources/nonexistent")

    assert resp.status_code == 404
    assert resp.json()["error"]["code"] == "not_found"


@pytest.mark.asyncio
async def test_get_resource_by_id_missing_session_agent_returns_typed_410(
    client: httpx.AsyncClient,
) -> None:
    """A runner 410 ``session_agent_missing`` passes through typed, not as 502.

    The session's bound agent was deleted or rebound — a session-lifecycle
    condition the client resolves by recreating the agent or starting a new
    session. The GET proxy re-derives the typed 410 from the runner body's
    error code instead of flattening the non-200 to a generic 502 gateway
    failure, so the public contract matches the runner's classification.
    """
    fake_runner = _FakeRunnerClient(
        responses={
            "/v1/sessions/79b22ebd2309e48fdeb450c65611d51b/resources/env_gone": (
                410,
                {
                    "error": {
                        "code": "session_agent_missing",
                        "message": (
                            "session spec resolver: agent 'ag_gone' for "
                            "session 'conv_test' was not found"
                        ),
                    }
                },
            ),
        },
    )
    set_runner_router(_FakeRunnerRouter(fake_runner))  # type: ignore[arg-type]

    resp = await client.get("/v1/sessions/79b22ebd2309e48fdeb450c65611d51b/resources/env_gone")

    assert resp.status_code == 410
    body = resp.json()
    assert body["error"]["code"] == "session_agent_missing"
    # The client-safe message must not leak the internal resolver text or
    # the raw agent id — matching the native-terminal payload's hygiene.
    message = body["error"]["message"]
    assert "session spec resolver" not in message
    assert "ag_gone" not in message
    assert "no longer exists" in message


@pytest.mark.asyncio
async def test_get_resource_by_id_404_with_non_mapping_body(
    client: httpx.AsyncClient,
) -> None:
    """A malformed runner 404 uses the default not-found message."""
    fake_runner = _FakeRunnerClient(payload=["not", "an", "object"], status_code=404)
    set_runner_router(_FakeRunnerRouter(fake_runner))  # type: ignore[arg-type]

    resp = await client.get("/v1/sessions/79b22ebd2309e48fdeb450c65611d51b/resources/nonexistent")

    assert resp.status_code == 404
    assert resp.json()["error"]["message"] == "Resource not found"


@pytest.mark.asyncio
async def test_get_resource_by_id_rejects_invalid_runner_json(
    client: httpx.AsyncClient,
) -> None:
    """Malformed runner JSON becomes a controlled 502."""
    path = "/v1/sessions/79b22ebd2309e48fdeb450c65611d51b/resources/bad-json"
    fake_runner = _FakeRunnerClient(
        text_responses={path: (200, "not-json", {"content-type": "application/json"})}
    )
    set_runner_router(_FakeRunnerRouter(fake_runner))  # type: ignore[arg-type]

    resp = await client.get(path)

    assert resp.status_code == 502
    assert resp.json()["detail"] == "runner resource endpoint returned invalid JSON"


@pytest.mark.asyncio
async def test_get_resource_by_id_rejects_non_mapping_runner_json(
    client: httpx.AsyncClient,
) -> None:
    """Valid non-object runner JSON becomes a distinct controlled 502."""
    fake_runner = _FakeRunnerClient(payload=["not", "an", "object"])
    set_runner_router(_FakeRunnerRouter(fake_runner))  # type: ignore[arg-type]

    resp = await client.get("/v1/sessions/79b22ebd2309e48fdeb450c65611d51b/resources/non-object")

    assert resp.status_code == 502
    assert resp.json()["detail"] == "runner resource endpoint returned non-object JSON"


@pytest.mark.asyncio
async def test_workspace_git_status_failure_reaches_client_as_detail(
    client: httpx.AsyncClient,
) -> None:
    """The web Changes and diff views read this 502 ``detail`` to explain the failure."""
    reason = "git status timed out after 30.0s"
    fake_runner = _FakeRunnerClient(
        payload={"error": {"code": "git_status_failed", "message": reason}}, status_code=500
    )
    set_runner_router(_FakeRunnerRouter(fake_runner))  # type: ignore[arg-type]

    resp = await client.get(
        "/v1/sessions/79b22ebd2309e48fdeb450c65611d51b/resources/environments/default/changes"
    )

    assert resp.status_code == 502, resp.text
    assert resp.json() == {"detail": reason}


@pytest.fixture
def bash_terminal_spec(monkeypatch: pytest.MonkeyPatch) -> None:
    """Resolve the session's agent spec to one declaring a ``bash`` terminal.

    The terminal-create route gates user-initiated creates on the
    names in the spec's ``terminals:`` block. These route tests run
    with a stub agent store (no real bundle to load), so the module's
    spec loader is patched to return a minimal spec declaring
    ``bash`` — the name the create tests request.

    :param monkeypatch: Pytest monkeypatch fixture.
    :returns: None.
    """
    from omnigent.inner.datamodel import TerminalEnvSpec
    from omnigent.server.routes import sessions as sessions_module
    from omnigent.spec.types import AgentSpec

    spec = AgentSpec(spec_version=1, terminals={"bash": TerminalEnvSpec(command="bash")})
    monkeypatch.setattr(
        sessions_module,
        "_load_agent_spec_for_session",
        lambda conv, agent_store: spec,
    )


@pytest.fixture
def bash_only_native_host(app: FastAPI, monkeypatch: pytest.MonkeyPatch) -> None:
    """Bind the canned session to a native spec on a bash-only host."""
    from omnigent.inner.datamodel import TerminalEnvSpec
    from omnigent.server.routes import sessions as sessions_module
    from omnigent.spec.types import AgentSpec

    session_id = "79b22ebd2309e48fdeb450c65611d51b"
    conv = app.state.test_conversation_store._conversations[session_id]
    conv.host_id = "host_bash_only"
    conv.workspace = "/workspace"
    app.state.test_host_registry.register(
        conv.host_id,
        object(),  # type: ignore[arg-type]
        HostHelloFrame(
            version="0.1.0-test",
            frame_protocol_version=1,
            name="bash-only",
            interactive_shells=["bash"],
        ),
        owner=None,
    )
    spec = AgentSpec(
        spec_version=1,
        name=CLAUDE_NATIVE_AGENT_NAME,
        terminals={"zsh": TerminalEnvSpec(command="zsh")},
    )
    monkeypatch.setattr(
        sessions_module,
        "_load_agent_spec_for_session",
        lambda conv, agent_store: spec,
    )


@pytest.mark.asyncio
async def test_create_terminal_proxies_to_runner(
    client: httpx.AsyncClient,
    bash_terminal_spec: None,
) -> None:
    """POST /resources/terminals validates session then proxies."""
    terminal_resource = {
        "id": "terminal_bash_s1",
        "object": "session.resource",
        "type": "terminal",
        "session_id": "79b22ebd2309e48fdeb450c65611d51b",
        "name": "bash:s1",
        "environment": DEFAULT_ENVIRONMENT_ID,
        "metadata": {
            "terminal_name": "bash",
            "session_key": "s1",
            "running": True,
        },
    }
    fake_runner = _FakeRunnerClient(payload=terminal_resource)
    set_runner_router(_FakeRunnerRouter(fake_runner))  # type: ignore[arg-type]

    with capture_debug_rows("server") as rows:
        resp = await client.post(
            "/v1/sessions/79b22ebd2309e48fdeb450c65611d51b/resources/terminals",
            json={"terminal": "bash", "session_key": "s1"},
        )

    assert resp.status_code == 200
    assert resp.json()["id"] == "terminal_bash_s1"
    assert fake_runner.calls == [
        ("POST", "/v1/sessions/79b22ebd2309e48fdeb450c65611d51b/resources/terminals"),
    ]
    (finished,) = [row for row in rows if row["event_name"] == "terminal_create_finished"]
    attributes = cast(dict[str, str], finished["attributes"])
    assert finished["session_id"] == "79b22ebd2309e48fdeb450c65611d51b"
    assert attributes["terminal"] == "bash"
    assert attributes["status_code"] == "200"
    for stage in ("authorize_ms", "ensure_runner_ms", "runner_launch_ms", "total_ms"):
        assert int(attributes[stage]) >= 0


@pytest.mark.asyncio
async def test_create_terminal_uses_native_host_shell_inventory(
    client: httpx.AsyncClient,
    bash_only_native_host: None,
) -> None:
    """A native host shell is allowed even when the baked spec differs."""
    terminal_resource = {
        "id": "terminal_bash_s1",
        "object": "session.resource",
        "type": "terminal",
        "session_id": "79b22ebd2309e48fdeb450c65611d51b",
        "name": "bash:s1",
        "environment": DEFAULT_ENVIRONMENT_ID,
        "metadata": {
            "terminal_name": "bash",
            "session_key": "s1",
            "running": True,
        },
    }
    fake_runner = _FakeRunnerClient(payload=terminal_resource)
    set_runner_router(_FakeRunnerRouter(fake_runner))  # type: ignore[arg-type]

    resp = await client.post(
        "/v1/sessions/79b22ebd2309e48fdeb450c65611d51b/resources/terminals",
        json={"terminal": "bash", "session_key": "s1"},
    )

    assert resp.status_code == 200, resp.text
    assert fake_runner.calls == [
        ("POST", "/v1/sessions/79b22ebd2309e48fdeb450c65611d51b/resources/terminals"),
    ]


@pytest.mark.asyncio
async def test_create_terminal_rejects_shell_absent_from_native_host(
    client: httpx.AsyncClient,
    bash_only_native_host: None,
) -> None:
    """A shell baked on the server cannot be launched on a host lacking it."""
    fake_runner = _FakeRunnerClient(payload={})
    set_runner_router(_FakeRunnerRouter(fake_runner))  # type: ignore[arg-type]

    resp = await client.post(
        "/v1/sessions/79b22ebd2309e48fdeb450c65611d51b/resources/terminals",
        json={"terminal": "zsh", "session_key": "s1"},
    )

    assert resp.status_code == 400
    assert "bash" in resp.json()["error"]["message"]
    assert fake_runner.calls == []


@pytest.mark.asyncio
async def test_create_terminal_rejected_without_agent_terminal_access(
    client: httpx.AsyncClient,
) -> None:
    """User creates are rejected when the agent declares no terminals.

    The stub agent store resolves no agent, so the session has no
    spec and therefore no ``terminals:`` block — the iff gate must
    refuse the create instead of letting the runner synthesize an
    arbitrary terminal the agent can't see or manage.
    """
    fake_runner = _FakeRunnerClient(payload={})
    set_runner_router(_FakeRunnerRouter(fake_runner))  # type: ignore[arg-type]

    resp = await client.post(
        "/v1/sessions/79b22ebd2309e48fdeb450c65611d51b/resources/terminals",
        json={"terminal": "bash", "session_key": "s1"},
    )

    assert resp.status_code == 400
    assert resp.json()["error"]["code"] == "invalid_input"
    # The gate fired BEFORE the proxy — a recorded call here means an
    # unauthorized launch reached the runner despite the 400.
    assert fake_runner.calls == []


@pytest.mark.asyncio
async def test_create_terminal_rejected_for_undeclared_name(
    client: httpx.AsyncClient,
    bash_terminal_spec: None,
) -> None:
    """User creates must request a terminal name declared by the spec.

    The agent declares only ``bash``; requesting ``zsh`` would hit the
    runner's synthesize-from-body path, producing a terminal outside
    the operator-declared set — the gate must refuse it.
    """
    fake_runner = _FakeRunnerClient(payload={})
    set_runner_router(_FakeRunnerRouter(fake_runner))  # type: ignore[arg-type]

    resp = await client.post(
        "/v1/sessions/79b22ebd2309e48fdeb450c65611d51b/resources/terminals",
        json={"terminal": "zsh", "session_key": "s1"},
    )

    assert resp.status_code == 400
    body = resp.json()
    assert body["error"]["code"] == "invalid_input"
    # The message names the declared set so a UI/user can self-correct.
    assert "bash" in body["error"]["message"]
    assert fake_runner.calls == []


class _OldCatalogBackend:
    """A reaped pane's old app-server: a catalog request waits, then answers late."""

    def __init__(self, late_answer: int) -> None:
        self.answer = asyncio.Event()
        self.late_answer = late_answer

    async def get(self, url: str, timeout: float = 5.0) -> httpx.Response:
        await self.answer.wait()
        if self.late_answer == 200:
            return httpx.Response(
                200,
                json={
                    "models": [
                        {"id": "old-model", "model": "databricks-old", "displayName": "Old"}
                    ]
                },
            )
        return httpx.Response(503, json={"error": "refused"})


class _LiveCatalogBackend:
    """A re-created pane's app-server: a catalog request answers one model."""

    async def get(self, url: str, timeout: float = 5.0) -> httpx.Response:
        return httpx.Response(
            200,
            json={
                "models": [{"id": "gpt-5.4", "model": "databricks-gpt-5-4", "displayName": "GPT"}]
            },
        )


def _codex_conv(session_id: str) -> Conversation:
    """A codex-native session row, for the snapshot path's catalog fetch."""
    from omnigent.server.routes import sessions as _mod

    return Conversation(
        id=session_id,
        created_at=1,
        updated_at=1,
        root_conversation_id=session_id,
        labels={_mod._CLAUDE_NATIVE_WRAPPER_LABEL_KEY: _mod._CODEX_NATIVE_WRAPPER_LABEL_VALUE},
    )


async def _catalog_fetch_on_the_old_backend(
    monkeypatch: pytest.MonkeyPatch, session_id: str, late_answer: int
) -> tuple[_OldCatalogBackend, asyncio.Task[None]]:
    """
    A reaped pane's session: a catalog fetch is still waiting on the old app-server,
    and an earlier failure's hold is still up. The clock doesn't move.
    """
    from omnigent.server.routes import sessions as _mod
    from omnigent.server.routes._sessions import helpers as _helpers

    monkeypatch.setattr(_helpers, "_model_options_hold_clock", lambda: 1000.0)
    monkeypatch.setattr(_mod, "_MODEL_OPTIONS_RETRY_DELAYS_S", ())
    _helpers._model_options_failure_hold.clear()
    _helpers._model_options_inflight.clear()
    _helpers._model_options_cache.pop(session_id, None)
    old = _OldCatalogBackend(late_answer)
    await _mod._fetch_model_options(old, session_id, _codex_conv(session_id))  # type: ignore[arg-type]
    fetch = _helpers._model_options_inflight[session_id]
    _helpers._hold_model_options_after_failure(session_id)
    assert _helpers._model_options_held(session_id)
    await asyncio.sleep(0)  # its request is now waiting on the old app-server
    return old, fetch


async def _assert_the_new_pane_is_asked_at_once(
    session_id: str, old: _OldCatalogBackend, old_fetch: asyncio.Task[None]
) -> None:
    """The next fetch asks the new pane at once; the old fetch's late answer changes nothing."""
    from omnigent.server.routes import sessions as _mod
    from omnigent.server.routes._sessions import helpers as _helpers

    assert not _helpers._model_options_held(session_id)
    await _mod._fetch_model_options(_LiveCatalogBackend(), session_id, _codex_conv(session_id))  # type: ignore[arg-type]
    new_fetch = _helpers._model_options_inflight[session_id]
    assert new_fetch is not old_fetch
    await new_fetch
    assert [option["id"] for option in _helpers._model_options_cache[session_id]] == ["gpt-5.4"]
    old.answer.set()
    await old_fetch
    await asyncio.sleep(0)
    assert not _helpers._model_options_held(session_id)
    assert [option["id"] for option in _helpers._model_options_cache[session_id]] == ["gpt-5.4"]
    _helpers._model_options_cache.pop(session_id, None)


@pytest.mark.asyncio
@pytest.mark.parametrize("late_answer", [503, 200])
async def test_a_recreated_native_pane_clears_the_model_options_hold(
    client: httpx.AsyncClient, monkeypatch: pytest.MonkeyPatch, late_answer: int
) -> None:
    """A native pane re-created on the same runner gets its catalog asked for at once.

    A reaped pane's dead app-server left a failure hold, and a catalog fetch may still be
    waiting on the old app-server. Neither may hold the picker off once the pane is back,
    and that fetch's late answer mustn't replace the new pane's catalog.
    """
    session_id = "79b22ebd2309e48fdeb450c65611d51b"
    old, old_fetch = await _catalog_fetch_on_the_old_backend(monkeypatch, session_id, late_answer)
    terminal_resource = {
        "id": "terminal_codex_main",
        "object": "session.resource",
        "type": "terminal",
        "session_id": session_id,
        "name": "codex:main",
        "metadata": {"terminal_name": "codex", "session_key": "main", "running": True},
    }
    set_runner_router(_FakeRunnerRouter(_FakeRunnerClient(payload=terminal_resource)))  # type: ignore[arg-type]

    resp = await client.post(
        f"/v1/sessions/{session_id}/resources/terminals",
        json={"terminal": "codex", "session_key": "main", "ensure_native_terminal": True},
    )

    assert resp.status_code == 200
    await _assert_the_new_pane_is_asked_at_once(session_id, old, old_fetch)


@pytest.mark.asyncio
async def test_create_terminal_native_bootstrap_exempt_from_gate(
    client: httpx.AsyncClient,
) -> None:
    """``ensure_native_terminal`` requests bypass the declared-name gate.

    The ``omnigent claude`` / ``codex`` wrappers launch the session's
    own CLI terminal under undeclared names (``"claude"`` /
    ``"codex"``); gating them would break every native session boot.
    No spec resolves here (stub agent store), so a recorded proxy call
    proves the exemption — without it this request would 400 like the
    ungated test above.
    """
    terminal_resource = {
        "id": "terminal_claude_main",
        "object": "session.resource",
        "type": "terminal",
        "session_id": "79b22ebd2309e48fdeb450c65611d51b",
        "name": "claude:main",
        "metadata": {"terminal_name": "claude", "session_key": "main", "running": True},
    }
    fake_runner = _FakeRunnerClient(payload=terminal_resource)
    set_runner_router(_FakeRunnerRouter(fake_runner))  # type: ignore[arg-type]

    resp = await client.post(
        "/v1/sessions/79b22ebd2309e48fdeb450c65611d51b/resources/terminals",
        json={"terminal": "claude", "session_key": "main", "ensure_native_terminal": True},
    )

    assert resp.status_code == 200
    assert resp.json()["id"] == "terminal_claude_main"
    assert fake_runner.calls == [
        ("POST", "/v1/sessions/79b22ebd2309e48fdeb450c65611d51b/resources/terminals"),
    ]


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "body",
    [
        # Marker with an arbitrary terminal name: the bootstrap shape
        # is claude/codex only.
        pytest.param(
            {"terminal": "zsh", "session_key": "main", "bridge_inject_dir": True},
            id="bridge-inject-arbitrary-name",
        ),
        # Marker with the right name but a non-main session key: the
        # wrappers only ever bootstrap the session's own main terminal.
        pytest.param(
            {"terminal": "claude", "session_key": "s2", "ensure_native_terminal": True},
            id="ensure-non-main-key",
        ),
    ],
)
async def test_create_terminal_bootstrap_markers_do_not_bypass_gate_for_other_shapes(
    client: httpx.AsyncClient,
    body: dict[str, Any],
) -> None:
    """Client-controlled markers can't skip the gate for arbitrary launches.

    The exemption markers ride the JSON body, so any LEVEL_EDIT caller
    can set them. Without the claude/codex + main narrowing, a caller
    could launch ANY terminal name (with bridge injection) on a
    no-terminal-access agent just by adding the flag — the W5
    operator-restriction bypass flagged in review. No spec resolves
    here (stub agent store), so a 400 with no recorded runner call
    proves the marker alone no longer opens the gate.
    """
    fake_runner = _FakeRunnerClient(payload={})
    set_runner_router(_FakeRunnerRouter(fake_runner))  # type: ignore[arg-type]

    resp = await client.post(
        "/v1/sessions/79b22ebd2309e48fdeb450c65611d51b/resources/terminals",
        json=body,
    )

    assert resp.status_code == 400
    assert resp.json()["error"]["code"] == "invalid_input"
    # Gate fired before the proxy — a recorded call means the marker
    # bypassed the gate and the unauthorized launch reached the runner.
    assert fake_runner.calls == []


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("runner_hint", "retry_after"),
    [
        pytest.param(1, "1", id="short-hint"),
        pytest.param(None, "60", id="no-hint"),
    ],
)
async def test_create_terminal_passes_a_rate_limited_launchs_wait_on(
    client: httpx.AsyncClient,
    bash_terminal_spec: None,
    monkeypatch: pytest.MonkeyPatch,
    runner_hint: float | None,
    retry_after: str,
) -> None:
    """A runner's rate-limited launch becomes a 429 carrying the limit's own wait.

    This module's app has a stand-in error handler, so the test checks the error the
    route raises and what the server's own handler makes of it.

    :param runner_hint: The ``retry_after_s`` in the runner's error, if any.
    :param retry_after: The ``Retry-After`` the server's handler should send.
    :returns: None.
    """
    from omnigent.errors import RateLimitedError
    from omnigent.server.app import _rate_limited_retry_after_s
    from omnigent.server.routes.sessions import routes_resources

    raised: list[RateLimitedError] = []

    class _Recorded(RateLimitedError):
        def __init__(self, message: str, **kwargs: Any) -> None:
            super().__init__(message, **kwargs)
            raised.append(self)

    monkeypatch.setattr(routes_resources, "RateLimitedError", _Recorded)
    path = "/v1/sessions/79b22ebd2309e48fdeb450c65611d51b/resources/terminals"
    error: dict[str, Any] = {
        "code": ErrorCode.RATE_LIMITED,
        "message": "Native Codex terminal couldn't start: rate limited by the server.",
    }
    if runner_hint is not None:
        error["retry_after_s"] = runner_hint
    fake_runner = _FakeRunnerClient(responses={path: (429, {"error": error})})
    set_runner_router(_FakeRunnerRouter(fake_runner))  # type: ignore[arg-type]

    resp = await client.post(path, json={"terminal": "bash", "session_key": "s1"})

    assert resp.status_code == 429
    assert resp.json()["error"]["code"] == ErrorCode.RATE_LIMITED
    (exc,) = raised
    assert exc.retry_after_s == runner_hint
    assert str(_rate_limited_retry_after_s(exc)) == retry_after


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "runner_status,runner_payload,expected_status,expected_code,expected_message",
    [
        # Runner returns its own error body (the common case: tunnel
        # dropped mid-launch, runner reports offline). The runner's code
        # drives the HTTP status, and its message is surfaced verbatim.
        (
            503,
            {
                "error": {
                    "code": ErrorCode.RUNNER_UNAVAILABLE,
                    "message": "tunnel closed before request completed",
                }
            },
            503,
            ErrorCode.RUNNER_UNAVAILABLE,
            "tunnel closed before request completed",
        ),
        # Runner returns an error with no body — fall back to
        # INTERNAL_ERROR (→500) and a message carrying the raw status.
        (
            500,
            {},
            500,
            ErrorCode.INTERNAL_ERROR,
            "Terminal launch failed (runner returned HTTP 500)",
        ),
    ],
)
async def test_create_terminal_surfaces_runner_error_without_crashing(
    client: httpx.AsyncClient,
    bash_terminal_spec: None,
    runner_status: int,
    runner_payload: dict[str, Any],
    expected_status: int,
    expected_code: str,
    expected_message: str,
) -> None:
    """A runner ``>=400`` on terminal launch yields a clean error, not a 500 crash.

    Regression for the masking bug at ``create_session_terminal``: it built
    ``OmnigentError(..., http_status=status)``, but ``OmnigentError``
    has no ``http_status`` arg (it is a derived property), so any runner
    error turned into an unhandled ``TypeError`` instead of a legible error.
    With the bug present, ``client.post`` below raises ``TypeError`` rather
    than returning a response, so this test errors out — the failure signal.

    :param runner_status: HTTP status the fake runner returns for the
        terminal-launch proxy POST, e.g. ``503``.
    :param runner_payload: JSON body the fake runner returns, e.g.
        ``{"error": {"code": "runner_unavailable", "message": "..."}}``.
    :param expected_status: HTTP status the route should surface (derived
        from the error code), e.g. ``503``.
    :param expected_code: Machine-readable error code the route should
        surface, e.g. ``"runner_unavailable"``.
    :param expected_message: The human-readable message the route should
        surface.
    :returns: None.
    """
    path = "/v1/sessions/79b22ebd2309e48fdeb450c65611d51b/resources/terminals"
    fake_runner = _FakeRunnerClient(responses={path: (runner_status, runner_payload)})
    set_runner_router(_FakeRunnerRouter(fake_runner))  # type: ignore[arg-type]

    with capture_debug_rows("server") as rows:
        resp = await client.post(path, json={"terminal": "bash", "session_key": "s1"})

    # A failed launch still records its timing, with the runner's status.
    (finished,) = [row for row in rows if row["event_name"] == "terminal_create_finished"]
    assert int(cast(dict[str, str], finished["attributes"])["status_code"]) >= 400
    # http_status is derived from the surfaced code; 503 here proves the
    # runner's ``runner_unavailable`` propagated (a 500 would mean it was
    # masked by the old TypeError path or a generic internal error).
    assert resp.status_code == expected_status
    body = resp.json()
    # The runner's own code/message reach the client unchanged — proves the
    # error was surfaced, not swallowed or replaced by a generic 500.
    assert body["error"]["code"] == expected_code
    assert body["error"]["message"] == expected_message
    # The launch failed, so no resource-created event/resource is returned.
    assert "id" not in body
    # The proxy POST was actually attempted before the error was raised.
    assert fake_runner.calls == [("POST", path)]


@pytest.mark.asyncio
async def test_sign_in_link_proxies_to_runner(
    client: httpx.AsyncClient,
) -> None:
    """GET /sign-in-link validates the session, then asks the runner for the live prompt."""
    path = "/v1/sessions/79b22ebd2309e48fdeb450c65611d51b/sign-in-link"
    payload = {
        "pending": True,
        "url": "https://signin.example.com/device",
        "code": "HQ7M-2KPD",
        "terminal_id": "terminal_claude_main",
    }
    fake_runner = _FakeRunnerClient(responses={path: (200, payload)})
    set_runner_router(_FakeRunnerRouter(fake_runner))  # type: ignore[arg-type]

    resp = await client.get(path)

    assert resp.status_code == 200
    assert resp.json() == payload
    assert fake_runner.calls == [("GET", path)]


@pytest.mark.asyncio
async def test_delete_terminal_proxies_to_runner(
    client: httpx.AsyncClient,
) -> None:
    """DELETE /resources/terminals/{id} validates session then proxies."""
    deletion = {
        "id": "terminal_bash_s1",
        "object": "session.resource.deleted",
        "deleted": True,
    }
    fake_runner = _FakeRunnerClient(payload=deletion)
    set_runner_router(_FakeRunnerRouter(fake_runner))  # type: ignore[arg-type]

    resp = await client.delete(
        "/v1/sessions/79b22ebd2309e48fdeb450c65611d51b/resources/terminals/terminal_bash_s1",
    )

    assert resp.status_code == 200
    assert resp.json()["deleted"] is True
    assert fake_runner.calls == [
        (
            "DELETE",
            "/v1/sessions/79b22ebd2309e48fdeb450c65611d51b/resources/terminals/terminal_bash_s1",
        ),
    ]


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "source_level,target_level,host_owner,expected_status,admin,inherited",
    [
        (LEVEL_READ, LEVEL_OWNER, "alice@example.com", 403, False, False),
        (LEVEL_EDIT, LEVEL_OWNER, "alice@example.com", 403, False, False),
        (LEVEL_MANAGE, LEVEL_OWNER, "alice@example.com", 403, False, False),
        (LEVEL_OWNER, LEVEL_READ, "alice@example.com", 403, False, False),
        (LEVEL_OWNER, LEVEL_EDIT, "alice@example.com", 403, False, False),
        (LEVEL_OWNER, LEVEL_MANAGE, "alice@example.com", 403, False, False),
        (LEVEL_OWNER, LEVEL_OWNER, "bob@example.com", 403, False, False),
        (LEVEL_OWNER, LEVEL_OWNER, None, 403, False, False),
        (LEVEL_OWNER, LEVEL_OWNER, "", 404, False, False),
        (LEVEL_OWNER, LEVEL_OWNER, "alice@example.com", 200, False, False),
        (LEVEL_READ, LEVEL_READ, "bob@example.com", 403, True, False),
        (LEVEL_READ, LEVEL_READ, "bob@example.com", 403, True, True),
        (LEVEL_OWNER, LEVEL_OWNER, "alice@example.com", 200, False, True),
    ],
)
async def test_terminal_transfer_requires_session_and_host_ownership(
    db_uri: str,
    runner_globals_reset: None,
    source_level: int,
    target_level: int,
    host_owner: str | None,
    expected_status: int,
    admin: bool,
    inherited: bool,
) -> None:
    """Placement changes require authority over both sessions and their host."""
    del runner_globals_reset
    source_id = "79b22ebd2309e48fdeb450c65611d51b"
    target_id = "5d29bee4350489d66feafecfebd94a97"
    host_id = uuid.uuid4().hex
    conversations = _ConversationStore()
    source = conversations.get_conversation(source_id)
    target = conversations.get_conversation(target_id)
    assert source is not None and target is not None
    source.host_id = host_id
    source.workspace = "/workspace/project"
    source.git_branch = "feature/rotation"
    if inherited:
        parent = conversations.get_conversation("64a784c3aa907d1774f44313546947c6")
        assert parent is not None
        parent.host_id = host_id
        source.host_id = None
        source.kind = "sub_agent"
        source.parent_conversation_id = parent.id
        source.runner_id = "runner_one"
    permissions = _StubPermissionStore()
    if admin:
        permissions.add_admin("alice@example.com")
    permissions.add_grant("alice@example.com", source_id, source_level)
    permissions.add_grant("alice@example.com", target_id, target_level)
    if inherited:
        permissions.add_grant("alice@example.com", parent.id, source_level)
    application = FastAPI()
    if host_owner is not None:
        hosts = HostStore(db_uri)
        # An empty owner leaves the host unregistered in a configured store.
        if host_owner:
            hosts.upsert_on_connect(host_id, "test-host", host_owner)
        application.state.host_store = hosts

    @application.exception_handler(OmnigentError)
    async def handle_error(request: Request, exc: OmnigentError) -> JSONResponse:
        del request
        return JSONResponse(status_code=exc.http_status, content={"error": exc.code})

    application.include_router(
        create_sessions_router(
            conversations,  # type: ignore[arg-type]
            Mock(),  # Agent loading is outside the transfer boundary.
            auth_provider=UnifiedAuthProvider(source="header", local_single_user=False),
            permission_store=permissions,  # type: ignore[arg-type]
        ),
        prefix="/v1",
    )
    # No terminal process is needed to exercise authorization and stored placement.
    runner = _FakeRunnerClient(payload={"id": "terminal_main", "session_id": target_id})
    set_runner_router(_FakeRunnerRouter(runner))  # type: ignore[arg-type]
    async with httpx.AsyncClient(
        transport=httpx.ASGITransport(app=application), base_url="http://server"
    ) as client:
        response = await client.post(
            f"/v1/sessions/{source_id}/resources/terminals/terminal_main/transfer",
            json={"target_session_id": target_id},
            headers={"X-Forwarded-Email": "alice@example.com"},
        )
    assert response.status_code == expected_status, response.text
    assert source.host_id == (None if inherited else host_id)
    assert source.workspace == "/workspace/project"
    if expected_status == 200 and not inherited:
        assert response.json()["session_id"] == target_id
        assert target.host_id == source.host_id
        assert target.workspace == source.workspace
        assert target.git_branch == source.git_branch
    else:
        if expected_status == 200:
            assert runner.calls
            assert response.json()["session_id"] == target_id
        else:
            assert runner.calls == []
        assert target.host_id is None
        assert target.workspace is None
        assert target.git_branch is None


@pytest.mark.asyncio
async def test_transfer_terminal_authorizes_sessions_and_proxies_to_runner(
    client: httpx.AsyncClient,
    app: FastAPI,
) -> None:
    """POST terminal transfer proxies and carries the source placement."""
    conversation_store: _ConversationStore = app.state.test_conversation_store
    source = conversation_store.get_conversation("79b22ebd2309e48fdeb450c65611d51b")
    assert source is not None
    source.host_id = "host_arca"
    source.workspace = "/home/alice/workspace"
    source.git_branch = "feature/clear"
    terminal_resource = {
        "id": "terminal_bash_s1",
        "object": "session.resource",
        "type": "terminal",
        "session_id": "5d29bee4350489d66feafecfebd94a97",
        "name": "bash:s1",
        "environment": DEFAULT_ENVIRONMENT_ID,
        "metadata": {
            "terminal_name": "bash",
            "session_key": "s1",
            "running": True,
        },
    }
    fake_runner = _FakeRunnerClient(payload=terminal_resource)
    router = _FakeRunnerRouter(fake_runner)
    set_runner_router(router)  # type: ignore[arg-type]

    resp = await client.post(
        "/v1/sessions/79b22ebd2309e48fdeb450c65611d51b/resources/terminals/terminal_bash_s1/transfer",
        json={"target_session_id": "5d29bee4350489d66feafecfebd94a97"},
    )

    assert resp.status_code == 200
    assert resp.json()["session_id"] == "5d29bee4350489d66feafecfebd94a97"
    assert fake_runner.calls == [
        (
            "POST",
            "/v1/sessions/79b22ebd2309e48fdeb450c65611d51b/resources/terminals/terminal_bash_s1/transfer",
        ),
    ]
    assert fake_runner.post_json_calls == [
        (
            "/v1/sessions/79b22ebd2309e48fdeb450c65611d51b/resources/terminals/terminal_bash_s1/transfer",
            {"target_session_id": "5d29bee4350489d66feafecfebd94a97"},
        ),
    ]
    assert router.resource_calls == ["79b22ebd2309e48fdeb450c65611d51b"]
    target = conversation_store.get_conversation("5d29bee4350489d66feafecfebd94a97")
    assert target is not None
    assert target.host_id == "host_arca"
    assert target.workspace == "/home/alice/workspace"
    assert target.git_branch == "feature/clear"


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "runner_status,runner_payload,expected_status,expected_code,expected_message",
    [
        # Runner returns its own error body (tunnel dropped mid-transfer,
        # runner reports offline). The runner's code drives the HTTP status,
        # and its message is surfaced verbatim.
        (
            503,
            {
                "error": {
                    "code": ErrorCode.RUNNER_UNAVAILABLE,
                    "message": "tunnel closed before request completed",
                }
            },
            503,
            ErrorCode.RUNNER_UNAVAILABLE,
            "tunnel closed before request completed",
        ),
        # Runner returns an error with no body — fall back to INTERNAL_ERROR
        # (→500) and the route's default transfer-failure message.
        (
            500,
            {},
            500,
            ErrorCode.INTERNAL_ERROR,
            "Terminal transfer failed",
        ),
    ],
)
async def test_transfer_terminal_surfaces_runner_error_without_crashing(
    client: httpx.AsyncClient,
    runner_status: int,
    runner_payload: dict[str, Any],
    expected_status: int,
    expected_code: str,
    expected_message: str,
) -> None:
    """A runner ``>=400`` (non-404/409) on terminal transfer yields a clean
    error, not a 500 crash.

    Regression for the masking bug at ``transfer_session_terminal`` — the
    exact sibling of the one already fixed at ``create_session_terminal``:
    its ``status >= 400`` branch built ``OmnigentError(..., http_status=status)``,
    but ``OmnigentError`` has no ``http_status`` arg (it is a derived
    property), so any runner error other than 404/409 turned into an
    unhandled ``TypeError`` instead of a legible error. With the bug present,
    ``client.post`` below raises ``TypeError`` rather than returning a
    response, so this test errors out — the failure signal.

    :param runner_status: HTTP status the fake runner returns for the
        transfer proxy POST, e.g. ``503``.
    :param runner_payload: JSON body the fake runner returns, e.g.
        ``{"error": {"code": "runner_unavailable", "message": "..."}}``.
    :param expected_status: HTTP status the route should surface (derived
        from the error code), e.g. ``503``.
    :param expected_code: Machine-readable error code the route should
        surface, e.g. ``"runner_unavailable"``.
    :param expected_message: The human-readable message the route should
        surface.
    :returns: None.
    """
    session_id = "79b22ebd2309e48fdeb450c65611d51b"
    path = f"/v1/sessions/{session_id}/resources/terminals/terminal_bash_s1/transfer"
    fake_runner = _FakeRunnerClient(responses={path: (runner_status, runner_payload)})
    set_runner_router(_FakeRunnerRouter(fake_runner))  # type: ignore[arg-type]

    resp = await client.post(path, json={"target_session_id": "5d29bee4350489d66feafecfebd94a97"})

    # http_status is derived from the surfaced code: 503 proves the runner's
    # ``runner_unavailable`` propagated; a 500 would mean it was masked by the
    # old TypeError path or a generic internal error.
    assert resp.status_code == expected_status
    body = resp.json()
    # The runner's own code/message reach the client unchanged — proves the
    # error was surfaced, not swallowed or replaced by a generic 500.
    assert body["error"]["code"] == expected_code
    assert body["error"]["message"] == expected_message
    # The transfer failed, so no resource is returned.
    assert "id" not in body
    # The proxy POST was actually attempted before the error was raised.
    assert fake_runner.calls == [("POST", path)]


@pytest.mark.asyncio
async def test_transfer_terminal_surfaces_a_runner_conflict_as_409(
    client: httpx.AsyncClient,
) -> None:
    """A terminal-name collision on the target reaches the caller as a 409.

    The runner returns 409 ``resource_conflict`` when the target session
    already owns a terminal under the same name — a state conflict the
    caller cannot fix by changing its request. Mapping it to
    ``INVALID_INPUT`` surfaced it as a 400, so a real collision was
    indistinguishable from a malformed transfer, and the 409 a client did
    see had to have come from somewhere else entirely.

    :param client: Server test client.
    :returns: None.
    """
    session_id = "79b22ebd2309e48fdeb450c65611d51b"
    path = f"/v1/sessions/{session_id}/resources/terminals/terminal_bash_s1/transfer"
    fake_runner = _FakeRunnerClient(
        responses={
            path: (
                409,
                {
                    "error": {
                        "code": "resource_conflict",
                        "message": (
                            "target session already has terminal 'bash' for session key 's1'"
                        ),
                    }
                },
            ),
        },
    )
    set_runner_router(_FakeRunnerRouter(fake_runner))  # type: ignore[arg-type]

    resp = await client.post(path, json={"target_session_id": "5d29bee4350489d66feafecfebd94a97"})

    assert resp.status_code == 409
    body = resp.json()
    assert body["error"]["code"] == ErrorCode.CONFLICT
    assert body["error"]["message"] == (
        "target session already has terminal 'bash' for session key 's1'"
    )
    assert "id" not in body
    assert fake_runner.calls == [("POST", path)]


async def _next_resource_event(events: SessionStreamCollector) -> dict[str, Any]:
    """The next ``session.resource.*`` event a live subscriber receives."""
    while True:
        event = await events.queue.get()
        if str(event.get("type", "")).startswith("session.resource."):
            return event


@pytest.mark.asyncio
async def test_a_cancelled_terminal_transfer_still_announces_the_terminal_on_both_sessions(
    client: httpx.AsyncClient,
    app: FastAPI,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A transfer announces both sides at once and records both, even if cancelled.

    The source's ``deleted`` event and the target's ``created`` event go out back to
    back on the loop, as the synchronous calls did, so no other request's event can
    land between them; then both are appended in one worker call. Live subscribers
    of both sessions must get both events while the source's append is still held,
    and a request cancelled during the appends must still persist both, in order,
    before the cancellation propagates. Otherwise the target never learns it owns
    the terminal.
    """
    source_id = "79b22ebd2309e48fdeb450c65611d51b"
    target_id = "5d29bee4350489d66feafecfebd94a97"
    store: _ConversationStore = app.state.test_conversation_store
    terminal = {
        "id": "terminal_bash_s1",
        "object": "session.resource",
        "type": "terminal",
        "session_id": target_id,
        "name": "bash:s1",
        "environment": DEFAULT_ENVIRONMENT_ID,
        "metadata": {"terminal_name": "bash", "session_key": "s1", "running": True},
    }
    set_runner_router(_FakeRunnerRouter(_FakeRunnerClient(payload=terminal)))  # type: ignore[arg-type]
    entered, release = threading.Event(), threading.Event()
    append = store.append

    def _held_source_append(conversation_id: str, items: list[Any], **kwargs: Any) -> list[Any]:
        if conversation_id == source_id:
            entered.set()
            assert release.wait(30), "the test never released the source append"
        return append(conversation_id, items, **kwargs)

    monkeypatch.setattr(store, "append", _held_source_append)
    source_events = await start_session_stream_collector(source_id)
    target_events = await start_session_stream_collector(target_id)
    try:
        transfer = asyncio.create_task(
            client.post(
                f"/v1/sessions/{source_id}/resources/terminals/terminal_bash_s1/transfer",
                json={"target_session_id": target_id},
            )
        )
        try:
            assert await asyncio.to_thread(entered.wait, 30), "the source append never started"
            # Both announcements are out while the first append is still held.
            deleted = await asyncio.wait_for(_next_resource_event(source_events), 5)
            created = await asyncio.wait_for(_next_resource_event(target_events), 5)
            assert (deleted["type"], deleted["resource_id"]) == (
                "session.resource.deleted",
                "terminal_bash_s1",
            )
            assert (created["type"], created["resource"]["id"]) == (
                "session.resource.created",
                "terminal_bash_s1",
            )
            transfer.cancel()
            await asyncio.sleep(0.1)  # Let the cancellation reach the handler first.
        finally:
            release.set()
        with pytest.raises(asyncio.CancelledError):
            await transfer
    finally:
        await source_events.stop()
        await target_events.stop()

    persisted = [
        (item.response_id, item.data.event_type)
        for item in store.appended_items
        if item.type == "resource_event"
    ]
    assert persisted == [
        (source_id, "session.resource.deleted"),
        (target_id, "session.resource.created"),
    ]


@pytest.mark.asyncio
async def test_delete_terminal_surfaces_runner_404(
    client: httpx.AsyncClient,
) -> None:
    """DELETE /resources/terminals/{id} surfaces runner 404."""
    fake_runner = _FakeRunnerClient(
        responses={
            "/v1/sessions/79b22ebd2309e48fdeb450c65611d51b/resources/terminals/terminal_nope_s1": (
                404,
                {"error": {"code": "not_found", "message": "Terminal not found"}},
            ),
        },
    )
    set_runner_router(_FakeRunnerRouter(fake_runner))  # type: ignore[arg-type]

    resp = await client.delete(
        "/v1/sessions/79b22ebd2309e48fdeb450c65611d51b/resources/terminals/terminal_nope_s1",
    )

    assert resp.status_code == 404
    assert resp.json()["error"]["code"] == "not_found"


# ── Phase 1c: session-scoped file endpoint tests ────────────────


class _InMemoryArtifactStore:
    """Minimal artifact store backed by a dict for tests."""

    def __init__(self) -> None:
        self._blobs: dict[str, bytes] = {}

    def put(self, key: str, data: bytes) -> None:
        """Store bytes."""
        self._blobs[key] = data

    def get(self, key: str) -> bytes:
        """Retrieve bytes."""
        return self._blobs[key]

    def delete(self, key: str) -> None:
        """Remove bytes."""
        self._blobs.pop(key, None)

    def exists(self, key: str) -> bool:
        """Whether a blob is stored for ``key`` (cheap metadata probe)."""
        return key in self._blobs


@pytest.fixture
def file_conv_store() -> _ConversationStore:
    """Shared conversation store for file tests."""
    return _ConversationStore()


@pytest.fixture
def file_store(db_uri: str) -> Any:
    """Real SqlAlchemy file store for file endpoint tests."""
    from omnigent.stores.file_store.sqlalchemy_store import (
        SqlAlchemyFileStore,
    )

    return SqlAlchemyFileStore(db_uri)


@pytest.fixture
def artifact_store() -> _InMemoryArtifactStore:
    """In-memory artifact store for file endpoint tests."""
    return _InMemoryArtifactStore()


class _NoAgentStore:
    """Agent store stub for file tests: holds no agents."""

    def get(self, agent_id: str) -> None:
        """Return no agent for *agent_id*."""
        del agent_id


@pytest.fixture
def file_app(
    runner_globals_reset: None,
    file_conv_store: _ConversationStore,
    file_store: Any,
    artifact_store: _InMemoryArtifactStore,
) -> FastAPI:
    """FastAPI app with real file + artifact stores for file tests."""
    del runner_globals_reset

    test_app = FastAPI()
    host_registry = HostRegistry()
    host_registry.register(
        "host_files",
        Mock(),
        HostHelloFrame(
            version="0.15.0",
            frame_protocol_version=1,
            name="files",
            capabilities=HOST_CAPABILITIES,
        ),
        owner=None,
    )
    test_app.state.host_registry = host_registry
    for session_id in ("64a784c3aa907d1774f44313546947c6", "405bfe154d5c0e795a2b87021bc897bf"):
        file_conv_store._conversations[session_id].host_id = "host_files"

    @test_app.exception_handler(OmnigentError)
    async def _handle(
        request: Request,
        exc: OmnigentError,
    ) -> JSONResponse:
        del request
        return JSONResponse(
            status_code=exc.http_status,
            content={
                "error": {"code": exc.code, "message": exc.message},
            },
        )

    test_app.include_router(
        create_sessions_router(
            file_conv_store,  # type: ignore[arg-type]
            _NoAgentStore(),  # type: ignore[arg-type]
            file_store=file_store,  # type: ignore[arg-type]
            artifact_store=artifact_store,  # type: ignore[arg-type]
            host_registry=host_registry,
        ),
        prefix="/v1",
    )
    return test_app


@pytest.fixture
async def file_client(
    file_app: FastAPI,
) -> AsyncIterator[httpx.AsyncClient]:
    """httpx client pointed at the file-capable test app."""
    transport = httpx.ASGITransport(app=file_app)
    async with httpx.AsyncClient(
        transport=transport,
        base_url="http://server",
    ) as c:
        yield c


@pytest.mark.asyncio
async def test_upload_and_list_session_files(
    file_client: httpx.AsyncClient,
    file_store: Any,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """POST + GET /resources/files round-trips through server."""
    resp = await file_client.post(
        "/v1/sessions/79b22ebd2309e48fdeb450c65611d51b/resources/files",
        files={"file": ("report.txt", b"hello world", "text/plain")},
    )
    assert resp.status_code == 201
    body = resp.json()
    assert body["object"] == "session.resource"
    assert body["type"] == "file"
    assert body["session_id"] == "79b22ebd2309e48fdeb450c65611d51b"
    assert body["name"] == "report.txt"
    file_id = body["id"]

    with monkeypatch.context() as mp:
        calling_threads = record_calling_threads(mp, file_store, "list")
        list_resp = await file_client.get(
            "/v1/sessions/79b22ebd2309e48fdeb450c65611d51b/resources/files",
        )
    assert list_resp.status_code == 200
    ids = [f["id"] for f in list_resp.json()["data"]]
    assert file_id in ids
    assert calling_threads
    assert threading.get_ident() not in calling_threads


_IMAGE_SESSION = "79b22ebd2309e48fdeb450c65611d51b"
_OTHER_IMAGE_SESSION = "5d29bee4350489d66feafecfebd94a97"


def _attach_claude_images(
    app: FastAPI, conv_store: _ConversationStore, *, flag: bool, claude_sessions: Sequence[str]
) -> None:
    """Set the image flag, serve ``/v1/info`` and label the given sessions as Claude Code ones."""
    app.state.feature_flags = FeatureFlags(
        frozenset({Feature.CLAUDE_NATIVE_IMAGES}) if flag else frozenset()
    )
    app.add_api_route("/v1/info", lambda: {"features": app.state.feature_flags.frontend_dict()})
    for session_id in claude_sessions:
        conv_store._conversations[session_id].labels["omnigent.wrapper"] = "claude-code-native-ui"


@pytest.mark.asyncio
@pytest.mark.parametrize(("flag", "claude"), [(True, True), (False, True), (True, False)])
async def test_claude_session_images_are_native_while_the_flag_is_on(
    file_app: FastAPI,
    file_conv_store: _ConversationStore,
    file_client: httpx.AsyncClient,
    file_store: Any,
    flag: bool,
    claude: bool,
) -> None:
    _attach_claude_images(
        file_app, file_conv_store, flag=flag, claude_sessions=[_IMAGE_SESSION] if claude else []
    )
    path = f"/v1/sessions/{_IMAGE_SESSION}/resources/files"
    files = {"file": ("image.png", b"image-bytes", "image/png")}

    first = await file_client.post(path, files=files)
    second = await file_client.post(path, files=files)

    assert first.status_code == second.status_code == 201
    first_file = file_store.get(first.json()["id"])
    native = flag and claude
    assert (first_file.id == image_file_id(_IMAGE_SESSION, b"image-bytes")) is native
    assert first_file.source_metadata == ({"delivery": "native_image"} if native else None)
    listed = await file_client.get(path)
    assert len(listed.json()["data"]) == 2
    content = await file_client.get(f"{path}/{second.json()['id']}/content")
    assert content.content == b"image-bytes"


@pytest.mark.asyncio
async def test_native_image_ids_stay_in_their_session(
    file_app: FastAPI, file_conv_store: _ConversationStore, file_client: httpx.AsyncClient
) -> None:
    sessions = (_IMAGE_SESSION, _OTHER_IMAGE_SESSION)
    _attach_claude_images(file_app, file_conv_store, flag=True, claude_sessions=sessions)

    responses = [
        await file_client.post(
            f"/v1/sessions/{session_id}/resources/files",
            files={"file": ("image.png", b"same-image", "image/png")},
        )
        for session_id in sessions
    ]

    ids = [response.json()["id"] for response in responses]
    assert ids == [image_file_id(session_id, b"same-image") for session_id in sessions]
    assert ids[0] != ids[1]
    foreign = await file_client.get(
        f"/v1/sessions/{_OTHER_IMAGE_SESSION}/resources/files/{ids[0]}/content"
    )
    assert foreign.status_code == 404


@pytest.mark.asyncio
async def test_a_reupload_keeps_its_bytes_when_a_delete_of_the_same_image_finishes_late(
    file_app: FastAPI,
    file_conv_store: _ConversationStore,
    file_client: httpx.AsyncClient,
    file_store: Any,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    _attach_claude_images(file_app, file_conv_store, flag=True, claude_sessions=[_IMAGE_SESSION])
    path = f"/v1/sessions/{_IMAGE_SESSION}/resources/files"
    files = {"file": ("image.png", b"image-bytes", "image/png")}
    first = await file_client.post(path, files=files)
    checked, release = threading.Event(), threading.Event()
    is_blob_key_orphaned = file_store.is_blob_key_orphaned

    def pause_after_the_check(blob_key: str) -> bool:
        orphaned = is_blob_key_orphaned(blob_key)
        checked.set()
        release.wait(5)
        return orphaned

    monkeypatch.setattr(file_store, "is_blob_key_orphaned", pause_after_the_check)
    deleting = asyncio.create_task(file_client.delete(f"{path}/{first.json()['id']}"))
    assert await asyncio.to_thread(checked.wait, 5)
    # The delete found its bytes unused and has not removed them yet.
    reuploaded = await file_client.post(path, files=files)
    release.set()
    deleted = await deleting

    assert deleted.status_code == 200
    assert reuploaded.json()["id"] == first.json()["id"]
    content = await file_client.get(f"{path}/{reuploaded.json()['id']}/content")
    assert content.content == b"image-bytes"


@pytest.mark.asyncio
async def test_a_late_second_delete_keeps_the_images_reupload(
    file_app: FastAPI,
    file_conv_store: _ConversationStore,
    file_client: httpx.AsyncClient,
    file_store: Any,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    _attach_claude_images(file_app, file_conv_store, flag=True, claude_sessions=[_IMAGE_SESSION])
    path = f"/v1/sessions/{_IMAGE_SESSION}/resources/files"
    files = {"file": ("image.png", b"image-bytes", "image/png")}
    first = (await file_client.post(path, files=files)).json()["id"]
    read, release = threading.Event(), threading.Event()
    get = file_store.get
    reads = 0

    def pause_the_first_read(*args: Any, **kwargs: Any) -> Any:
        nonlocal reads
        stored = get(*args, **kwargs)
        reads += 1
        if reads == 1:
            read.set()
            release.wait(5)
        return stored

    monkeypatch.setattr(file_store, "get", pause_the_first_read)
    late_delete = asyncio.create_task(file_client.delete(f"{path}/{first}"))
    assert await asyncio.to_thread(read.wait, 5)
    # Another delete of the file finishes, and the image is uploaded again under its id.
    assert (await file_client.delete(f"{path}/{first}")).status_code == 200
    reuploaded = (await file_client.post(path, files=files)).json()["id"]
    release.set()

    assert (await late_delete).status_code == 404
    assert reuploaded == first
    content = await file_client.get(f"{path}/{reuploaded}/content")
    assert content.content == b"image-bytes"


@pytest.mark.asyncio
async def test_a_failed_image_upload_keeps_an_earlier_upload_of_the_image(
    file_app: FastAPI,
    file_conv_store: _ConversationStore,
    file_client: httpx.AsyncClient,
    artifact_store: _InMemoryArtifactStore,
) -> None:
    _attach_claude_images(file_app, file_conv_store, flag=True, claude_sessions=[_IMAGE_SESSION])
    path = f"/v1/sessions/{_IMAGE_SESSION}/resources/files"
    files = {"file": ("image.png", b"image-bytes", "image/png")}
    first = await file_client.post(path, files=files)

    def put_fails(key: str, data: bytes) -> None:
        raise RuntimeError("blob backend down")

    artifact_store.put = put_fails  # type: ignore[assignment]
    failed = await file_client.post(path, files=files)

    assert failed.status_code == 500
    listed = await file_client.get(path)
    assert [file["id"] for file in listed.json()["data"]] == [first.json()["id"]]
    content = await file_client.get(f"{path}/{first.json()['id']}/content")
    assert content.content == b"image-bytes"


@pytest.mark.asyncio
async def test_an_image_upload_is_not_found_by_hash_until_its_bytes_are_stored(
    file_app: FastAPI,
    file_conv_store: _ConversationStore,
    file_client: httpx.AsyncClient,
    artifact_store: _InMemoryArtifactStore,
) -> None:
    _attach_claude_images(file_app, file_conv_store, flag=True, claude_sessions=[_IMAGE_SESSION])
    path = f"/v1/sessions/{_IMAGE_SESSION}/resources/files"
    writing, release = threading.Event(), threading.Event()

    def put_then_fail(key: str, data: bytes) -> None:
        writing.set()
        release.wait(5)
        raise RuntimeError("blob backend down")

    artifact_store.put = put_then_fail  # type: ignore[assignment]
    upload = asyncio.create_task(
        file_client.post(path, files={"file": ("image.png", b"image-bytes", "image/png")})
    )
    assert await asyncio.to_thread(writing.wait, 5)
    # A host retry looks the image up while the first upload still writes its bytes.
    lookup = await file_client.get(f"{path}/{image_file_id(_IMAGE_SESSION, b'image-bytes')}")
    release.set()

    assert lookup.status_code == 404
    assert (await upload).status_code == 500


@pytest.mark.asyncio
async def test_a_mirrored_message_keeps_its_own_upload_when_an_earlier_copy_is_deleted(
    file_app: FastAPI, file_conv_store: _ConversationStore, file_client: httpx.AsyncClient
) -> None:
    from omnigent.runtime import pending_inputs

    _attach_claude_images(file_app, file_conv_store, flag=True, claude_sessions=[_IMAGE_SESSION])
    path = f"/v1/sessions/{_IMAGE_SESSION}/resources/files"
    files = {"file": ("image.png", b"image-bytes", "image/png")}
    # A failed send's upload takes the hash id; the resend uploads the same image again.
    earlier = (await file_client.post(path, files=files)).json()["id"]
    own = (await file_client.post(path, files=files)).json()["id"]
    pending_inputs.reset_for_tests()
    image = {"type": "input_image", "file_id": own, "filename": "image.png"}
    pending_inputs.record(_IMAGE_SESSION, [image, {"type": "input_text", "text": "describe"}])
    image_url = "data:image/png;base64," + base64.b64encode(b"image-bytes").decode("ascii")
    item = ClaudeTranscriptItem(
        source_id="resent-image",
        item_type="message",
        response_id="image-turn",
        data={
            "role": "user",
            "content": [
                {"type": "input_text", "text": "[Image #1] describe"},
                {"type": "input_image", "image_url": image_url},
            ],
        },
    )
    try:
        await _post_external_conversation_item(file_client, session_id=_IMAGE_SESSION, item=item)
        assert (await file_client.delete(f"{path}/{earlier}")).status_code == 200

        history = await file_client.get(f"/v1/sessions/{_IMAGE_SESSION}/items")
        [message] = [row for row in history.json()["data"] if row["type"] == "message"]
        images = [block for block in message["content"] if block["type"] == "input_image"]
        assert [block["file_id"] for block in images] == [own]
        content = await file_client.get(f"{path}/{own}/content")
        assert content.content == b"image-bytes"
    finally:
        pending_inputs.reset_for_tests()


@pytest.mark.asyncio
async def test_large_native_image_message_reuses_uploaded_bytes(
    file_app: FastAPI, file_conv_store: _ConversationStore, file_client: httpx.AsyncClient
) -> None:
    session_id = _IMAGE_SESSION
    _attach_claude_images(file_app, file_conv_store, flag=True, claude_sessions=[session_id])
    image = Image.frombytes("RGB", (700, 700), random.Random(0).randbytes(700 * 700 * 3))
    encoded = BytesIO()
    image.save(encoded, format="PNG")
    image_bytes = encoded.getvalue()
    requests: list[tuple[str, int]] = []

    async def capture(request: httpx.Request) -> None:
        body = await request.aread()
        requests.append((request.url.path, len(body)))

    file_client.event_hooks["request"].append(capture)
    uploaded = await file_client.post(
        f"/v1/sessions/{session_id}/resources/files",
        files={"file": ("image.png", image_bytes, "image/png")},
    )
    assert uploaded.status_code == 201
    image_url = "data:image/png;base64," + base64.b64encode(image_bytes).decode("ascii")
    item = ClaudeTranscriptItem(
        source_id="large-image-message",
        item_type="message",
        response_id="image-turn",
        data={
            "role": "user",
            "content": [
                {"type": "input_text", "text": "compare these images"},
                *[{"type": "input_image", "image_url": image_url} for _ in range(6)],
            ],
        },
    )

    await _post_external_conversation_item(file_client, session_id=session_id, item=item)

    assert sum(path.endswith("/resources/files") for path, _size in requests) == 1
    event_sizes = [size for path, size in requests if path.endswith("/events")]
    assert len(event_sizes) == 1
    assert event_sizes[0] < 2048
    history = await file_client.get(f"/v1/sessions/{session_id}/items")
    messages = [row for row in history.json()["data"] if row["type"] == "message"]
    content = messages[-1]["content"]
    assert content[0] == {"type": "input_text", "text": "compare these images"}
    assert len(content) == 7
    assert all("file_id" in block and "image_url" not in block for block in content[1:])
    persisted = await file_client.get(
        f"/v1/sessions/{session_id}/resources/files/{content[1]['file_id']}/content"
    )
    assert persisted.content == image_bytes


@pytest.mark.asyncio
async def test_get_session_file_validates_ownership(
    file_client: httpx.AsyncClient,
    file_store: Any,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """GET /resources/files/{id} returns metadata for the owner and 404s for another session."""
    upload = await file_client.post(
        "/v1/sessions/79b22ebd2309e48fdeb450c65611d51b/resources/files",
        files={"file": ("owned.txt", b"data", "text/plain")},
    )
    file_id = upload.json()["id"]

    with monkeypatch.context() as mp:
        calling_threads = record_calling_threads(mp, file_store, "get")
        owner_resp = await file_client.get(
            f"/v1/sessions/79b22ebd2309e48fdeb450c65611d51b/resources/files/{file_id}",
        )
    assert owner_resp.status_code == 200, owner_resp.text
    owner_body = owner_resp.json()
    assert owner_body["id"] == file_id
    assert owner_body["name"] == "owned.txt"
    assert calling_threads
    assert threading.get_ident() not in calling_threads

    resp = await file_client.get(
        f"/v1/sessions/5d29bee4350489d66feafecfebd94a97/resources/files/{file_id}",
    )
    assert resp.status_code == 404


@pytest.mark.asyncio
async def test_download_session_file_content(
    file_client: httpx.AsyncClient,
) -> None:
    """GET /resources/files/{id}/content returns raw bytes."""
    upload = await file_client.post(
        "/v1/sessions/79b22ebd2309e48fdeb450c65611d51b/resources/files",
        files={"file": ("hello.txt", b"hello world", "text/plain")},
    )
    file_id = upload.json()["id"]

    resp = await file_client.get(
        f"/v1/sessions/79b22ebd2309e48fdeb450c65611d51b/resources/files/{file_id}/content",
    )
    assert resp.status_code == 200
    assert resp.content == b"hello world"
    # The content route must force a download and forbid MIME sniffing
    # so a browser never renders user-uploaded bytes as an active type
    # in the server's origin. A failure here means the stored-XSS
    # hardening was dropped and the response is renderable inline again.
    assert resp.headers["content-disposition"] == (
        "attachment; filename=\"hello.txt\"; filename*=UTF-8''hello.txt"
    )
    assert resp.headers["x-content-type-options"] == "nosniff"


@pytest.mark.asyncio
async def test_download_session_file_content_is_revalidatable(
    file_client: httpx.AsyncClient,
) -> None:
    """Content is immutable per file id, so it must be cacheable and revalidate to 304.

    Transcripts re-render the same attachments on every session load and
    the originals run to megabytes; without these headers the browser
    re-downloads all of them each time.
    """
    upload = await file_client.post(
        "/v1/sessions/79b22ebd2309e48fdeb450c65611d51b/resources/files",
        files={"file": ("shot.png", b"pretend-png-bytes", "image/png")},
    )
    file_id = upload.json()["id"]
    url = f"/v1/sessions/79b22ebd2309e48fdeb450c65611d51b/resources/files/{file_id}/content"

    resp = await file_client.get(url)
    assert resp.status_code == 200
    etag = resp.headers["etag"]
    assert etag == f'"{file_id}"'
    assert resp.headers["cache-control"] == "private, max-age=31536000, immutable"

    # A conditional re-request must skip the bytes entirely.
    cached = await file_client.get(url, headers={"If-None-Match": etag})
    assert cached.status_code == 304
    assert cached.content == b""
    assert cached.headers["etag"] == etag

    # A stale validator still gets the full body back.
    stale = await file_client.get(url, headers={"If-None-Match": '"file_gone"'})
    assert stale.status_code == 200
    assert stale.content == b"pretend-png-bytes"


@pytest.mark.asyncio
async def test_download_session_file_html_is_attachment_not_inline(
    file_client: httpx.AsyncClient,
) -> None:
    """An uploaded .html must be served as a download, not rendered inline.

    Reproduces the stored-XSS vector: a user uploads ``evil.html``
    with a ``<script>`` body. Without the hardening the route would
    return ``Content-Type: text/html`` with no disposition, letting a
    browser execute the script in the server origin. The disposition +
    nosniff headers neutralize that.
    """
    upload = await file_client.post(
        "/v1/sessions/79b22ebd2309e48fdeb450c65611d51b/resources/files",
        files={
            "file": (
                "evil.html",
                b"<script>alert(document.domain)</script>",
                "text/html",
            ),
        },
    )
    file_id = upload.json()["id"]

    resp = await file_client.get(
        f"/v1/sessions/79b22ebd2309e48fdeb450c65611d51b/resources/files/{file_id}/content",
    )
    assert resp.status_code == 200
    # The bytes are still served verbatim — we don't mangle content,
    # we only change how the browser is told to handle them.
    assert resp.content == b"<script>alert(document.domain)</script>"
    # attachment => browser downloads instead of rendering the script.
    assert resp.headers["content-disposition"].startswith("attachment;")
    assert 'filename="evil.html"' in resp.headers["content-disposition"]
    # nosniff => the browser won't second-guess the declared type.
    assert resp.headers["x-content-type-options"] == "nosniff"


@pytest.mark.asyncio
async def test_delete_session_file(
    file_client: httpx.AsyncClient,
) -> None:
    """DELETE /resources/files/{id} removes the file."""
    upload = await file_client.post(
        "/v1/sessions/79b22ebd2309e48fdeb450c65611d51b/resources/files",
        files={"file": ("temp.txt", b"gone", "text/plain")},
    )
    file_id = upload.json()["id"]

    resp = await file_client.delete(
        f"/v1/sessions/79b22ebd2309e48fdeb450c65611d51b/resources/files/{file_id}",
    )
    assert resp.status_code == 200
    assert resp.json()["deleted"] is True

    get_resp = await file_client.get(
        f"/v1/sessions/79b22ebd2309e48fdeb450c65611d51b/resources/files/{file_id}",
    )
    assert get_resp.status_code == 404


# ── files:copy — lineage-scoped file copy tests ─────────────────


async def _upload_file(
    client: httpx.AsyncClient,
    session_id: str,
    name: str,
    content: bytes,
) -> str:
    """Upload a file to a session and return its id.

    :param client: The file-capable test client.
    :param session_id: Owning session id.
    :param name: Filename to upload.
    :param content: Raw file bytes.
    :returns: The new file id.
    """
    resp = await client.post(
        f"/v1/sessions/{session_id}/resources/files",
        files={"file": (name, content, "text/plain")},
    )
    assert resp.status_code == 201, resp.text
    return resp.json()["id"]


def test_ancestor_session_ids_stops_on_parent_cycle(
    file_conv_store: _ConversationStore,
) -> None:
    """A malformed parent cycle terminates at the first repeated session."""
    file_conv_store._conversations["1c5312db831f2aff90bd83b0acb5b98a"] = Conversation(
        id="1c5312db831f2aff90bd83b0acb5b98a",
        created_at=1,
        updated_at=1,
        root_conversation_id="1c5312db831f2aff90bd83b0acb5b98a",
        kind="sub_agent",
        parent_conversation_id="1204226336299fc62295d6aa5cc5975b",
        agent_id="087b7cb7ac30abf4debfaa578d052ec6",
    )
    file_conv_store._conversations["1204226336299fc62295d6aa5cc5975b"] = Conversation(
        id="1204226336299fc62295d6aa5cc5975b",
        created_at=1,
        updated_at=1,
        root_conversation_id="1c5312db831f2aff90bd83b0acb5b98a",
        kind="sub_agent",
        parent_conversation_id="1c5312db831f2aff90bd83b0acb5b98a",
        agent_id="087b7cb7ac30abf4debfaa578d052ec6",
    )

    assert _ancestor_session_ids(file_conv_store, "1c5312db831f2aff90bd83b0acb5b98a") == [
        "1204226336299fc62295d6aa5cc5975b"
    ]


@pytest.mark.asyncio
async def test_copy_files_from_direct_parent(
    file_client: httpx.AsyncClient,
    file_store: Any,
    artifact_store: _InMemoryArtifactStore,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A child copies one parent-owned file into its own namespace."""
    parent_file = await _upload_file(
        file_client, "b460374fc8e697b296708f52dc9d8179", "doc.txt", b"parent bytes"
    )

    with monkeypatch.context() as mp:
        file_store_threads = record_calling_threads(mp, file_store, "get", "create")
        artifact_store_threads = record_calling_threads(mp, artifact_store, "exists", "get", "put")
        resp = await file_client.post(
            "/v1/sessions/405bfe154d5c0e795a2b87021bc897bf/resources/files:copy",
            json={
                "source_session_id": "b460374fc8e697b296708f52dc9d8179",
                "file_ids": [parent_file],
            },
        )
    assert resp.status_code == 200, resp.text
    loop_thread = threading.get_ident()
    for calling_threads in (file_store_threads, artifact_store_threads):
        assert calling_threads
        assert loop_thread not in calling_threads
    body = resp.json()
    assert body["object"] == "session.files.copied"
    assert body["session_id"] == "405bfe154d5c0e795a2b87021bc897bf"
    entry = body["mapping"][parent_file]
    new_id = entry["new_id"]
    # A copy, not an alias: the new row is distinct from the source.
    assert new_id != parent_file
    # The enriched mapping carries the preserved filename + content type so
    # the caller can attach the copy without a follow-up metadata fetch.
    assert entry["filename"] == "doc.txt"
    assert entry["content_type"] == "text/plain"

    # The new row is child-scoped and readable by the child only.
    copied = file_store.get(new_id, session_id="405bfe154d5c0e795a2b87021bc897bf")
    assert copied is not None
    assert copied.filename == "doc.txt"
    # The source row is unchanged and still owned by the parent.
    assert file_store.get(parent_file, session_id="b460374fc8e697b296708f52dc9d8179") is not None

    # The bytes match the source.
    content = await file_client.get(
        f"/v1/sessions/405bfe154d5c0e795a2b87021bc897bf/resources/files/{new_id}/content",
    )
    assert content.status_code == 200
    assert content.content == b"parent bytes"


@pytest.mark.asyncio
async def test_copy_files_carries_source_metadata(
    file_client: httpx.AsyncClient,
    file_store: Any,
    artifact_store: _InMemoryArtifactStore,
) -> None:
    """A copied downscaled image keeps its source_metadata for the subagent."""
    source = file_store.create(
        session_id="b460374fc8e697b296708f52dc9d8179",
        filename="shot.webp",
        bytes=3,
        content_type="image/webp",
        source_metadata={"width": 6000, "height": 4000},
    )
    artifact_store.put(source.id, b"abc")

    resp = await file_client.post(
        "/v1/sessions/405bfe154d5c0e795a2b87021bc897bf/resources/files:copy",
        json={
            "source_session_id": "b460374fc8e697b296708f52dc9d8179",
            "file_ids": [source.id],
        },
    )
    assert resp.status_code == 200, resp.text
    new_id = resp.json()["mapping"][source.id]["new_id"]

    copied = file_store.get(new_id, session_id="405bfe154d5c0e795a2b87021bc897bf")
    assert copied is not None
    assert copied.source_metadata == {"width": 6000, "height": 4000}


def _seed_parent_zip(file_store: Any, artifact_store: _InMemoryArtifactStore, name: str) -> str:
    """Store a zip in the parent session directly, bypassing the upload route."""
    stored = file_store.create(
        session_id="b460374fc8e697b296708f52dc9d8179",
        filename=name,
        bytes=4,
        content_type="application/zip",
    )
    artifact_store.put(stored.id, b"PK\x03\x04")
    return stored.id


@pytest.mark.asyncio
async def test_copy_refuses_a_workspace_file_for_a_harness_without_a_workspace(
    file_client: httpx.AsyncClient,
    file_store: Any,
    artifact_store: _InMemoryArtifactStore,
) -> None:
    """A copied zip would be dropped by an SDK child, as an uploaded one would."""
    zip_id = _seed_parent_zip(file_store, artifact_store, "bundle.zip")

    resp = await file_client.post(
        "/v1/sessions/405bfe154d5c0e795a2b87021bc897bf/resources/files:copy",
        json={"source_session_id": "b460374fc8e697b296708f52dc9d8179", "file_ids": [zip_id]},
    )

    assert resp.status_code == 415, resp.text
    assert "local file attachments" in resp.text
    listed = file_store.list(session_id="405bfe154d5c0e795a2b87021bc897bf", limit=10)
    assert listed.data == []


@pytest.mark.asyncio
@pytest.mark.parametrize("recorded_type", [False, True], ids=["default-type", "recorded-gz"])
async def test_copy_spends_the_child_workspace_quota(
    file_client: httpx.AsyncClient,
    file_conv_store: _ConversationStore,
    file_store: Any,
    artifact_store: _InMemoryArtifactStore,
    monkeypatch: pytest.MonkeyPatch,
    recorded_type: bool,
) -> None:
    """Copies count against the child's workspace quota, like uploads."""
    from omnigent.harness_plugins import CLAUDE_NATIVE_CODING_AGENT

    monkeypatch.setattr(
        "omnigent.server.server_config.filesystem_attachment_file_limit",
        lambda: 1,
    )
    file_conv_store._conversations["405bfe154d5c0e795a2b87021bc897bf"].labels.update(
        CLAUDE_NATIVE_CODING_AGENT.presentation_labels
    )
    first = _seed_parent_zip(file_store, artifact_store, "first.zip")
    if recorded_type:
        # Counted by its recorded delivery, since .gz isn't a default extension.
        stored = file_store.create(
            session_id="b460374fc8e697b296708f52dc9d8179",
            filename="second.gz",
            bytes=2,
            content_type="application/gzip",
            source_metadata={"delivery": "filesystem"},
        )
        artifact_store.put(stored.id, b"\x1f\x8b")
        second = stored.id
    else:
        second = _seed_parent_zip(file_store, artifact_store, "second.zip")
    url = "/v1/sessions/405bfe154d5c0e795a2b87021bc897bf/resources/files:copy"
    source = "b460374fc8e697b296708f52dc9d8179"

    ok = await file_client.post(url, json={"source_session_id": source, "file_ids": [first]})
    assert ok.status_code == 200, ok.text
    over = await file_client.post(url, json={"source_session_id": source, "file_ids": [second]})

    assert over.status_code == 413, over.text
    listed = file_store.list(session_id="405bfe154d5c0e795a2b87021bc897bf", limit=10)
    assert [f.filename for f in listed.data] == ["first.zip"]


@pytest.mark.asyncio
async def test_native_forward_leaves_a_workspace_file_for_the_runner(
    file_client: httpx.AsyncClient,
    caplog: pytest.LogCaptureFixture,
) -> None:
    """A zip reaches the native runner as a file_id, with no resolution warning."""
    session_id = "64a784c3aa907d1774f44313546947c6"
    fake_runner = _FakeRunnerClient(payload={})
    set_runner_router(_FakeRunnerRouter(fake_runner))  # type: ignore[arg-type]
    set_runner_client(fake_runner)  # type: ignore[arg-type]
    upload = await file_client.post(
        f"/v1/sessions/{session_id}/resources/files",
        files={"file": ("bundle.zip", b"PK\x03\x04", "application/zip")},
    )
    assert upload.status_code == 201, upload.text
    zip_block = {"type": "input_file", "file_id": upload.json()["id"], "filename": "bundle.zip"}

    with caplog.at_level(logging.WARNING):
        resp = await file_client.post(
            f"/v1/sessions/{session_id}/events",
            json={"type": "message", "data": {"role": "user", "content": [zip_block]}},
        )

    assert resp.status_code == 202, resp.text
    forwarded = next(
        body for path, body in fake_runner.post_json_calls if path.endswith("/events")
    )
    assert forwarded["content"] == [zip_block]
    assert "File reference resolution failed" not in caplog.text


@pytest.mark.asyncio
async def test_native_forward_drops_client_delivery_claims(
    file_client: httpx.AsyncClient,
) -> None:
    """Only an upload's stored record can mark a file for filesystem delivery."""
    session_id = "64a784c3aa907d1774f44313546947c6"
    fake_runner = _FakeRunnerClient(payload={})
    set_runner_router(_FakeRunnerRouter(fake_runner))  # type: ignore[arg-type]
    set_runner_client(fake_runner)  # type: ignore[arg-type]
    upload = await file_client.post(
        f"/v1/sessions/{session_id}/resources/files",
        files={"file": ("notes.txt", b"hello", "text/plain")},
    )
    assert upload.status_code == 201, upload.text
    content = [
        {"type": "input_file", "file_id": upload.json()["id"], "delivery": "filesystem"},
        {
            "type": "input_file",
            "filename": "inline.txt",
            "file_data": "data:text/plain;base64,aGk=",
            "delivery": "filesystem",
        },
    ]

    resp = await file_client.post(
        f"/v1/sessions/{session_id}/events",
        json={"type": "message", "data": {"role": "user", "content": content}},
    )

    assert resp.status_code == 202, resp.text
    forwarded = next(
        body for path, body in fake_runner.post_json_calls if path.endswith("/events")
    )
    assert len(forwarded["content"]) == 2
    assert all("delivery" not in block for block in forwarded["content"])


@pytest.mark.asyncio
async def test_downscaled_upload_reaches_native_resolver(
    file_client: httpx.AsyncClient,
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
) -> None:
    from io import BytesIO

    from PIL import Image

    from omnigent.inner.codex_native_executor import _content_to_input_items
    from omnigent.inner.native_attachments import framework_notices
    from omnigent.runner.app_support import _resolve_forwarded_message_content
    from omnigent.runtime import content_resolver

    monkeypatch.setattr(content_resolver, "IMAGE_MODEL_BUDGET_BYTES", 1024)
    monkeypatch.setattr(content_resolver, "IMAGE_MAX_EDGE_PX", 64)
    original = BytesIO()
    Image.new("RGB", (300, 200), "red").save(original, format="PNG", compress_level=0)
    session_id = "79b22ebd2309e48fdeb450c65611d51b"
    upload = await file_client.post(
        f"/v1/sessions/{session_id}/resources/files",
        files={"file": ("photo.png", original.getvalue(), "image/png")},
    )
    assert upload.status_code == 201, upload.text
    file_id = upload.json()["id"]
    resource = await file_client.get(f"/v1/sessions/{session_id}/resources/files/{file_id}")
    assert resource.json()["metadata"]["source_metadata"] == {"width": 300, "height": 200}
    inventory = await file_client.get(f"/v1/sessions/{session_id}/resources")
    assert inventory.status_code == 200
    listed = next(entry for entry in inventory.json()["data"] if entry["id"] == file_id)
    assert listed["metadata"]["source_metadata"] == {"width": 300, "height": 200}
    authored = [
        {"type": "input_image", "file_id": file_id, "filename": "photo.png"},
        {"type": "input_text", "text": "inspect this"},
    ]
    resolved = await _resolve_forwarded_message_content(
        authored, session_id=session_id, server_client=file_client
    )
    assert "300×200" in framework_notices(resolved)[0]
    items = _content_to_input_items(resolved, tmp_path)
    assert "downscaled-from-300x200" in items[0]["path"]
    assert items[1] == {"type": "text", "text": "inspect this"}
    assert len(authored) == 2


@pytest.mark.asyncio
async def test_copy_files_rejects_empty_file_ids(
    file_client: httpx.AsyncClient,
) -> None:
    """The request body requires at least one file id."""
    resp = await file_client.post(
        "/v1/sessions/405bfe154d5c0e795a2b87021bc897bf/resources/files:copy",
        json={"source_session_id": "b460374fc8e697b296708f52dc9d8179", "file_ids": []},
    )

    assert resp.status_code == 422, resp.text


@pytest.mark.asyncio
async def test_copy_files_rejects_blank_file_id(
    file_client: httpx.AsyncClient,
) -> None:
    """Each requested file id must be non-empty."""
    resp = await file_client.post(
        "/v1/sessions/405bfe154d5c0e795a2b87021bc897bf/resources/files:copy",
        json={"source_session_id": "b460374fc8e697b296708f52dc9d8179", "file_ids": [""]},
    )

    assert resp.status_code == 422, resp.text


@pytest.mark.asyncio
async def test_copy_files_rejects_duplicate_file_ids(
    file_client: httpx.AsyncClient,
) -> None:
    """Duplicate source ids are rejected instead of copied twice."""
    resp = await file_client.post(
        "/v1/sessions/405bfe154d5c0e795a2b87021bc897bf/resources/files:copy",
        json={
            "source_session_id": "b460374fc8e697b296708f52dc9d8179",
            "file_ids": ["247a8c2023856d2eabf41f938df8f032", "247a8c2023856d2eabf41f938df8f032"],
        },
    )

    assert resp.status_code == 400, resp.text
    assert resp.json()["error"]["code"] == "invalid_input"


@pytest.mark.asyncio
async def test_copy_files_multi_file_mapping(
    file_client: httpx.AsyncClient,
    file_store: Any,
) -> None:
    """A multi-file copy returns a complete source→new mapping."""
    f1 = await _upload_file(file_client, "b460374fc8e697b296708f52dc9d8179", "a.txt", b"aaa")
    f2 = await _upload_file(file_client, "b460374fc8e697b296708f52dc9d8179", "b.txt", b"bbb")

    resp = await file_client.post(
        "/v1/sessions/405bfe154d5c0e795a2b87021bc897bf/resources/files:copy",
        json={"source_session_id": "b460374fc8e697b296708f52dc9d8179", "file_ids": [f1, f2]},
    )
    assert resp.status_code == 200, resp.text
    mapping = resp.json()["mapping"]
    assert set(mapping.keys()) == {f1, f2}
    new_ids = {entry["new_id"] for entry in mapping.values()}
    assert len(new_ids) == 2
    for new_id in new_ids:
        assert file_store.get(new_id, session_id="405bfe154d5c0e795a2b87021bc897bf") is not None


@pytest.mark.asyncio
async def test_copy_files_from_grandparent_in_chain(
    file_client: httpx.AsyncClient,
    file_store: Any,
) -> None:
    """Copying from a grandparent (two levels up) is authorized."""
    gp_file = await _upload_file(
        file_client, "46b658cc1407206c877965810133b32f", "root.txt", b"grandparent"
    )

    resp = await file_client.post(
        "/v1/sessions/405bfe154d5c0e795a2b87021bc897bf/resources/files:copy",
        json={"source_session_id": "46b658cc1407206c877965810133b32f", "file_ids": [gp_file]},
    )
    assert resp.status_code == 200, resp.text
    new_id = resp.json()["mapping"][gp_file]["new_id"]
    assert file_store.get(new_id, session_id="405bfe154d5c0e795a2b87021bc897bf") is not None


@pytest.mark.asyncio
async def test_copy_files_rejects_source_outside_lineage(
    file_client: httpx.AsyncClient,
    file_store: Any,
) -> None:
    """A source session not in the destination's lineage is forbidden."""
    # conv_proxy is a top-level session with no link to conv_c's chain.
    foreign_file = await _upload_file(
        file_client, "79b22ebd2309e48fdeb450c65611d51b", "x.txt", b"foreign"
    )

    before = file_store.list(session_id="405bfe154d5c0e795a2b87021bc897bf").data

    resp = await file_client.post(
        "/v1/sessions/405bfe154d5c0e795a2b87021bc897bf/resources/files:copy",
        json={"source_session_id": "79b22ebd2309e48fdeb450c65611d51b", "file_ids": [foreign_file]},
    )
    assert resp.status_code == 403
    assert resp.json()["error"]["code"] == "forbidden"

    # Nothing was copied into the destination.
    after = file_store.list(session_id="405bfe154d5c0e795a2b87021bc897bf").data
    assert len(after) == len(before)


@pytest.mark.asyncio
async def test_copy_files_missing_source_file_is_all_or_nothing(
    file_client: httpx.AsyncClient,
    file_store: Any,
) -> None:
    """A missing source file fails the whole request with no partial copy."""
    good = await _upload_file(file_client, "b460374fc8e697b296708f52dc9d8179", "good.txt", b"ok")

    before = file_store.list(session_id="405bfe154d5c0e795a2b87021bc897bf").data

    resp = await file_client.post(
        "/v1/sessions/405bfe154d5c0e795a2b87021bc897bf/resources/files:copy",
        json={
            "source_session_id": "b460374fc8e697b296708f52dc9d8179",
            "file_ids": [good, "65f7ae83b2200f8c848848e9afc4b8af"],
        },
    )
    assert resp.status_code == 404
    assert resp.json()["error"]["code"] == "not_found"

    # The valid file in the batch must NOT have been committed: validation
    # is all-or-nothing, so the destination is unchanged.
    after = file_store.list(session_id="405bfe154d5c0e795a2b87021bc897bf").data
    assert len(after) == len(before)


@pytest.mark.asyncio
async def test_copy_files_missing_blob_surfaces_before_any_write(
    file_client: httpx.AsyncClient,
    file_store: Any,
    artifact_store: _InMemoryArtifactStore,
) -> None:
    """A source row whose blob is gone fails the request before any child write.

    The metadata-only validation probes ``artifact_store.exists`` (a cheap
    metadata check, not a blob read), so a dangling row — present metadata,
    absent blob — is caught during validation and copies nothing, preserving
    the "missing blob surfaces before any child row is created" guarantee.
    """
    good = await _upload_file(file_client, "b460374fc8e697b296708f52dc9d8179", "good.txt", b"ok")
    dangling = await _upload_file(
        file_client, "b460374fc8e697b296708f52dc9d8179", "gone.txt", b"bye"
    )
    # Drop the blob but leave the metadata row — a dangling source.
    artifact_store.delete(dangling)
    before = file_store.list(session_id="405bfe154d5c0e795a2b87021bc897bf").data

    resp = await file_client.post(
        "/v1/sessions/405bfe154d5c0e795a2b87021bc897bf/resources/files:copy",
        json={
            "source_session_id": "b460374fc8e697b296708f52dc9d8179",
            "file_ids": [good, dangling],
        },
    )
    assert resp.status_code == 404, resp.text
    assert resp.json()["error"]["code"] == "not_found"
    # The valid file in the batch was NOT committed — validation is all-or-nothing.
    after = file_store.list(session_id="405bfe154d5c0e795a2b87021bc897bf").data
    assert len(after) == len(before)


@pytest.mark.asyncio
async def test_copy_files_midbatch_write_failure_persists_no_resource_events(
    file_client: httpx.AsyncClient,
    file_store: Any,
    artifact_store: _InMemoryArtifactStore,
    file_conv_store: _ConversationStore,
) -> None:
    """A write that fails mid-batch leaves no rows AND no resource events.

    Resource events fire only after every write lands, so a second-file
    failure rolls back the first file's row/blob and never persists a
    ``session.resource.created`` for it — clients must not see a phantom
    file that was rolled back.
    """
    f1 = await _upload_file(file_client, "b460374fc8e697b296708f52dc9d8179", "a.txt", b"aa")
    f2 = await _upload_file(file_client, "b460374fc8e697b296708f52dc9d8179", "b.txt", b"bb")
    file_conv_store.appended_items.clear()
    before = file_store.list(session_id="405bfe154d5c0e795a2b87021bc897bf").data

    real_put = artifact_store.put
    calls = {"n": 0}

    def _put_then_fail(key: str, data: bytes) -> None:
        calls["n"] += 1
        if calls["n"] == 2:
            raise RuntimeError("blob backend down")
        real_put(key, data)

    artifact_store.put = _put_then_fail  # type: ignore[assignment]

    resp = await file_client.post(
        "/v1/sessions/405bfe154d5c0e795a2b87021bc897bf/resources/files:copy",
        json={"source_session_id": "b460374fc8e697b296708f52dc9d8179", "file_ids": [f1, f2]},
    )
    assert resp.status_code == 500, resp.text
    assert resp.json()["error"]["code"] == "internal_error"
    assert "Failed to copy files" in resp.json()["error"]["message"]

    # First file's row + blob rolled back: destination unchanged.
    after = file_store.list(session_id="405bfe154d5c0e795a2b87021bc897bf").data
    assert len(after) == len(before)
    # No phantom resource event persisted for the rolled-back first file.
    events = [i for i in file_conv_store.appended_items if i.type == "resource_event"]
    assert events == [], f"rolled-back copy must persist no resource events, got {events}"


@pytest.mark.asyncio
async def test_copy_files_cancelled_mid_write_still_publishes_and_persists_events(
    file_client: httpx.AsyncClient,
    file_store: Any,
    artifact_store: _InMemoryArtifactStore,
    file_conv_store: _ConversationStore,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A copy cancelled mid-write still finishes its blobs and emits/persists resource events."""
    from omnigent.entities.conversation import ResourceEventData
    from omnigent.runtime import session_stream

    parent_id = "b460374fc8e697b296708f52dc9d8179"
    child_id = "405bfe154d5c0e795a2b87021bc897bf"
    f1 = await _upload_file(file_client, parent_id, "a.txt", b"aa")
    f2 = await _upload_file(file_client, parent_id, "b.txt", b"bb")
    file_conv_store.appended_items.clear()

    writing, release = threading.Event(), threading.Event()
    published: list[dict[str, Any]] = []
    real_publish = session_stream.publish

    def recording_publish(session: str, payload: dict[str, Any]) -> None:
        if session == child_id:
            published.append(payload)
        real_publish(session, payload)

    monkeypatch.setattr(session_stream, "publish", recording_publish)

    real_put = artifact_store.put
    blocked_once = False

    def blocked_put(key: str, data: bytes) -> None:
        nonlocal blocked_once
        if not blocked_once:
            blocked_once = True
            writing.set()
            assert release.wait(10), "test never released the destination blob write"
        real_put(key, data)

    monkeypatch.setattr(artifact_store, "put", blocked_put)

    try:
        copy_task = asyncio.create_task(
            file_client.post(
                f"/v1/sessions/{child_id}/resources/files:copy",
                json={"source_session_id": parent_id, "file_ids": [f1, f2]},
            )
        )
        assert await asyncio.to_thread(writing.wait, 10)
        copy_task.cancel()
        await asyncio.sleep(0.05)
        # Joined cancellation waits for the copy and its event publication.
        assert not copy_task.done()
    finally:
        release.set()

    with pytest.raises(asyncio.CancelledError):
        await copy_task

    copied = file_store.list(session_id=child_id).data
    assert {f.filename for f in copied} == {"a.txt", "b.txt"}
    copied_ids = {f.id for f in copied}
    for file_id in copied_ids:
        assert artifact_store.exists(file_id)

    published_ids = {
        event["resource"]["id"]
        for event in published
        if event.get("type") == "session.resource.created"
    }
    assert published_ids == copied_ids

    persisted_events = [
        item.data
        for item in file_conv_store.appended_items
        if item.type == "resource_event" and isinstance(item.data, ResourceEventData)
    ]
    assert {
        event.resource_id
        for event in persisted_events
        if event.event_type == "session.resource.created"
    } == copied_ids


@pytest.mark.asyncio
async def test_copy_files_rollback_deletes_blobs_when_row_delete_fails(
    file_client: httpx.AsyncClient,
    file_store: Any,
    artifact_store: _InMemoryArtifactStore,
    monkeypatch: pytest.MonkeyPatch,
    caplog: pytest.LogCaptureFixture,
) -> None:
    """Rollback still attempts blob cleanup if row cleanup fails."""
    f1 = await _upload_file(file_client, "b460374fc8e697b296708f52dc9d8179", "a.txt", b"aa")
    f2 = await _upload_file(file_client, "b460374fc8e697b296708f52dc9d8179", "b.txt", b"bb")

    real_put = artifact_store.put
    calls = {"n": 0}

    def _put_then_fail(key: str, data: bytes) -> None:
        calls["n"] += 1
        if calls["n"] == 2:
            raise RuntimeError("blob backend down")
        real_put(key, data)

    deleted_blobs: list[str] = []
    real_artifact_delete = artifact_store.delete

    def _record_blob_delete(key: str) -> None:
        deleted_blobs.append(key)
        real_artifact_delete(key)

    def _row_delete_fails(file_id: str, *, session_id: str) -> bool:
        del file_id, session_id
        raise RuntimeError("row delete down")

    artifact_store.put = _put_then_fail  # type: ignore[assignment]
    artifact_store.delete = _record_blob_delete  # type: ignore[assignment]
    monkeypatch.setattr(file_store, "delete", _row_delete_fails)
    caplog.set_level(logging.WARNING, logger="omnigent.server.routes.sessions")

    resp = await file_client.post(
        "/v1/sessions/405bfe154d5c0e795a2b87021bc897bf/resources/files:copy",
        json={"source_session_id": "b460374fc8e697b296708f52dc9d8179", "file_ids": [f1, f2]},
    )

    assert resp.status_code == 500, resp.text
    assert len(deleted_blobs) == 2
    assert "Failed to delete copied file row during rollback" in caplog.text


@pytest.mark.asyncio
async def test_copy_files_rollback_logs_blob_delete_failures(
    file_client: httpx.AsyncClient,
    file_store: Any,
    artifact_store: _InMemoryArtifactStore,
    monkeypatch: pytest.MonkeyPatch,
    caplog: pytest.LogCaptureFixture,
) -> None:
    """Rollback logs blob cleanup failures after deleting rows."""
    f1 = await _upload_file(file_client, "b460374fc8e697b296708f52dc9d8179", "a.txt", b"aa")
    f2 = await _upload_file(file_client, "b460374fc8e697b296708f52dc9d8179", "b.txt", b"bb")

    real_put = artifact_store.put
    calls = {"n": 0}

    def _put_then_fail(key: str, data: bytes) -> None:
        calls["n"] += 1
        if calls["n"] == 2:
            raise RuntimeError("blob backend down")
        real_put(key, data)

    deleted_rows: list[str] = []
    real_file_delete = file_store.delete

    def _record_row_delete(file_id: str, *, session_id: str) -> bool:
        deleted_rows.append(file_id)
        return real_file_delete(file_id, session_id=session_id)

    def _blob_delete_fails(key: str) -> None:
        del key
        raise RuntimeError("blob delete down")

    artifact_store.put = _put_then_fail  # type: ignore[assignment]
    artifact_store.delete = _blob_delete_fails  # type: ignore[assignment]
    monkeypatch.setattr(file_store, "delete", _record_row_delete)
    caplog.set_level(logging.WARNING, logger="omnigent.server.routes.sessions")

    resp = await file_client.post(
        "/v1/sessions/405bfe154d5c0e795a2b87021bc897bf/resources/files:copy",
        json={"source_session_id": "b460374fc8e697b296708f52dc9d8179", "file_ids": [f1, f2]},
    )

    assert resp.status_code == 500, resp.text
    assert len(deleted_rows) == 2
    assert "Failed to delete copied file blob during rollback" in caplog.text


@pytest.mark.asyncio
async def test_copy_files_self_source_is_rejected(
    file_client: httpx.AsyncClient,
    file_store: Any,
) -> None:
    """A session may not name ITSELF as the source — lineage is ancestors only."""
    own = await _upload_file(file_client, "405bfe154d5c0e795a2b87021bc897bf", "self.txt", b"mine")
    before = file_store.list(session_id="405bfe154d5c0e795a2b87021bc897bf").data

    resp = await file_client.post(
        "/v1/sessions/405bfe154d5c0e795a2b87021bc897bf/resources/files:copy",
        json={"source_session_id": "405bfe154d5c0e795a2b87021bc897bf", "file_ids": [own]},
    )
    assert resp.status_code == 403, resp.text
    assert resp.json()["error"]["code"] == "forbidden"

    # Nothing copied — the destination is unchanged.
    after = file_store.list(session_id="405bfe154d5c0e795a2b87021bc897bf").data
    assert len(after) == len(before)


@pytest.mark.asyncio
async def test_copy_files_rejects_over_count_before_any_blob_read(
    file_client: httpx.AsyncClient,
    file_store: Any,
    artifact_store: _InMemoryArtifactStore,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Over the file-count limit → 400, with NO blob reads and no copies.

    The cap is enforced from metadata during validation, so a rejected
    request must not call ``artifact_store.get`` even once — that is the
    whole point of the bound (a rejected request never buffers a blob).
    """
    import omnigent.server.server_config as server_config

    monkeypatch.setattr(server_config, "copy_file_count_limit", lambda: 2)
    f1 = await _upload_file(file_client, "b460374fc8e697b296708f52dc9d8179", "a.txt", b"a")
    f2 = await _upload_file(file_client, "b460374fc8e697b296708f52dc9d8179", "b.txt", b"b")
    f3 = await _upload_file(file_client, "b460374fc8e697b296708f52dc9d8179", "c.txt", b"c")
    before = file_store.list(session_id="405bfe154d5c0e795a2b87021bc897bf").data

    get_calls = {"n": 0}
    real_get = artifact_store.get

    def _counting_get(key: str) -> bytes:
        get_calls["n"] += 1
        return real_get(key)

    artifact_store.get = _counting_get  # type: ignore[assignment]

    resp = await file_client.post(
        "/v1/sessions/405bfe154d5c0e795a2b87021bc897bf/resources/files:copy",
        json={"source_session_id": "b460374fc8e697b296708f52dc9d8179", "file_ids": [f1, f2, f3]},
    )
    assert resp.status_code == 400, resp.text
    assert resp.json()["error"]["code"] == "invalid_input"
    # No blob was read and nothing was copied.
    assert get_calls["n"] == 0
    after = file_store.list(session_id="405bfe154d5c0e795a2b87021bc897bf").data
    assert len(after) == len(before)


@pytest.mark.asyncio
async def test_copy_files_rejects_over_total_bytes_before_any_blob_read(
    file_client: httpx.AsyncClient,
    file_store: Any,
    artifact_store: _InMemoryArtifactStore,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Over the total-bytes limit → 400, with NO blob reads and no copies."""
    import omnigent.server.server_config as server_config

    monkeypatch.setattr(server_config, "copy_total_bytes_limit", lambda: 5)
    f1 = await _upload_file(file_client, "b460374fc8e697b296708f52dc9d8179", "a.txt", b"aaa")
    f2 = await _upload_file(file_client, "b460374fc8e697b296708f52dc9d8179", "b.txt", b"bbb")
    before = file_store.list(session_id="405bfe154d5c0e795a2b87021bc897bf").data

    get_calls = {"n": 0}
    real_get = artifact_store.get

    def _counting_get(key: str) -> bytes:
        get_calls["n"] += 1
        return real_get(key)

    artifact_store.get = _counting_get  # type: ignore[assignment]

    resp = await file_client.post(
        "/v1/sessions/405bfe154d5c0e795a2b87021bc897bf/resources/files:copy",
        json={"source_session_id": "b460374fc8e697b296708f52dc9d8179", "file_ids": [f1, f2]},
    )
    assert resp.status_code == 400, resp.text
    assert resp.json()["error"]["code"] == "invalid_input"
    assert get_calls["n"] == 0
    after = file_store.list(session_id="405bfe154d5c0e795a2b87021bc897bf").data
    assert len(after) == len(before)


@pytest.mark.asyncio
async def test_copy_files_at_limit_boundary_succeeds(
    file_client: httpx.AsyncClient,
    file_store: Any,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Exactly at the count and total-bytes limits → succeeds."""
    import omnigent.server.server_config as server_config

    monkeypatch.setattr(server_config, "copy_file_count_limit", lambda: 2)
    monkeypatch.setattr(server_config, "copy_total_bytes_limit", lambda: 6)
    f1 = await _upload_file(file_client, "b460374fc8e697b296708f52dc9d8179", "a.txt", b"aaa")
    f2 = await _upload_file(file_client, "b460374fc8e697b296708f52dc9d8179", "b.txt", b"bbb")

    resp = await file_client.post(
        "/v1/sessions/405bfe154d5c0e795a2b87021bc897bf/resources/files:copy",
        json={"source_session_id": "b460374fc8e697b296708f52dc9d8179", "file_ids": [f1, f2]},
    )
    assert resp.status_code == 200, resp.text
    mapping = resp.json()["mapping"]
    assert set(mapping.keys()) == {f1, f2}


@pytest.mark.asyncio
async def test_copy_files_then_download_returns_bytes(
    file_client: httpx.AsyncClient,
) -> None:
    """After copy, the child can download the copied content."""
    parent_file = await _upload_file(
        file_client, "b460374fc8e697b296708f52dc9d8179", "payload.bin", b"\x00\x01\x02data"
    )

    copy_resp = await file_client.post(
        "/v1/sessions/405bfe154d5c0e795a2b87021bc897bf/resources/files:copy",
        json={"source_session_id": "b460374fc8e697b296708f52dc9d8179", "file_ids": [parent_file]},
    )
    new_id = copy_resp.json()["mapping"][parent_file]["new_id"]

    resp = await file_client.get(
        f"/v1/sessions/405bfe154d5c0e795a2b87021bc897bf/resources/files/{new_id}/content",
    )
    assert resp.status_code == 200
    assert resp.content == b"\x00\x01\x02data"


# ── Phase 1d: integration hardening tests ────────────────────────


@pytest.mark.asyncio
async def test_files_route_not_captured_as_resource_id(
    file_client: httpx.AsyncClient,
) -> None:
    """'files' is a typed collection route, not a resource id."""
    resp = await file_client.get(
        "/v1/sessions/79b22ebd2309e48fdeb450c65611d51b/resources/files",
    )
    assert resp.status_code == 200
    assert resp.json()["object"] == "list"


@pytest.mark.asyncio
@pytest.mark.parametrize("multiple", [False, True])
async def test_repository_branches_use_stored_launch_targets(
    app: FastAPI, client: httpx.AsyncClient, multiple: bool
) -> None:
    from omnigent.server.managed_hosts import managed_repo_labels

    session_id = "79b22ebd2309e48fdeb450c65611d51b"
    conversation = app.state.test_conversation_store.get_conversation(session_id)
    urls = (
        ["https://github.com/one/api", "https://github.com/two/api"]
        if multiple
        else ["https://github.com/one/api"]
    )
    conversation.labels = managed_repo_labels([f"{url}#main" for url in urls])
    conversation.workspace = "/sandbox/workspace"
    original_labels = dict(conversation.labels)
    payload = {"repositories": [{"url": url, "branch": "feature", "pushed": True} for url in urls]}
    runner = _FakeRunnerClient(payload=payload)
    set_runner_router(_FakeRunnerRouter(runner))  # type: ignore[arg-type]
    path = f"/v1/sessions/{session_id}/resources/repository-branches"

    response = await client.get(
        path, params={"repositories": '[{"url":"file:///secret","path":"../../secret"}]'}
    )

    assert response.status_code == 200, response.text
    assert response.json() == payload
    assert runner.calls == [("GET", path)]
    assert json.loads(runner.get_params[0]["repositories"]) == [
        {"url": url, "path": name if multiple else ""}
        for url, name in zip(urls, ["one__api", "two__api"], strict=False)
    ]
    assert conversation.labels == original_labels


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "source_state",
    ["offline-host", "live-host", "old-runner", "old-host", "timeout", "unbound-runner"],
)
async def test_repository_branches_fall_back_without_waking_source(
    app: FastAPI, client: httpx.AsyncClient, monkeypatch: pytest.MonkeyPatch, source_state: str
) -> None:
    from omnigent.server.managed_hosts import managed_repo_labels
    from omnigent.server.routes import _host_filesystem
    from omnigent.server.routes.sessions import routes_resources

    session_id = "79b22ebd2309e48fdeb450c65611d51b"
    url = "https://github.com/one/api"
    conversation = app.state.test_conversation_store.get_conversation(session_id)
    conversation.labels = managed_repo_labels([f"{url}#main"])
    conversation.workspace = "/sandbox/workspace"
    conversation.host_id = "source-host"
    monkeypatch.setattr(app.state.test_host_registry, "get", lambda _host_id: object())
    wake = Mock(side_effect=AssertionError("Branch suggestions must not wake the source"))
    monkeypatch.setattr(routes_resources, "ensure_runner_connected", wake)
    runner = _FakeRunnerRouter(
        _FakeRunnerClient(payload={"detail": "Not Found"}, status_code=404)
        if source_state == "old-runner"
        else _OfflineRunnerClient()  # type: ignore[arg-type]
    )
    if source_state == "unbound-runner":
        monkeypatch.setattr(
            runner,
            "client_for_session_resources",
            Mock(
                side_effect=OmnigentError(
                    "Session is not bound to a runner", code=ErrorCode.CONFLICT
                )
            ),
        )
    set_runner_router(runner)  # type: ignore[arg-type]
    host_reads = []

    async def read(**kwargs):
        host_reads.append(kwargs)
        assert kwargs["op"] == "repository_branches"
        assert kwargs["workspace"] == conversation.workspace
        assert kwargs["params"] == {"repositories": [{"url": url, "path": ""}]}
        if source_state == "offline-host":
            raise _host_filesystem.HostFsUnavailableError("offline")
        if source_state == "old-host":
            raise _host_filesystem.HostFsError(400, "invalid_request", "unknown fs op")
        if source_state == "timeout":
            raise TimeoutError("Repository branch lookup deadline expired")
        return {"repositories": [{"url": url, "branch": "feature", "pushed": False}]}

    monkeypatch.setattr(_host_filesystem, "read_workspace_from_host", read)
    response = await client.get(f"/v1/sessions/{session_id}/resources/repository-branches")
    assert response.status_code == 200, response.text
    assert response.json() == {
        "repositories": [
            {
                "url": url,
                "branch": "feature" if source_state == "live-host" else None,
                "pushed": False if source_state == "live-host" else None,
            }
        ]
    }
    assert len(host_reads) == (0 if source_state in {"old-runner", "unbound-runner"} else 1)
    wake.assert_not_called()


@pytest.mark.asyncio
@pytest.mark.parametrize("granted", [False, True])
async def test_repository_branches_require_session_read_access(
    runner_globals_reset: None, granted: bool
) -> None:
    del runner_globals_reset
    session_id = "79b22ebd2309e48fdeb450c65611d51b"
    permissions = _StubPermissionStore()
    if granted:
        permissions.add_grant("alice@example.com", session_id, LEVEL_READ)
    app = _sessions_app(
        _ConversationStore(),
        auth_provider=UnifiedAuthProvider(source="header", local_single_user=False),
        permission_store=permissions,
    )
    async with httpx.AsyncClient(
        transport=httpx.ASGITransport(app=app), base_url="http://server"
    ) as client:
        response = await client.get(
            f"/v1/sessions/{session_id}/resources/repository-branches",
            headers={"X-Forwarded-Email": "alice@example.com"},
        )
    assert response.status_code == (200 if granted else 404)
    if granted:
        assert response.json() == {"repositories": []}


@pytest.mark.asyncio
async def test_github_info_proxies_to_runner(client: httpx.AsyncClient) -> None:
    """GET /resources/github proxies to the runner and returns its payload.

    Also guards route ordering: registered before the generic
    ``/resources/{resource_id}`` lookup so ``github`` is not a resource id.
    """
    payload = {
        "object": "session.github.info",
        "available": True,
        "authenticated": True,
        "branch": "feature",
        "base_ref": "main",
        "pr": None,
    }
    fake_runner = _FakeRunnerClient(payload=payload)
    set_runner_router(_FakeRunnerRouter(fake_runner))  # type: ignore[arg-type]

    resp = await client.get("/v1/sessions/79b22ebd2309e48fdeb450c65611d51b/resources/github")

    assert resp.status_code == 200
    assert resp.json() == payload
    assert (
        "GET",
        "/v1/sessions/79b22ebd2309e48fdeb450c65611d51b/resources/github",
    ) in fake_runner.calls


@pytest.mark.asyncio
async def test_only_a_github_info_poll_lets_the_runner_answer_from_its_previous_read(
    client: httpx.AsyncClient,
) -> None:
    """A client's poll forwards ``allow_cached``; other reads ask the runner for a fresh one."""
    runner = _FakeRunnerClient(payload={"object": "session.github.info", "available": True})
    set_runner_router(_FakeRunnerRouter(runner))  # type: ignore[arg-type]
    path = "/v1/sessions/79b22ebd2309e48fdeb450c65611d51b/resources/github"

    polled = await client.get(path, params={"allow_cached": "true"})
    plain = await client.get(path)

    assert (polled.status_code, plain.status_code) == (200, 200)
    # With permissions off both reads are the owner's, so both ask for the account's rights.
    assert runner.get_params == [
        {"allow_cached": True, "account_rights": True},
        {"account_rights": True},
    ]


@pytest.mark.asyncio
@pytest.mark.parametrize("params", [{}, {"allow_cached": "true"}], ids=["one-shot", "poll"])
async def test_github_info_serves_a_tunnelled_runners_late_answer_unchanged(
    client: httpx.AsyncClient, params: dict[str, str]
) -> None:
    """A runner answer that arrives over the tunnel late and in parts is served unchanged."""
    from omnigent.runner.transports.ws_tunnel.frames import (
        HelloFrame,
        ResponseBodyFrame,
        ResponseEndFrame,
        ResponseHeadFrame,
    )
    from omnigent.runner.transports.ws_tunnel.registry import TunnelRegistry
    from omnigent.runner.transports.ws_tunnel.transport import WSTunnelTransport

    class _QuietRunnerSocket:
        async def send_text(self, data: str) -> None:
            return None

        async def receive_text(self) -> str:
            return await asyncio.Future()

    registry = TunnelRegistry()
    hello = HelloFrame(runner_version="0.1.0", frame_protocol_version=1, harnesses=[], envs=[])
    registry.register("runner_one", _QuietRunnerSocket(), hello)
    runner_client = httpx.AsyncClient(
        transport=WSTunnelTransport(registry, "runner_one"),
        base_url="http://runner",
        timeout=httpx.Timeout(5.0, read=None),
    )
    set_runner_router(_FakeRunnerRouter(runner_client))  # type: ignore[arg-type]
    payload = {"object": "session.github.info", "available": True, "pr": None}

    read = asyncio.create_task(
        client.get("/v1/sessions/79b22ebd2309e48fdeb450c65611d51b/resources/github", params=params)
    )
    session = registry.get("runner_one")
    assert session is not None
    await poll_until_async(lambda: len(session.in_flight) == 1, timeout_s=budget(5))
    request_id = next(iter(session.in_flight))
    await asyncio.sleep(0.2)
    registry.route_response_frame(
        "runner_one",
        ResponseHeadFrame(
            id=request_id, status=200, headers=[["content-type", "application/json"]]
        ),
    )
    await asyncio.sleep(0.2)
    registry.route_response_frame(
        "runner_one", ResponseBodyFrame(id=request_id, body=json.dumps(payload), encoding="utf-8")
    )
    registry.route_response_frame("runner_one", ResponseEndFrame(id=request_id))
    resp = await asyncio.wait_for(read, timeout=budget(5))
    await runner_client.aclose()

    assert resp.status_code == 200, resp.text
    assert resp.json() == payload
    assert not session.in_flight


def _pr_app(db_uri: str, **router_options: Any) -> FastAPI:
    """App whose sessions keep their pull requests in a real SQLite store."""
    SqlAlchemyConversationStore(db_uri).create_conversation(conversation_id=_PR_SESSION)
    conversation_store = _ConversationStore()
    conversation_store.storage_location = db_uri  # type: ignore[attr-defined]
    return _sessions_app(conversation_store, **router_options)


@pytest.fixture
async def pr_client(runner_globals_reset: None, db_uri: str) -> AsyncIterator[httpx.AsyncClient]:
    del runner_globals_reset
    transport = httpx.ASGITransport(app=_pr_app(db_uri))
    async with httpx.AsyncClient(transport=transport, base_url="http://server") as c:
        yield c


def _reported_pr(url: str, number: int, relationship: str) -> dict[str, object]:
    return {
        "url": url,
        "provider": "github",
        "host": "github.com",
        "repository": url.removeprefix("https://github.com/").split("/pull/")[0],
        "number": number,
        "relationship": relationship,
        "source": "native_hook",
        "first_seen_at": 100.0,
        "last_seen_at": 100.0,
        "title": None,
        "title_checked_at": 0,
        "title_lookup_timed_out": False,
    }


_PR_SESSION = "79b22ebd2309e48fdeb450c65611d51b"
_FIRST_PR = "https://github.com/example/one/pull/42"
_SECOND_PR = "https://github.com/example/two/pull/7"


def _pr_info(selected: str = _FIRST_PR) -> dict[str, object]:
    return {
        "object": "session.github.info",
        "available": True,
        "tracking_available": True,
        "prs": [
            _reported_pr(_FIRST_PR, 42, "created"),
            _reported_pr(_SECOND_PR, 7, "inferred"),
        ],
        "selected_pr_url": selected,
        "pr": {"number": 42, "title": "Ship it", "state": "OPEN", "url": _FIRST_PR},
    }


class _WrongReplicaRunnerClient:
    """Runner client on a sharded deployment whose tunnel is on another replica."""

    async def post(self, url: str, **_kwargs: Any) -> Any:
        raise OmnigentError(f"runner is on another replica ({url})", code=ErrorCode.WRONG_REPLICA)


@pytest.mark.asyncio
async def test_session_pull_requests_stay_listed_and_unlinkable_offline(
    pr_client: httpx.AsyncClient,
) -> None:
    """The server keeps what the runner reports, so the tab still works while it sleeps."""
    set_runner_router(_FakeRunnerRouter(_FakeRunnerClient(payload=_pr_info())))  # type: ignore[arg-type]
    live = await pr_client.get(f"/v1/sessions/{_PR_SESSION}/resources/github")
    assert live.status_code == 200, live.text
    assert [pr["url"] for pr in live.json()["prs"]] == [_FIRST_PR, _SECOND_PR]
    assert live.json()["prs"][0]["state"] == "OPEN"

    set_runner_router(_FakeRunnerRouter(_OfflineRunnerClient()))  # type: ignore[arg-type]
    assert (await pr_client.get(f"/v1/sessions/{_PR_SESSION}/resources/github")).status_code == 503
    listed = await pr_client.get(f"/v1/sessions/{_PR_SESSION}/pull-requests")
    assert [pr["url"] for pr in listed.json()["data"]] == [_FIRST_PR, _SECOND_PR]
    assert (listed.json()["data"][0]["title"], listed.json()["data"][0]["state"]) == (
        "Ship it",
        "OPEN",
    )
    unlinked = await pr_client.delete(
        f"/v1/sessions/{_PR_SESSION}/pull-requests", params={"url": _FIRST_PR}
    )
    assert unlinked.status_code == 200, unlinked.text
    assert [pr["url"] for pr in unlinked.json()["data"]] == [_SECOND_PR]


@pytest.mark.asyncio
async def test_the_server_vouches_for_its_prs_and_owns_unlinks(
    pr_client: httpx.AsyncClient,
) -> None:
    runner = _FakeRunnerClient(payload=_pr_info())
    set_runner_router(_FakeRunnerRouter(runner))  # type: ignore[arg-type]
    path = f"/v1/sessions/{_PR_SESSION}/resources/github"

    def vouched() -> dict[str, Any]:
        # The vouch alone: with permissions off every read is the owner's, asking for its rights.
        return {
            key: value
            for key, value in (runner.get_params[-1] or {}).items()
            if key != "account_rights"
        }

    # The first read imports the host's list; until then the host's own list decides.
    await pr_client.get(path)
    assert vouched() == {}

    # Unlinked offline, the PR stays unlinked though the host still reports and selects it.
    set_runner_router(_FakeRunnerRouter(_OfflineRunnerClient()))  # type: ignore[arg-type]
    await pr_client.delete(f"/v1/sessions/{_PR_SESSION}/pull-requests", params={"url": _FIRST_PR})
    set_runner_router(_FakeRunnerRouter(runner))  # type: ignore[arg-type]
    refreshed = await pr_client.get(path)
    assert vouched() == {"server_tracked": True, "default_pr_url": _SECOND_PR}
    assert [pr["url"] for pr in refreshed.json()["prs"]] == [_SECOND_PR]
    assert "selected_pr_url" not in refreshed.json()

    # A PR the session doesn't link is refused before the host is asked.
    asked = len(runner.get_params)
    refused = await pr_client.get(path, params={"pr_url": _FIRST_PR})
    assert refused.status_code == 400
    assert len(runner.get_params) == asked

    # Relinking clears the unlink, and later requests vouch for the PR.
    linked = await pr_client.post(f"{path}/prs", json={"url": _FIRST_PR, "action": "attach"})
    assert linked.status_code == 200, linked.text
    assert [pr["url"] for pr in linked.json()["prs"]] == [_FIRST_PR, _SECOND_PR]
    await pr_client.get(path, params={"pr_url": _FIRST_PR})
    assert vouched() == {"pr_url": _FIRST_PR, "server_tracked": True}
    labels = await pr_client.get(f"{path}/labels", params={"pr_url": _FIRST_PR})
    assert labels.status_code == 200, labels.text
    assert vouched() == {"pr_url": _FIRST_PR, "server_tracked": True}

    # Online, an unlink also reaches the runner, so its own list stops reporting the PR.
    await pr_client.delete(f"/v1/sessions/{_PR_SESSION}/pull-requests", params={"url": _FIRST_PR})
    assert runner.post_json_calls[-1][1]["action"] == "remove"


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("features", "stamp"),
    [(None, None), ("", True), ("-github_read_budget", False), ("github_etag_reads", True)],
    ids=["outside-a-server", "default-on", "off", "etag-reads-on"],
)
async def test_the_server_stamps_its_read_budget_on_every_github_request(
    pr_client: httpx.AsyncClient,
    monkeypatch: pytest.MonkeyPatch,
    features: str | None,
    stamp: bool | None,
) -> None:
    from omnigent.server import feature_flags

    if features is not None:
        flags = feature_flags.resolve_feature_flags({feature_flags.FEATURES_ENV_VAR: features})
        monkeypatch.setattr(feature_flags, "_serving_feature_flags", lambda: flags)
    runner = _FakeRunnerClient(payload=_pr_info())
    set_runner_router(_FakeRunnerRouter(runner))  # type: ignore[arg-type]
    path = f"/v1/sessions/{_PR_SESSION}/resources/github"

    # github_etag_reads is off unless turned on, and stamped beside the budget.
    etag_reads = None if features is None else features == "github_etag_reads"
    for read in (path, f"{path}/changes"):
        assert (await pr_client.get(read)).status_code == 200
        assert (runner.get_params[-1] or {}).get("github_read_budget") is stamp
        assert (runner.get_params[-1] or {}).get("github_etag_reads") is etag_reads

    # A write's stamp also goes in the runner's query, where the runner reads it.
    labels = {"pr_url": _FIRST_PR, "add": ["bug"], "remove": []}
    await pr_client.post(f"{path}/prs", json={"url": _FIRST_PR, "action": "attach"})
    assert (await pr_client.post(f"{path}/labels", json=labels)).status_code == 200
    expected = (
        ""
        if stamp is None
        else f"?github_read_budget={str(stamp).lower()}"
        f"&github_etag_reads={str(etag_reads).lower()}"
    )
    assert runner.post_json_calls[-1][0] == f"{path}/labels{expected}"


def _association_reply(selected: str | None = None) -> dict[str, object]:
    """A newer runner's answer to a link or unlink that asked for only the session's links."""
    first = {**_reported_pr(_FIRST_PR, 42, "attached"), "state": "OPEN", "title": "Ship it"}
    return {
        "reply": "association",
        "tracking_available": True,
        "prs": [first, _reported_pr(_SECOND_PR, 7, "inferred")],
        **({"selected_pr_url": selected} if selected else {}),
    }


@pytest.mark.asyncio
@pytest.mark.parametrize("runner_reply", ["association", "full"], ids=["new_runner", "old_runner"])
async def test_links_and_unlinks_ask_for_only_the_sessions_links(
    pr_client: httpx.AsyncClient, runner_reply: str
) -> None:
    """A client's opt-in and every unlink reach the runner; an older runner's full read works."""
    payload = _association_reply(_FIRST_PR) if runner_reply == "association" else _pr_info()
    runner = _FakeRunnerClient(payload=payload)
    set_runner_router(_FakeRunnerRouter(runner))  # type: ignore[arg-type]
    path = f"/v1/sessions/{_PR_SESSION}/resources/github/prs"

    # An older web client sends no opt-in, so the runner reads the whole panel as before.
    plain = await pr_client.post(path, json={"url": _FIRST_PR, "action": "attach"})
    assert plain.status_code == 200, plain.text
    assert "reply" not in runner.post_json_calls[-1][1]

    linked = await pr_client.post(
        path, json={"url": _FIRST_PR, "action": "attach", "reply": "association"}
    )
    assert linked.status_code == 200, linked.text
    assert runner.post_json_calls[-1][1]["reply"] == "association"
    assert linked.json()["selected_pr_url"] == _FIRST_PR
    assert [pr["url"] for pr in linked.json()["prs"]] == [_FIRST_PR, _SECOND_PR]
    listed = await pr_client.get(f"/v1/sessions/{_PR_SESSION}/pull-requests")
    assert (listed.json()["data"][0]["title"], listed.json()["data"][0]["state"]) == (
        "Ship it",
        "OPEN",
    )

    unlinked = await pr_client.delete(
        f"/v1/sessions/{_PR_SESSION}/pull-requests", params={"url": _FIRST_PR}
    )
    assert unlinked.status_code == 200, unlinked.text
    forwarded = runner.post_json_calls[-1][1]
    assert (forwarded["action"], forwarded["reply"]) == ("remove", "association")
    assert [pr["url"] for pr in unlinked.json()["data"]] == [_SECOND_PR]


@pytest.mark.asyncio
async def test_a_reply_with_only_links_does_not_count_as_a_read_of_their_states(
    runner_globals_reset: None, db_uri: str
) -> None:
    """A turn's end still asks for a refresh after a link that read no PR states."""
    del runner_globals_reset
    noted: list[str] = []

    class _Refresher:
        def bind(self, _refresh: Any) -> None:
            pass

        def note_read(self, session_id: str, _requested_at: float) -> None:
            noted.append(session_id)

    app = _pr_app(db_uri, pull_request_refresher=_Refresher())
    runner = _FakeRunnerClient(payload=_association_reply(_FIRST_PR))
    set_runner_router(_FakeRunnerRouter(runner))  # type: ignore[arg-type]
    async with httpx.AsyncClient(
        transport=httpx.ASGITransport(app=app), base_url="http://server"
    ) as client:
        path = f"/v1/sessions/{_PR_SESSION}/resources/github"
        linked = await client.post(
            f"{path}/prs", json={"url": _FIRST_PR, "action": "attach", "reply": "association"}
        )
        assert linked.status_code == 200, linked.text
        assert noted == []
        runner._payload = _pr_info()
        assert (await client.get(path)).status_code == 200
        assert noted == [_PR_SESSION]


@pytest.mark.asyncio
async def test_a_cached_runner_answer_does_not_replace_a_newer_stored_state(
    pr_client: httpx.AsyncClient,
) -> None:
    """A runner answer from an earlier read is stored as of when that read began."""
    path = f"/v1/sessions/{_PR_SESSION}/resources/github"
    merged = {**_pr_info(), "pr": {**_pr_info()["pr"], "state": "MERGED"}}  # type: ignore[dict-item]
    set_runner_router(_FakeRunnerRouter(_FakeRunnerClient(payload=merged)))  # type: ignore[arg-type]
    assert (await pr_client.get(path)).status_code == 200

    cached = {**_pr_info(), "cache_age_s": 60.0}
    set_runner_router(_FakeRunnerRouter(_FakeRunnerClient(payload=cached)))  # type: ignore[arg-type]
    answered = await pr_client.get(path)
    assert answered.status_code == 200, answered.text
    assert "cache_age_s" not in answered.json()
    listed = await pr_client.get(f"/v1/sessions/{_PR_SESSION}/pull-requests")
    assert listed.json()["data"][0]["state"] == "MERGED"


@pytest.mark.asyncio
async def test_linking_checks_the_session_limit_before_asking_the_host(
    pr_client: httpx.AsyncClient, monkeypatch: pytest.MonkeyPatch
) -> None:
    from omnigent.stores import session_pull_request_store

    monkeypatch.setattr(session_pull_request_store, "MAX_PRS_PER_SESSION", 2)
    runner = _FakeRunnerClient(payload=_pr_info())
    set_runner_router(_FakeRunnerRouter(runner))  # type: ignore[arg-type]
    path = f"/v1/sessions/{_PR_SESSION}/resources/github"
    await pr_client.get(path)

    response = await pr_client.post(
        f"{path}/prs", json={"url": "https://github.com/example/three/pull/1", "action": "attach"}
    )
    assert response.status_code == 409
    assert runner.post_json_calls == []


@pytest.mark.asyncio
async def test_a_legacy_unlink_is_stored_once_the_host_accepts_it(
    pr_client: httpx.AsyncClient,
) -> None:
    """Web clients that predate stored PRs unlink through the host, as before."""
    runner = _FakeRunnerClient(payload=_pr_info())
    set_runner_router(_FakeRunnerRouter(runner))  # type: ignore[arg-type]
    path = f"/v1/sessions/{_PR_SESSION}/resources/github"
    listed = f"/v1/sessions/{_PR_SESSION}/pull-requests"
    await pr_client.get(path)
    body = {"url": _FIRST_PR, "action": "remove"}

    set_runner_router(_FakeRunnerRouter(_OfflineRunnerClient()))  # type: ignore[arg-type]
    assert (await pr_client.post(f"{path}/prs", json=body)).status_code == 503
    assert len((await pr_client.get(listed)).json()["data"]) == 2

    set_runner_router(_FakeRunnerRouter(runner))  # type: ignore[arg-type]
    unlinked = await pr_client.post(f"{path}/prs", json=body)
    assert unlinked.status_code == 200, unlinked.text
    assert [pr["url"] for pr in unlinked.json()["prs"]] == [_SECOND_PR]
    assert [pr["url"] for pr in (await pr_client.get(listed)).json()["data"]] == [_SECOND_PR]


class _OnlineRunnerRouter(_FakeRunnerRouter):
    """Routes to a runner whose tunnel is on this replica."""

    def runner_is_online(self, runner_id: str) -> bool:
        return runner_id == "runner_pr"


@pytest.mark.asyncio
async def test_a_listed_session_is_imported_from_its_runner_in_the_background(
    runner_globals_reset: None, db_uri: str
) -> None:
    """An idle session's PRs reach the server without anyone opening the session."""
    from omnigent.server.session_pull_requests import PullRequestRefresher

    del runner_globals_reset
    SqlAlchemyConversationStore(db_uri).create_conversation(conversation_id=_PR_SESSION)
    conversation_store = _ConversationStore()
    conversation_store.storage_location = db_uri  # type: ignore[attr-defined]
    conversation_store._conversations[_PR_SESSION].runner_id = "runner_pr"
    refresher = PullRequestRefresher()
    app = _sessions_app(conversation_store, pull_request_refresher=refresher)
    set_runner_router(_OnlineRunnerRouter(_FakeRunnerClient(payload=_pr_info())))  # type: ignore[arg-type]
    listed = f"/v1/sessions/{_PR_SESSION}/pull-requests"
    async with httpx.AsyncClient(
        transport=httpx.ASGITransport(app=app), base_url="http://server"
    ) as client:
        before = (await client.get(listed)).json()
        refresher.request(_PR_SESSION)
        await asyncio.sleep(0)
        while refresher._running:
            await asyncio.gather(*refresher._running.values())
        after = (await client.get(listed)).json()
    assert (before["data"], before["synced"]) == ([], False)
    assert [pr["url"] for pr in after["data"]] == [_FIRST_PR, _SECOND_PR]
    assert (after["synced"], after["data"][0]["state"]) == (True, "OPEN")


@pytest.mark.asyncio
async def test_background_pr_refreshes_and_plain_reads_ask_the_runner_for_a_fresh_read(
    runner_globals_reset: None, db_uri: str
) -> None:
    """Only a client's poll may take the runner's earlier read; refreshes after turns may not."""
    from omnigent.server.session_pull_requests import PullRequestRefresher

    del runner_globals_reset
    SqlAlchemyConversationStore(db_uri).create_conversation(conversation_id=_PR_SESSION)
    conversation_store = _ConversationStore()
    conversation_store.storage_location = db_uri  # type: ignore[attr-defined]
    conversation_store._conversations[_PR_SESSION].runner_id = "runner_pr"
    refresher = PullRequestRefresher()
    app = _sessions_app(conversation_store, pull_request_refresher=refresher)
    runner = _FakeRunnerClient(payload=_pr_info())
    set_runner_router(_OnlineRunnerRouter(runner))  # type: ignore[arg-type]
    async with httpx.AsyncClient(
        transport=httpx.ASGITransport(app=app), base_url="http://server"
    ) as client:
        refresher.request(_PR_SESSION)
        await asyncio.sleep(0)
        while refresher._running:
            await asyncio.gather(*refresher._running.values())
        plain = await client.get(f"/v1/sessions/{_PR_SESSION}/resources/github")
    assert plain.status_code == 200, plain.text
    gets = [url for method, url in runner.calls if method == "GET"]
    github_reads = [
        params or {}
        for url, params in zip(gets, runner.get_params, strict=True)
        if url.endswith("/resources/github")
    ]
    assert len(github_reads) == 2
    assert all("allow_cached" not in params for params in github_reads)
    # With permissions off the plain read is the owner's; the refresh has no caller to ask for.
    assert [params.get("account_rights") for params in github_reads] == [None, True]


@pytest.mark.asyncio
async def test_pull_request_list_pages_by_url(pr_client: httpx.AsyncClient) -> None:
    set_runner_router(_FakeRunnerRouter(_FakeRunnerClient(payload=_pr_info())))  # type: ignore[arg-type]
    await pr_client.get(f"/v1/sessions/{_PR_SESSION}/resources/github")
    path = f"/v1/sessions/{_PR_SESSION}/pull-requests"

    first = (await pr_client.get(path, params={"limit": 1})).json()
    assert ([pr["url"] for pr in first["data"]], first["has_more"]) == ([_FIRST_PR], True)
    assert first["first_id"] == first["last_id"] == _FIRST_PR
    rest = (await pr_client.get(path, params={"limit": 1, "after": first["last_id"]})).json()
    assert ([pr["url"] for pr in rest["data"]], rest["has_more"]) == ([_SECOND_PR], False)

    unknown = await pr_client.get(path, params={"after": "https://github.com/example/x/pull/1"})
    assert unknown.status_code == 400
    too_long = await pr_client.delete(path, params={"url": "https://e.com/" + "x" * 2048})
    assert too_long.status_code == 422


@pytest.mark.asyncio
async def test_github_routes_keep_working_when_pull_request_storage_fails(
    pr_client: httpx.AsyncClient, monkeypatch: pytest.MonkeyPatch
) -> None:
    from omnigent.stores.session_pull_request_store import SessionPullRequestStore

    def unavailable(*_args: object, **_kwargs: object) -> None:
        raise RuntimeError("no such column: pull_requests")

    for method in ("read", "apply_report", "check_room", "attach", "remove"):
        monkeypatch.setattr(SessionPullRequestStore, method, unavailable)
    set_runner_router(_FakeRunnerRouter(_FakeRunnerClient(payload=_pr_info())))  # type: ignore[arg-type]
    path = f"/v1/sessions/{_PR_SESSION}/resources/github"
    for suffix in ("", "/changes"):
        response = await pr_client.get(f"{path}{suffix}")
        assert response.status_code == 200, (suffix, response.text)
    assert response.json()["selected_pr_url"] == _FIRST_PR
    for action in ("attach", "remove"):
        response = await pr_client.post(f"{path}/prs", json={"url": _SECOND_PR, "action": action})
        assert response.status_code == 200, (action, response.text)


@pytest.mark.asyncio
async def test_unlink_on_the_wrong_replica_asks_the_client_to_re_address(
    pr_client: httpx.AsyncClient,
) -> None:
    set_runner_router(_FakeRunnerRouter(_WrongReplicaRunnerClient()))  # type: ignore[arg-type]
    response = await pr_client.delete(
        f"/v1/sessions/{_PR_SESSION}/pull-requests", params={"url": _FIRST_PR}
    )
    assert response.status_code == 400
    assert response.json()["error"]["code"] == ErrorCode.WRONG_REPLICA


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("level", "list_status", "unlink_status"),
    # Without a grant the session reads as missing.
    [(None, 404, 404), (LEVEL_READ, 200, 403), (LEVEL_EDIT, 200, 403), (LEVEL_OWNER, 200, 200)],
)
async def test_stored_pull_request_routes_check_session_access(
    runner_globals_reset: None,
    db_uri: str,
    level: str | None,
    list_status: int,
    unlink_status: int,
) -> None:
    del runner_globals_reset
    permissions = _StubPermissionStore()
    if level is not None:
        permissions.add_grant("alice@example.com", _PR_SESSION, level)
    app = _pr_app(
        db_uri,
        auth_provider=UnifiedAuthProvider(source="header", local_single_user=False),
        permission_store=permissions,
    )
    set_runner_router(_FakeRunnerRouter(_OfflineRunnerClient()))  # type: ignore[arg-type]
    path = f"/v1/sessions/{_PR_SESSION}/pull-requests"
    headers = {"X-Forwarded-Email": "alice@example.com"}
    async with httpx.AsyncClient(
        transport=httpx.ASGITransport(app=app), base_url="http://server"
    ) as client:
        assert (await client.get(path, headers=headers)).status_code == list_status
        unlink = await client.delete(path, params={"url": _FIRST_PR}, headers=headers)
        assert unlink.status_code == unlink_status


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "resource, added",
    [("labels", "bug"), ("reviewers", {"login": "octocat", "kind": "user"})],
)
async def test_github_pr_edit_relays_the_runner_refusal(
    client: httpx.AsyncClient, resource: str, added: object
) -> None:
    """A provider refusal keeps the runner's status and message for the panel."""
    from omnigent.runner import github_resource
    from omnigent.server.routes import _host_filesystem
    from omnigent.server.routes.sessions import routes_resources

    path = f"/v1/sessions/79b22ebd2309e48fdeb450c65611d51b/resources/github/{resource}"
    detail = f"The GitHub account on the host cannot edit this pull request's {resource}."
    fake_runner = _FakeRunnerClient(responses={path: (400, {"detail": detail})})
    set_runner_router(_FakeRunnerRouter(fake_runner))  # type: ignore[arg-type]
    timeouts: list[float | None] = []
    proxy_get, proxy_post = fake_runner.get, fake_runner.post

    async def get(url: str, *, params: Any = None, timeout: float | None = None) -> httpx.Response:
        timeouts.append(timeout)
        return await proxy_get(url, params=params, timeout=timeout)

    async def post(url: str, *, json: Any = None, timeout: float | None = None) -> httpx.Response:
        timeouts.append(timeout)
        return await proxy_post(url, json=json, timeout=timeout)

    fake_runner.get, fake_runner.post = get, post  # type: ignore[method-assign]

    resp = await client.post(
        path, json={"pr_url": "https://github.com/acme/widgets/pull/17", "add": [added]}
    )
    malformed = await client.post(path, json={"add": [added]})
    await client.get(path, params={"pr_url": "https://github.com/acme/widgets/pull/17"})

    assert resp.status_code == 400
    assert resp.json()["detail"] == detail
    assert malformed.status_code == 400
    # The server and the host tunnel both outwait the runner's label request budget.
    assert timeouts == [routes_resources._PR_EDIT_PROXY_TIMEOUT_S] * 2
    assert github_resource._PR_EDIT_REQUEST_SECONDS < routes_resources._PR_EDIT_PROXY_TIMEOUT_S
    assert github_resource._PR_EDIT_REQUEST_SECONDS < _host_filesystem._FS_TIMEOUT_S
    assert fake_runner.post_json_calls == [
        (path, {"pr_url": "https://github.com/acme/widgets/pull/17", "add": [added], "remove": []})
    ]


@pytest.mark.asyncio
async def test_github_attachment_forwards_the_bytes_and_relays_the_refusal(
    client: httpx.AsyncClient, monkeypatch: pytest.MonkeyPatch
) -> None:
    """The file's raw bytes reach the runner with the PR and name, under the upload wait."""
    from omnigent.runner import github_resource
    from omnigent.server.routes.sessions import routes_resources

    path = "/v1/sessions/79b22ebd2309e48fdeb450c65611d51b/resources/github/attachments"
    pr_url = "https://github.com/acme/widgets/pull/17"
    asset = {
        "object": "session.github.pr_attachment",
        "url": "https://github.com/user-attachments/assets/1",
    }
    fake_runner = _FakeRunnerClient()
    set_runner_router(_FakeRunnerRouter(fake_runner))  # type: ignore[arg-type]
    forwarded: list[tuple[str, dict[str, str], bytes, float | None]] = []
    answers = [httpx.Response(200, json=asset), httpx.Response(400, json={"detail": "No push"})]

    async def post(
        url: str,
        *,
        params: dict[str, str],
        content: bytes,
        headers: dict[str, str],
        timeout: float | None = None,
    ) -> httpx.Response:
        assert headers == {"Content-Type": "application/octet-stream"}
        forwarded.append((url, params, content, timeout))
        return answers.pop(0)

    fake_runner.post = post  # type: ignore[method-assign]
    upload = {"file": ("shot.png", b"\x89PNG-bytes", "image/png")}

    uploaded = await client.post(path, data={"pr_url": pr_url}, files=upload)
    refused = await client.post(path, data={"pr_url": pr_url}, files=upload)
    monkeypatch.setattr(routes_resources, "_MAX_PR_ATTACHMENT_BYTES", 4)
    oversized = await client.post(path, data={"pr_url": pr_url}, files=upload)

    assert (uploaded.status_code, uploaded.json()) == (200, asset)
    assert (refused.status_code, refused.json()["detail"]) == (400, "No push")
    assert oversized.status_code == 413
    assert (
        forwarded
        == [
            (
                path,
                {"pr_url": pr_url, "name": "shot.png"},
                b"\x89PNG-bytes",
                routes_resources._PR_ATTACHMENT_PROXY_TIMEOUT_S,
            )
        ]
        * 2
    )
    assert (
        github_resource._ATTACHMENT_REQUEST_SECONDS
        < routes_resources._PR_ATTACHMENT_PROXY_TIMEOUT_S
    )


def test_pr_attachments_fit_one_tunnel_frame() -> None:
    """The largest attachment, base64-encoded, fits a runner or host tunnel frame.

    A bigger frame is refused with close code 1009, which drops every request on
    that tunnel. The host's ``websockets.connect`` uses the same 100 MB limit.
    """
    from omnigent.runner import pr_resource
    from omnigent.server.routes.sessions import routes_resources
    from omnigent.util.tunnel_limits import RUNNER_TUNNEL_MAX_MESSAGE_BYTES

    largest = routes_resources._MAX_PR_ATTACHMENT_BYTES
    assert largest == pr_resource.MAX_VIDEO_ATTACHMENT_BYTES
    encoded_length = 4 * -(-largest // 3)  # base64's exact output length
    assert encoded_length < RUNNER_TUNNEL_MAX_MESSAGE_BYTES * 0.95


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("route", "extra"), [("merge", {}), ("merge-as", {"account": "personal"})]
)
async def test_github_merge_relays_the_runner_refusal(
    client: httpx.AsyncClient, route: str, extra: dict[str, str]
) -> None:
    """A refused merge keeps the runner's status and message, with the PR edit wait."""
    from omnigent.server.routes.sessions import routes_resources

    path = f"/v1/sessions/79b22ebd2309e48fdeb450c65611d51b/resources/github/{route}"
    detail = "The pull request's branch changed since the panel loaded."
    fake_runner = _FakeRunnerClient(responses={path: (400, {"detail": detail})})
    set_runner_router(_FakeRunnerRouter(fake_runner))  # type: ignore[arg-type]
    timeouts: list[float | None] = []
    proxy_post = fake_runner.post

    async def post(url: str, *, json: Any = None, timeout: float | None = None) -> httpx.Response:
        timeouts.append(timeout)
        return await proxy_post(url, json=json, timeout=timeout)

    fake_runner.post = post  # type: ignore[method-assign]
    body = {
        "pr_url": "https://github.com/acme/widgets/pull/17",
        "merge_method": "merge",
        "expected_head": "a" * 40,
        **extra,
    }

    resp = await client.post(path, json={**body, "admin": True})

    assert resp.status_code == 400
    assert resp.json()["detail"] == detail
    assert timeouts == [routes_resources._PR_EDIT_PROXY_TIMEOUT_S]
    # Only the known fields are forwarded.
    assert fake_runner.post_json_calls == [(path, body)]


@pytest.mark.asyncio
@pytest.mark.parametrize("account", [None, "", " ", 7])
async def test_github_merge_as_requires_an_account(
    client: httpx.AsyncClient, account: object
) -> None:
    """Without an account to bind, merge-as is refused, never sent as a plain merge."""
    path = "/v1/sessions/79b22ebd2309e48fdeb450c65611d51b/resources/github/merge-as"
    fake_runner = _FakeRunnerClient(payload={"object": "session.github.pr_merge"})
    set_runner_router(_FakeRunnerRouter(fake_runner))  # type: ignore[arg-type]
    body = {
        "pr_url": "https://github.com/acme/widgets/pull/17",
        "merge_method": "merge",
        "expected_head": "a" * 40,
        "account": account,
    }

    resp = await client.post(path, json=body)

    assert resp.status_code == 400
    assert resp.json()["detail"] == "Expected an account to merge as"
    assert fake_runner.post_json_calls == []


@pytest.mark.asyncio
async def test_github_changes_proxies_to_runner(client: httpx.AsyncClient) -> None:
    """GET /resources/github/changes proxies the PR file list to the runner."""
    fake_runner = _FakeRunnerClient(payload={"object": "list", "data": [], "has_more": False})
    set_runner_router(_FakeRunnerRouter(fake_runner))  # type: ignore[arg-type]

    params = {"head_sha": "a" * 40, "base_sha": "b" * 40}
    resp = await client.get(
        "/v1/sessions/79b22ebd2309e48fdeb450c65611d51b/resources/github/changes", params=params
    )

    assert resp.status_code == 200
    assert (
        "GET",
        "/v1/sessions/79b22ebd2309e48fdeb450c65611d51b/resources/github/changes",
    ) in fake_runner.calls
    assert params in fake_runner.get_params


@pytest.mark.asyncio
async def test_github_pr_diff_proxies_whole_patch(client: httpx.AsyncClient) -> None:
    """GET /resources/github/diff (no path) proxies the whole-PR patch."""
    payload = {"object": "session.github.pr_diff", "patch": "diff --git a/x b/x\n"}
    fake_runner = _FakeRunnerClient(payload=payload)
    set_runner_router(_FakeRunnerRouter(fake_runner))  # type: ignore[arg-type]

    resp = await client.get("/v1/sessions/79b22ebd2309e48fdeb450c65611d51b/resources/github/diff")

    assert resp.status_code == 200
    assert resp.json() == payload
    assert (
        "GET",
        "/v1/sessions/79b22ebd2309e48fdeb450c65611d51b/resources/github/diff",
    ) in fake_runner.calls


@pytest.mark.asyncio
async def test_github_commit_diff_forwards_the_commit_to_the_runner(
    client: httpx.AsyncClient,
) -> None:
    """GET /resources/github/commit-diff?commit_sha=... proxies that one commit's patch."""
    payload = {"object": "session.github.pr_diff", "patch": "commit patch\n"}
    fake_runner = _FakeRunnerClient(payload=payload)
    set_runner_router(_FakeRunnerRouter(fake_runner))  # type: ignore[arg-type]
    commit = "c" * 40

    resp = await client.get(
        "/v1/sessions/79b22ebd2309e48fdeb450c65611d51b/resources/github/commit-diff",
        params={"commit_sha": commit},
    )

    assert resp.status_code == 200
    assert resp.json() == payload
    assert {"commit_sha": commit} in fake_runner.get_params
    assert (
        "GET",
        "/v1/sessions/79b22ebd2309e48fdeb450c65611d51b/resources/github/commit-diff",
    ) in fake_runner.calls


@pytest.mark.asyncio
async def test_github_compare_diff_forwards_both_commits_to_the_runner(
    client: httpx.AsyncClient,
) -> None:
    """GET /resources/github/compare-diff proxies the head and the picked commit."""
    path = "/v1/sessions/79b22ebd2309e48fdeb450c65611d51b/resources/github/compare-diff"
    payload = {"object": "session.github.pr_diff", "patch": "through head\n"}
    fake_runner = _FakeRunnerClient(payload=payload)
    set_runner_router(_FakeRunnerRouter(fake_runner))  # type: ignore[arg-type]
    head, start = "a" * 40, "c" * 40

    resp = await client.get(path, params={"head_sha": head, "from_sha": start})

    assert resp.status_code == 200
    assert resp.json() == payload
    assert {"head_sha": head, "from_sha": start} in fake_runner.get_params
    assert ("GET", path) in fake_runner.calls


@pytest.mark.asyncio
async def test_github_commit_diff_on_a_runner_without_the_route_is_not_a_whole_pr_patch(
    client: httpx.AsyncClient,
) -> None:
    """A runner that predates the commit route answers 404, never the whole-PR patch."""
    path = "/v1/sessions/79b22ebd2309e48fdeb450c65611d51b/resources/github/commit-diff"
    fake_runner = _FakeRunnerClient(
        responses={path: (404, {"detail": "Not Found"})},
        payload={"object": "session.github.pr_diff", "patch": "whole PR patch"},
    )
    set_runner_router(_FakeRunnerRouter(fake_runner))  # type: ignore[arg-type]

    resp = await client.get(path, params={"commit_sha": "c" * 40})

    assert resp.status_code == 404
    assert "whole PR patch" not in resp.text


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("resource", "params", "detail"),
    [
        ("commits", {}, "Expected head_sha to be a full commit SHA"),
        (
            "commits",
            {"head_sha": "a" * 40},
            "The pull request changed; refresh to see its latest revision.",
        ),
        ("commit-diff", {"commit_sha": "abc"}, "Expected commit_sha to be a full commit SHA"),
        (
            "commit-diff",
            {"commit_sha": "e" * 40},
            "That commit is not part of the selected pull request.",
        ),
    ],
)
async def test_github_commit_rejections_keep_the_runner_status_and_detail(
    client: httpx.AsyncClient, resource: str, params: dict[str, str], detail: str
) -> None:
    """A runner 400 keeps its status and detail; the public route must not flatten it to 502."""
    path = f"/v1/sessions/79b22ebd2309e48fdeb450c65611d51b/resources/github/{resource}"
    fake_runner = _FakeRunnerClient(responses={path: (400, {"detail": detail})})
    set_runner_router(_FakeRunnerRouter(fake_runner))  # type: ignore[arg-type]

    resp = await client.get(path, params={"pr_url": "https://github.com/a/b/pull/1", **params})

    assert resp.status_code == 400
    assert resp.json() == {"detail": detail}


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("previous_path", "status"),
    [
        (None, 200),
        ("old/%2F #?.py", 200),
        ("folder/../old.py", 400),
        ("folder//old.py", 400),
        ("", 400),
        ("/old.py", 400),
    ],
)
async def test_github_diff_proxies_path_and_base(
    client: httpx.AsyncClient, previous_path: str | None, status: int
) -> None:
    """GET /resources/github/diff/{path} proxies the path + base to the runner."""
    payload = {
        "object": "session.github.file_diff",
        "path": "src/app.py",
        "before": "old",
        "after": "new",
    }
    fake_runner = _FakeRunnerClient(payload=payload)
    set_runner_router(_FakeRunnerRouter(fake_runner))  # type: ignore[arg-type]

    params = {"base": "main"}
    if previous_path is not None:
        params["previous_path"] = previous_path
    resp = await client.get(
        "/v1/sessions/79b22ebd2309e48fdeb450c65611d51b/resources/github/diff/src/app.py",
        params=params,
    )

    assert resp.status_code == status, resp.text
    if status == 400:
        assert fake_runner.calls == []
        return
    assert resp.json() == payload
    assert (
        "GET",
        "/v1/sessions/79b22ebd2309e48fdeb450c65611d51b/resources/github/diff/src/app.py",
    ) in fake_runner.calls
    assert params in fake_runner.get_params


@pytest.mark.asyncio
async def test_files_appear_in_unified_inventory(
    file_client: httpx.AsyncClient,
) -> None:
    """Uploaded files appear in GET /resources with type 'file'."""
    upload = await file_client.post(
        "/v1/sessions/5d29bee4350489d66feafecfebd94a97/resources/files",
        files={"file": ("report.txt", b"data", "text/plain")},
    )
    file_id = upload.json()["id"]

    resp = await file_client.get("/v1/sessions/5d29bee4350489d66feafecfebd94a97/resources")
    assert resp.status_code == 200
    body = resp.json()
    ids = [r["id"] for r in body["data"]]
    assert file_id in ids
    file_resource = next(r for r in body["data"] if r["id"] == file_id)
    assert file_resource["type"] == "file"
    assert file_resource["object"] == "session.resource"
    assert file_resource["session_id"] == "5d29bee4350489d66feafecfebd94a97"


@pytest.mark.asyncio
async def test_delete_for_session_cleans_up_all_files(
    file_client: httpx.AsyncClient,
    file_store: Any,
) -> None:
    """delete_all_for_session removes all session files."""
    for name in ("a.txt", "b.txt", "c.txt"):
        await file_client.post(
            "/v1/sessions/79b22ebd2309e48fdeb450c65611d51b/resources/files",
            files={"file": (name, b"data", "text/plain")},
        )

    list_resp = await file_client.get(
        "/v1/sessions/79b22ebd2309e48fdeb450c65611d51b/resources/files",
    )
    assert len(list_resp.json()["data"]) == 3

    # Use the injected file_store fixture directly — no closure
    # introspection needed.
    deleted_ids = file_store.delete_all_for_session("79b22ebd2309e48fdeb450c65611d51b")
    assert len(deleted_ids) == 3

    list_after = await file_client.get(
        "/v1/sessions/79b22ebd2309e48fdeb450c65611d51b/resources/files",
    )
    assert len(list_after.json()["data"]) == 0


def test_resource_lifecycle_event_schemas_in_union() -> None:
    """Session resource events are part of the ServerStreamEvent union."""
    from pydantic import TypeAdapter

    from omnigent.server.schemas import (
        ServerStreamEvent,
        SessionResourceCreatedEvent,
        SessionResourceDeletedEvent,
    )

    adapter = TypeAdapter(ServerStreamEvent)

    created = adapter.validate_python(
        {
            "type": "session.resource.created",
            "resource": {
                "id": "2e6cfcecf239b5c4a5e4548682173207",
                "object": "session.resource",
                "type": "file",
                "session_id": "8e32600337d08f59ad381caf96a90659",
                "name": "test.txt",
                "metadata": {},
            },
        }
    )
    assert isinstance(created, SessionResourceCreatedEvent)
    assert created.resource["id"] == "2e6cfcecf239b5c4a5e4548682173207"

    deleted = adapter.validate_python(
        {
            "type": "session.resource.deleted",
            "resource_id": "terminal_bash_s1",
            "resource_type": "terminal",
            "session_id": "8e32600337d08f59ad381caf96a90659",
        }
    )
    assert isinstance(deleted, SessionResourceDeletedEvent)
    assert deleted.resource_id == "terminal_bash_s1"


# ── Server filesystem proxy tests ────────────────────────────────


def _fs_list_payload() -> dict[str, object]:
    """Canned runner response for filesystem directory listing."""
    return {
        "object": "list",
        "data": [
            {
                "id": "README.md",
                "object": "session.environment.filesystem.entry",
                "name": "README.md",
                "path": "README.md",
                "type": "file",
                "bytes": 100,
                "modified_at": 1700000000,
            },
        ],
        "first_id": "README.md",
        "last_id": "README.md",
        "has_more": False,
    }


def _fs_write_payload() -> dict[str, object]:
    """Canned runner response for filesystem write."""
    return {
        "object": "session.environment.filesystem.write_result",
        "operation": "write",
        "path": "new.txt",
        "created": True,
        "bytes_written": 5,
        "entry": None,
    }


def _fs_edit_payload() -> dict[str, object]:
    """Canned runner response for filesystem edit."""
    return {
        "object": "session.environment.filesystem.edit_result",
        "operation": "edit",
        "path": "hello.txt",
        "replacements": 1,
        "bytes_before": 11,
        "bytes_after": 13,
        "entry": None,
    }


def _fs_delete_payload() -> dict[str, object]:
    """Canned runner response for filesystem delete."""
    return {
        "object": "session.environment.filesystem.delete_result",
        "operation": "delete",
        "path": "old.txt",
        "deleted": True,
        "type": "file",
        "bytes_deleted": 42,
        "entries_deleted": None,
    }


@pytest.mark.asyncio
async def test_filesystem_list_proxies_to_runner(
    client: httpx.AsyncClient,
) -> None:
    """GET /environments/{id}/filesystem proxies to runner with default pagination params."""
    fake_runner = _FakeRunnerClient(payload=_fs_list_payload())
    set_runner_router(_FakeRunnerRouter(fake_runner))  # type: ignore[arg-type]

    resp = await client.get(
        "/v1/sessions/79b22ebd2309e48fdeb450c65611d51b/resources/environments/default/filesystem",
    )
    assert resp.status_code == 200
    assert resp.json()["object"] == "list"
    # Default limit=20 and order=desc are forwarded; no cursor params when absent.
    assert fake_runner.calls == [
        (
            "GET",
            "/v1/sessions/79b22ebd2309e48fdeb450c65611d51b/resources/environments/default/filesystem?limit=20&order=desc",
        ),
    ]


@pytest.mark.asyncio
async def test_filesystem_list_forwards_custom_limit_and_order(
    client: httpx.AsyncClient,
) -> None:
    """GET /environments/{id}/filesystem forwards limit and order to runner."""
    fake_runner = _FakeRunnerClient(payload=_fs_list_payload())
    set_runner_router(_FakeRunnerRouter(fake_runner))  # type: ignore[arg-type]

    resp = await client.get(
        "/v1/sessions/79b22ebd2309e48fdeb450c65611d51b/resources/environments/default/filesystem?limit=1000&order=asc",
    )

    assert resp.status_code == 200
    # limit=1000 and order=asc must reach the runner — they are not silently capped or ignored.
    assert fake_runner.calls == [
        (
            "GET",
            "/v1/sessions/79b22ebd2309e48fdeb450c65611d51b/resources/environments/default/filesystem?limit=1000&order=asc",
        ),
    ]


@pytest.mark.asyncio
async def test_filesystem_list_forwards_after_cursor(
    client: httpx.AsyncClient,
) -> None:
    """GET /environments/{id}/filesystem forwards `after` cursor to runner."""
    fake_runner = _FakeRunnerClient(payload=_fs_list_payload())
    set_runner_router(_FakeRunnerRouter(fake_runner))  # type: ignore[arg-type]

    resp = await client.get(
        "/v1/sessions/79b22ebd2309e48fdeb450c65611d51b/resources/environments/default/filesystem"
        "?limit=100&order=asc&after=README.md",
    )

    assert resp.status_code == 200
    forwarded_url = fake_runner.calls[0][1]
    # after=README.md must be included — without it the runner would return the
    # first page again instead of the next page.
    assert "after=README.md" in forwarded_url
    assert "limit=100" in forwarded_url
    assert "order=asc" in forwarded_url


@pytest.mark.asyncio
async def test_filesystem_list_forwards_before_cursor(
    client: httpx.AsyncClient,
) -> None:
    """GET /environments/{id}/filesystem forwards `before` cursor to runner."""
    fake_runner = _FakeRunnerClient(payload=_fs_list_payload())
    set_runner_router(_FakeRunnerRouter(fake_runner))  # type: ignore[arg-type]

    resp = await client.get(
        "/v1/sessions/79b22ebd2309e48fdeb450c65611d51b/resources/environments/default/filesystem"
        "?limit=50&order=asc&before=src",
    )

    assert resp.status_code == 200
    forwarded_url = fake_runner.calls[0][1]
    # before=src must be included — without it the runner would not constrain
    # the upper bound of the page window.
    assert "before=src" in forwarded_url


@pytest.mark.asyncio
async def test_filesystem_list_omits_absent_cursors(
    client: httpx.AsyncClient,
) -> None:
    """GET /environments/{id}/filesystem does not forward after/before when absent."""
    fake_runner = _FakeRunnerClient(payload=_fs_list_payload())
    set_runner_router(_FakeRunnerRouter(fake_runner))  # type: ignore[arg-type]

    resp = await client.get(
        "/v1/sessions/79b22ebd2309e48fdeb450c65611d51b/resources/environments/default/filesystem?limit=50",
    )

    assert resp.status_code == 200
    forwarded_url = fake_runner.calls[0][1]
    # after and before must be absent — including them as empty strings or
    # "None" would corrupt the runner's cursor parsing.
    assert "after" not in forwarded_url
    assert "before" not in forwarded_url


@pytest.mark.asyncio
async def test_filesystem_path_forwards_pagination_params(
    client: httpx.AsyncClient,
) -> None:
    """GET /environments/{id}/filesystem/{path} forwards pagination params
    for directory listing."""
    fake_runner = _FakeRunnerClient(payload=_fs_list_payload())
    set_runner_router(_FakeRunnerRouter(fake_runner))  # type: ignore[arg-type]

    resp = await client.get(
        "/v1/sessions/79b22ebd2309e48fdeb450c65611d51b/resources/environments/default/filesystem/src"
        "?limit=1000&order=asc",
    )

    assert resp.status_code == 200
    forwarded_url = fake_runner.calls[0][1]
    # limit=1000 and order=asc must reach the runner so subdirectory listings
    # are not silently capped at the default of 20.
    assert "limit=1000" in forwarded_url
    assert "order=asc" in forwarded_url


@pytest.mark.asyncio
async def test_filesystem_path_omits_absent_cursors(
    client: httpx.AsyncClient,
) -> None:
    """GET /environments/{id}/filesystem/{path} omits after/before when not provided."""
    fake_runner = _FakeRunnerClient(payload=_fs_list_payload())
    set_runner_router(_FakeRunnerRouter(fake_runner))  # type: ignore[arg-type]

    resp = await client.get(
        "/v1/sessions/79b22ebd2309e48fdeb450c65611d51b/resources/environments/default/filesystem/src"
        "?limit=100&order=asc",
    )

    assert resp.status_code == 200
    forwarded_url = fake_runner.calls[0][1]
    # Cursor params absent from the client request must not appear in the
    # proxied URL — "after=None" or "before=None" would break the runner.
    assert "after" not in forwarded_url
    assert "before" not in forwarded_url


@pytest.mark.asyncio
async def test_filesystem_base_host_forwards_an_absolute_path(
    client: httpx.AsyncClient,
) -> None:
    """``?base=host`` reads a bare ``{path}`` as an absolute host path and
    forwards it to the runner ``%2F``-encoded.

    This is the wire form that survives a reverse proxy which merges the ``//``
    the old leading-``%2F`` marker decoded to (the Databricks Apps front door
    does exactly that). The path arrives here with literal slashes and no
    leading marker; ``base=host`` is what restores its absoluteness, so a
    directory above the workspace lists instead of showing an empty tree.
    """
    fake_runner = _FakeRunnerClient(payload=_fs_list_payload())
    set_runner_router(_FakeRunnerRouter(fake_runner))  # type: ignore[arg-type]

    resp = await client.get(
        "/v1/sessions/79b22ebd2309e48fdeb450c65611d51b/resources/environments/default"
        "/filesystem/Users/me/reports?limit=1000&order=asc&base=host",
    )

    assert resp.status_code == 200
    forwarded_url = fake_runner.calls[0][1]
    # The runner receives an absolute path: the leading slash re-added and
    # sent as %2F, interior slashes literal.
    assert "/filesystem/%2FUsers/me/reports?" in forwarded_url


@pytest.mark.asyncio
async def test_filesystem_bare_path_without_base_is_workspace_relative(
    client: httpx.AsyncClient,
) -> None:
    """Without ``base=host`` a bare ``{path}`` stays workspace-relative.

    This is the exact shape a slash-merging proxy produced from the old
    absolute wire form — the regression. Pinned as the contrast that documents
    why ``base=host`` is load-bearing: the runner must NOT receive a ``%2F``
    absolute path here.
    """
    fake_runner = _FakeRunnerClient(payload=_fs_list_payload())
    set_runner_router(_FakeRunnerRouter(fake_runner))  # type: ignore[arg-type]

    resp = await client.get(
        "/v1/sessions/79b22ebd2309e48fdeb450c65611d51b/resources/environments/default"
        "/filesystem/Users/me/reports?limit=1000&order=asc",
    )

    assert resp.status_code == 200
    forwarded_url = fake_runner.calls[0][1]
    assert "/filesystem/Users/me/reports?" in forwarded_url
    assert "%2F" not in forwarded_url


@pytest.mark.asyncio
async def test_filesystem_root_base_host_forwards_filesystem_root(
    client: httpx.AsyncClient,
) -> None:
    """``?base=host`` on the no-path route browses the filesystem root, not the
    workspace root: navigating up to ``/`` must not silently show the workspace.
    """
    fake_runner = _FakeRunnerClient(payload=_fs_list_payload())
    set_runner_router(_FakeRunnerRouter(fake_runner))  # type: ignore[arg-type]

    resp = await client.get(
        "/v1/sessions/79b22ebd2309e48fdeb450c65611d51b/resources/environments/default"
        "/filesystem?limit=1000&order=asc&base=host",
    )

    assert resp.status_code == 200
    forwarded_url = fake_runner.calls[0][1]
    # Root reconstructs to "/" -> %2F with an empty remainder.
    assert "/filesystem/%2F?" in forwarded_url


@pytest.mark.asyncio
async def test_filesystem_read_proxies_to_runner(
    client: httpx.AsyncClient,
) -> None:
    """GET /environments/{id}/filesystem/{path} proxies to runner."""
    payload = {
        "object": "session.environment.filesystem.file_content",
        "path": "hello.txt",
        "encoding": "utf-8",
        "content": "hello world",
        "bytes": 11,
        "truncated": False,
    }
    fake_runner = _FakeRunnerClient(payload=payload)
    set_runner_router(_FakeRunnerRouter(fake_runner))  # type: ignore[arg-type]

    resp = await client.get(
        "/v1/sessions/79b22ebd2309e48fdeb450c65611d51b/resources/environments/default/filesystem/hello.txt",
    )
    assert resp.status_code == 200
    assert resp.json()["content"] == "hello world"


@pytest.mark.asyncio
@pytest.mark.parametrize("windows_single_slash", [True, False])
@pytest.mark.parametrize(
    ("path", "query", "status"),
    [
        ("", {"scope": "workspace"}, 200),
        ("", {"scope": "workspace", "base": "host"}, 400),
        ("/sample.png", {"scope": "workspace", "base": "host"}, 400),
        ("/C:/workspace/sample.png", {"scope": "workspace"}, 400),
        ("/sample.png", {"scope": "reach"}, 422),
    ],
)
async def test_filesystem_workspace_scope_validates_the_request(
    client: httpx.AsyncClient,
    path: str,
    query: dict[str, str],
    status: int,
    windows_single_slash: bool,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    if not windows_single_slash:
        # Python 3.13+ does not consider a single leading slash Windows-absolute.
        original_isabs = ntpath.isabs
        monkeypatch.setattr(
            ntpath,
            "isabs",
            lambda path: (
                original_isabs(path) and not (path.startswith("/") and not path.startswith("//"))
            ),
        )
    fake_runner = _FakeRunnerClient(payload=_fs_list_payload())
    set_runner_router(_FakeRunnerRouter(fake_runner))  # type: ignore[arg-type]
    response = await client.get(
        "/v1/sessions/79b22ebd2309e48fdeb450c65611d51b/resources/environments/default"
        f"/filesystem{path}",
        params=query,
    )
    assert response.status_code == status, response.text
    if status == 200:
        assert response.headers["X-Omnigent-File-Scope"] == "workspace"
        assert response.headers["Access-Control-Expose-Headers"] == "X-Omnigent-File-Scope"
    else:
        assert fake_runner.calls == []
        assert "X-Omnigent-File-Scope" not in response.headers


_FAMILY_SOURCE_ID = "79b22ebd2309e48fdeb450c65611d51b"
_FAMILY_WORKER_ID = "3f1c9a7e52b84d06a1e7c4b9d2f05a68"
_FAMILY_NESTED_WORKER_ID = "9b4e27d1c06a43f58e1d7a2c6b39f0e4"
_FAMILY_OTHER_HOST_TWIN_ID = "c27e5b0a9d3f4c1e8b6a5d4f3e2c1b0a"
_FAMILY_OTHER_HOST_ID = "e8a1d4c7b2f5469e93c0a7b6d5e4f3a2"
_FAMILY_ROOT_WORKSPACE_ID = "5a6b7c8d9e0f41a2b3c4d5e6f7a8b9c0"
_FAMILY_SAME_ROOT_ID = "0d1e2f3a4b5c46d7e8f9a0b1c2d3e4f5"
_FAMILY_ENCLOSING_ID = "f6e5d4c3b2a1409f8e7d6c5b4a392817"
_FAMILY_INHERITED_HOST_ID = "1b2c3d4e5f6a47b8c9d0e1f2a3b4c5d6"


class _FamilyConversationStore(_ConversationStore):
    """The default session plus two family workers that each have their own workspace."""

    def __init__(
        self,
        *,
        local_host_id: str | None = "host-main",
        source_workspace: str = "/workspace/project/app",
    ) -> None:
        """
        Build a family around the default session on ``host-main``.

        Two workers on that host have their own worktrees, one nested in the
        other. Another host records the nested worktree's path for different
        files and holds a workspace of its own, and one member's workspace is
        ``/``. Two more members share the displayed workspace or enclose it.

        :param local_host_id: Host of the displayed session and its same-host
            members; ``None`` leaves them hostless.
        :param source_workspace: The displayed session's workspace.
        :returns: None.
        """
        super().__init__()
        source = self._conversations[_FAMILY_SOURCE_ID]
        self._conversations[_FAMILY_SOURCE_ID] = dataclasses.replace(
            source,
            family_id=_FAMILY_SOURCE_ID,
            workspace=source_workspace,
            host_id=local_host_id,
        )
        for conversation_id, workspace, host_id in (
            (_FAMILY_WORKER_ID, "/workspace/project-worktrees/worker", "host-main"),
            (
                _FAMILY_OTHER_HOST_TWIN_ID,
                "/workspace/project-worktrees/worker/nested",
                "host-other",
            ),
            (_FAMILY_NESTED_WORKER_ID, "/workspace/project-worktrees/worker/nested", "host-main"),
            (_FAMILY_OTHER_HOST_ID, "/workspace/remote", "host-other"),
            (_FAMILY_ROOT_WORKSPACE_ID, "/", "host-main"),
            (_FAMILY_SAME_ROOT_ID, "/workspace/project/app", "host-main"),
            (_FAMILY_ENCLOSING_ID, "/workspace/project", "host-main"),
        ):
            self._conversations[conversation_id] = Conversation(
                id=conversation_id,
                created_at=1,
                updated_at=1,
                root_conversation_id=conversation_id,
                agent_id="087b7cb7ac30abf4debfaa578d052ec6",
                family_id=_FAMILY_SOURCE_ID,
                workspace=workspace,
                host_id=local_host_id if host_id == "host-main" else host_id,
            )

        # A sub-agent with no host binding of its own runs on its parent worker's host.
        self._conversations[_FAMILY_INHERITED_HOST_ID] = Conversation(
            id=_FAMILY_INHERITED_HOST_ID,
            created_at=1,
            updated_at=1,
            root_conversation_id=_FAMILY_WORKER_ID,
            kind="sub_agent",
            parent_conversation_id=_FAMILY_WORKER_ID,
            agent_id="087b7cb7ac30abf4debfaa578d052ec6",
            family_id=_FAMILY_SOURCE_ID,
            workspace="/workspace/project-worktrees/inherited",
        )

    def get_session_family(self, session_id: str) -> list[Conversation]:
        """
        Return the session's family members, or just the session when it has none.

        :param session_id: Session to look up.
        :returns: Family members, empty for an unknown session.
        """
        source = self._conversations.get(session_id)
        if source is None:
            return []
        if source.family_id is None:
            return [source]
        return [
            conversation
            for conversation in self._conversations.values()
            if conversation.family_id == source.family_id
        ]


@pytest.fixture
async def family_client(runner_globals_reset: None) -> AsyncIterator[httpx.AsyncClient]:
    del runner_globals_reset
    transport = httpx.ASGITransport(app=_sessions_app(_FamilyConversationStore()))
    async with httpx.AsyncClient(transport=transport, base_url="http://server") as c:
        yield c


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("absolute_path", "member_id", "member_path"),
    [
        (
            "/workspace/project-worktrees/worker/shots/shot.png",
            _FAMILY_WORKER_ID,
            "shots/shot.png",
        ),
        (
            "/workspace/project-worktrees/worker/nested/shot.png",
            _FAMILY_NESTED_WORKER_ID,
            "shot.png",
        ),
        ("/workspace/project/notes/shot.png", _FAMILY_ENCLOSING_ID, "notes/shot.png"),
        ("/workspace/project-worktrees/inherited/shot.png", _FAMILY_INHERITED_HOST_ID, "shot.png"),
    ],
)
async def test_filesystem_family_scope_reads_the_member_workspace(
    family_client: httpx.AsyncClient,
    absolute_path: str,
    member_id: str,
    member_path: str,
) -> None:
    """A family read becomes a workspace-scoped read of the deepest member holding the path."""
    fake_runner = _FakeRunnerClient(
        payload={
            "object": "session.environment.filesystem.file_content",
            "path": member_path,
            "content_type": "image/png",
            "encoding": "base64",
            "content": "iVBORw0KGgo=",
            "bytes": 8,
        }
    )
    set_runner_router(_FakeRunnerRouter(fake_runner))  # type: ignore[arg-type]

    response = await family_client.get(
        f"/v1/sessions/{_FAMILY_SOURCE_ID}/resources/environments/default"
        f"/filesystem{absolute_path}",
        params={"scope": "family", "base": "host"},
    )

    assert response.status_code == 200, response.text
    assert response.headers["X-Omnigent-File-Scope"] == "family"
    assert response.headers["Access-Control-Expose-Headers"] == "X-Omnigent-File-Scope"
    assert response.json()["content"] == "iVBORw0KGgo="
    [(method, url)] = fake_runner.calls
    assert method == "GET"
    assert url.startswith(
        f"/v1/sessions/{member_id}/resources/environments/default/filesystem/{member_path}?"
    )
    assert "scope=workspace" in url


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("path", "query", "status"),
    [
        # The displayed session's own workspace is read with a relative path instead,
        # even though members share or enclose it.
        ("/workspace/project/app/shot.png", {"scope": "family", "base": "host"}, 404),
        # Held only by the "/" workspace, which never matches.
        ("/workspace/elsewhere/shot.png", {"scope": "family", "base": "host"}, 404),
        # Held only by a member on another host.
        ("/workspace/remote/shot.png", {"scope": "family", "base": "host"}, 404),
        (
            "/workspace/project-worktrees//worker/shot.png",
            {"scope": "family", "base": "host"},
            400,
        ),
        ("/shot.png", {"scope": "family"}, 400),
        # Extra leading slashes that browse normalization would otherwise collapse.
        (
            "/%2F%2Fworkspace/project-worktrees/worker/shot.png",
            {"scope": "family", "base": "host"},
            400,
        ),
        (
            "/workspace/project-worktrees/worker/shot.png",
            {"scope": "family", "base": "host", "download": "true"},
            400,
        ),
    ],
)
async def test_filesystem_family_scope_rejects_reads_outside_member_workspaces(
    family_client: httpx.AsyncClient,
    path: str,
    query: dict[str, str],
    status: int,
) -> None:
    fake_runner = _FakeRunnerClient(payload=_fs_list_payload())
    set_runner_router(_FakeRunnerRouter(fake_runner))  # type: ignore[arg-type]

    response = await family_client.get(
        f"/v1/sessions/{_FAMILY_SOURCE_ID}/resources/environments/default/filesystem{path}",
        params=query,
    )

    assert response.status_code == status, response.text
    assert fake_runner.calls == []
    assert "X-Omnigent-File-Scope" not in response.headers


@pytest.mark.asyncio
async def test_filesystem_family_scope_reads_only_the_primary_environment(
    family_client: httpx.AsyncClient,
) -> None:
    """Recorded workspaces root the primary environment, not a terminal's."""
    fake_runner = _FakeRunnerClient(payload=_fs_list_payload())
    set_runner_router(_FakeRunnerRouter(fake_runner))  # type: ignore[arg-type]

    response = await family_client.get(
        f"/v1/sessions/{_FAMILY_SOURCE_ID}/resources/environments/terminal_runner_s1"
        "/filesystem/workspace/project-worktrees/worker/shot.png",
        params={"scope": "family", "base": "host"},
    )

    assert response.status_code == 400, response.text
    assert fake_runner.calls == []
    assert "X-Omnigent-File-Scope" not in response.headers


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "store_options",
    [
        # Hostless sessions give no evidence that their files share a filesystem.
        {"local_host_id": None},
        # A "/" workspace holds every path, so nothing is outside it.
        {"source_workspace": "/"},
    ],
)
async def test_filesystem_family_scope_fails_closed_without_a_host_or_bounded_workspace(
    runner_globals_reset: None,
    store_options: dict[str, Any],
) -> None:
    del runner_globals_reset
    app = _sessions_app(_FamilyConversationStore(**store_options))
    fake_runner = _FakeRunnerClient(payload=_fs_list_payload())
    set_runner_router(_FakeRunnerRouter(fake_runner))  # type: ignore[arg-type]
    async with httpx.AsyncClient(
        transport=httpx.ASGITransport(app=app), base_url="http://server"
    ) as client:
        response = await client.get(
            f"/v1/sessions/{_FAMILY_SOURCE_ID}/resources/environments/default"
            "/filesystem/workspace/project-worktrees/worker/shot.png",
            params={"scope": "family", "base": "host"},
        )

    assert response.status_code == 404, response.text
    assert fake_runner.calls == []
    assert "X-Omnigent-File-Scope" not in response.headers


@pytest.mark.asyncio
async def test_filesystem_family_scope_answers_an_unshared_member_like_no_match(
    runner_globals_reset: None,
) -> None:
    """A collaborator cannot tell a path in an unshared sibling's workspace from no match."""
    del runner_globals_reset
    permissions = _StubPermissionStore()
    permissions.add_grant("alice@example.com", _FAMILY_SOURCE_ID, LEVEL_EDIT)
    app = _sessions_app(
        _FamilyConversationStore(),
        auth_provider=UnifiedAuthProvider(source="header", local_single_user=False),
        permission_store=permissions,
    )
    fake_runner = _FakeRunnerClient(payload=_fs_list_payload())
    set_runner_router(_FakeRunnerRouter(fake_runner))  # type: ignore[arg-type]
    async with httpx.AsyncClient(
        transport=httpx.ASGITransport(app=app), base_url="http://server"
    ) as client:
        responses = [
            await client.get(
                f"/v1/sessions/{_FAMILY_SOURCE_ID}/resources/environments/default"
                f"/filesystem{path}",
                params={"scope": "family", "base": "host"},
                headers={"X-Forwarded-Email": "alice@example.com"},
            )
            for path in (
                "/workspace/project-worktrees/worker/shot.png",
                "/workspace/nowhere/shot.png",
            )
        ]

    unshared, unmatched = responses
    assert unshared.status_code == unmatched.status_code == 404
    assert unshared.json() == unmatched.json()
    assert fake_runner.calls == []


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("granted_ids", "path", "status"),
    [
        ((_FAMILY_SOURCE_ID,), "worker/shot.png", 404),
        ((_FAMILY_WORKER_ID,), "worker/shot.png", 404),
        ((_FAMILY_SOURCE_ID, _FAMILY_WORKER_ID), "worker/shot.png", 200),
        # The deepest member is denied; the authorized enclosing worker is not a fallback.
        ((_FAMILY_SOURCE_ID, _FAMILY_WORKER_ID), "worker/nested/shot.png", 404),
    ],
)
async def test_filesystem_family_scope_requires_browse_access_to_both_sessions(
    runner_globals_reset: None,
    granted_ids: tuple[str, ...],
    path: str,
    status: int,
) -> None:
    del runner_globals_reset
    permissions = _StubPermissionStore()
    for session_id in granted_ids:
        permissions.add_grant("alice@example.com", session_id, LEVEL_EDIT)
    app = _sessions_app(
        _FamilyConversationStore(),
        auth_provider=UnifiedAuthProvider(source="header", local_single_user=False),
        permission_store=permissions,
    )
    fake_runner = _FakeRunnerClient(payload=_fs_list_payload())
    set_runner_router(_FakeRunnerRouter(fake_runner))  # type: ignore[arg-type]
    async with httpx.AsyncClient(
        transport=httpx.ASGITransport(app=app), base_url="http://server"
    ) as client:
        response = await client.get(
            f"/v1/sessions/{_FAMILY_SOURCE_ID}/resources/environments/default"
            f"/filesystem/workspace/project-worktrees/{path}",
            params={"scope": "family", "base": "host"},
            headers={"X-Forwarded-Email": "alice@example.com"},
        )

    assert response.status_code == status, response.text
    if status == 200:
        assert response.headers["X-Omnigent-File-Scope"] == "family"
        assert len(fake_runner.calls) == 1
    else:
        assert fake_runner.calls == []
        assert "X-Omnigent-File-Scope" not in response.headers


@contextlib.asynccontextmanager
async def _runner_app_client(runner: FastAPI) -> AsyncIterator[httpx.AsyncClient]:
    """Route session resources to a stub runner app over a real httpx client.

    The download proxy streams through ``build_request``/``send`` rather
    than the canned ``get`` the fake client answers, so it needs a client
    with real transport semantics.

    :param runner: Stub runner app serving the filesystem route.
    :returns: The client bound to the stub, installed as the runner router.
    """
    transport = httpx.ASGITransport(app=runner)
    async with httpx.AsyncClient(transport=transport, base_url="http://runner") as runner_http:
        set_runner_router(_FakeRunnerRouter(runner_http))  # type: ignore[arg-type]
        yield runner_http


_FS_ROUTE = (
    "/v1/sessions/{session_id}/resources/environments/{environment_id}"
    "/filesystem/{relative_path:path}"
)
_DOWNLOAD_URL = (
    "/v1/sessions/79b22ebd2309e48fdeb450c65611d51b/resources/environments/default"
    "/filesystem/data/big.bin?download=true"
)


@pytest.mark.asyncio
@pytest.mark.parametrize("scope", [None, "workspace"])
@pytest.mark.parametrize("range_header", [None, "bytes=4096-8191", "bytes=16384-"])
async def test_filesystem_download_streams_runner_attachment(
    client: httpx.AsyncClient,
    tmp_path: Path,
    scope: str | None,
    range_header: str | None,
) -> None:
    """``?download=true`` forwards the runner's attachment and headers verbatim.

    The download URL is assembled separately from the listing/read URL, so
    this also pins that the owner's workspace-relative download carries the
    ``scope=reach`` mark the runner needs to follow an outward symlink.
    """
    payload = bytes(range(256)) * 64
    (tmp_path / "big.bin").write_bytes(payload)
    runner = FastAPI()
    seen: list[tuple[str, bool, str | None]] = []

    @runner.get(_FS_ROUTE)
    async def _serve(
        session_id: str,
        environment_id: str,
        relative_path: str,
        download: bool = False,
        scope: str | None = None,
    ) -> FileResponse:
        del session_id, environment_id
        seen.append((relative_path, download, scope))
        return FileResponse(
            tmp_path / "big.bin",
            filename="big.bin",
            headers={"Cache-Control": "no-store"},
        )

    async with _runner_app_client(runner):
        resp = await client.get(
            _DOWNLOAD_URL + (f"&scope={scope}" if scope else ""),
            headers={"Range": range_header} if range_header else {},
        )

    assert seen == [("data/big.bin", True, scope or "reach")]
    if range_header == "bytes=16384-":
        assert resp.status_code == 416
        assert resp.headers["content-range"] == f"bytes */{len(payload)}"
        return
    assert resp.status_code == (206 if range_header else 200)
    expected = payload[4096:8192] if range_header else payload
    assert resp.content == expected
    assert resp.headers["content-disposition"] == 'attachment; filename="big.bin"'
    assert resp.headers["content-length"] == str(len(expected))
    assert resp.headers["accept-ranges"] == "bytes"
    if range_header:
        assert resp.headers["content-range"] == f"bytes 4096-8191/{len(payload)}"
    assert "content-encoding" not in resp.headers
    assert resp.headers["cache-control"] == "no-store"
    assert resp.headers.get("X-Omnigent-File-Scope") == scope


@pytest.mark.asyncio
async def test_filesystem_download_rejects_runner_without_download_support(
    client: httpx.AsyncClient,
) -> None:
    """A runner that ignores ``download`` answers the capped JSON envelope.

    Serving that would truncate silently, so the proxy fails loudly instead.
    """
    runner = FastAPI()

    @runner.get(_FS_ROUTE)
    async def _serve(session_id: str, environment_id: str, relative_path: str) -> JSONResponse:
        del session_id, environment_id, relative_path
        return JSONResponse(
            {
                "object": "session.environment.filesystem.file_content",
                "content": "partial",
                "truncated": True,
            }
        )

    async with _runner_app_client(runner):
        resp = await client.get(_DOWNLOAD_URL)

    assert resp.status_code == 503
    assert resp.json()["error"]["code"] == "runner_unavailable"


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("runner_status", "code"),
    [(404, "path_not_found"), (400, "invalid_path"), (403, "path_unreachable")],
)
async def test_filesystem_download_forwards_runner_errors(
    client: httpx.AsyncClient,
    runner_status: int,
    code: str,
) -> None:
    """A missing, directory, or out-of-grant path keeps the runner's status and code."""
    runner = FastAPI()

    @runner.get(_FS_ROUTE)
    async def _serve(session_id: str, environment_id: str, relative_path: str) -> JSONResponse:
        del session_id, environment_id, relative_path
        return JSONResponse(
            status_code=runner_status,
            content={"error": {"code": code, "message": "nope"}},
        )

    async with _runner_app_client(runner):
        resp = await client.get(_DOWNLOAD_URL)

    assert resp.status_code == runner_status
    assert resp.json()["error"] == {"code": code, "message": "nope"}


@pytest.mark.asyncio
async def test_filesystem_download_missing_session_agent_returns_typed_410(
    client: httpx.AsyncClient,
) -> None:
    """A runner 410 ``session_agent_missing`` on download is typed and sanitized.

    The session's bound agent was deleted or rebound — a session-lifecycle
    condition. The download proxy re-derives the typed 410 with the fixed
    client-safe message instead of forwarding the runner's raw resolver
    text (which names the resolver and the raw agent id) verbatim.
    """
    runner = FastAPI()

    @runner.get(_FS_ROUTE)
    async def _serve(session_id: str, environment_id: str, relative_path: str) -> JSONResponse:
        del session_id, environment_id, relative_path
        return JSONResponse(
            status_code=410,
            content={
                "error": {
                    "code": "session_agent_missing",
                    "message": (
                        "session spec resolver: agent 'ag_gone' for "
                        "session 'conv_test' was not found"
                    ),
                }
            },
        )

    async with _runner_app_client(runner):
        resp = await client.get(_DOWNLOAD_URL)

    assert resp.status_code == 410
    body = resp.json()
    assert body["error"]["code"] == "session_agent_missing"
    message = body["error"]["message"]
    assert "session spec resolver" not in message
    assert "ag_gone" not in message
    assert "no longer exists" in message


@pytest.mark.asyncio
async def test_filesystem_write_missing_session_agent_returns_typed_410(
    client: httpx.AsyncClient,
) -> None:
    """A runner 410 ``session_agent_missing`` on a mutation is typed and sanitized.

    Same lifecycle condition as the read/download paths: the mutation proxy
    re-derives the typed 410 with the fixed client-safe message instead of
    forwarding the runner's raw resolver text verbatim.
    """
    path = (
        "/v1/sessions/79b22ebd2309e48fdeb450c65611d51b/resources/environments/default"
        "/filesystem/new.txt"
    )
    fake_runner = _FakeRunnerClient(
        responses={
            path: (
                410,
                {
                    "error": {
                        "code": "session_agent_missing",
                        "message": (
                            "session spec resolver: agent 'ag_gone' for "
                            "session 'conv_test' was not found"
                        ),
                    }
                },
            ),
        },
    )
    set_runner_router(_FakeRunnerRouter(fake_runner))  # type: ignore[arg-type]

    resp = await client.put(path, json={"content": "hello", "encoding": "utf-8"})

    assert resp.status_code == 410
    body = resp.json()
    assert body["error"]["code"] == "session_agent_missing"
    message = body["error"]["message"]
    assert "session spec resolver" not in message
    assert "ag_gone" not in message
    assert "no longer exists" in message


@pytest.mark.asyncio
@pytest.mark.parametrize("operation", ["read", "download", "write"])
async def test_filesystem_forwards_a_literal_percent_still_encoded(
    client: httpx.AsyncClient,
    operation: str,
) -> None:
    """A name the server decoded to a literal ``%2F`` reaches the runner as that name.

    Forwarded verbatim it would decode once more into an absolute path,
    past the owner-only gate the server applied at workspace level.
    """
    runner = FastAPI()
    seen: list[str] = []

    @runner.get(_FS_ROUTE)
    @runner.put(_FS_ROUTE)
    async def _serve(session_id: str, environment_id: str, relative_path: str) -> JSONResponse:
        del session_id, environment_id
        seen.append(relative_path)
        return JSONResponse(
            status_code=404,
            content={"error": {"code": "path_not_found", "message": "nope"}},
        )

    url = (
        "/v1/sessions/79b22ebd2309e48fdeb450c65611d51b/resources/environments/default"
        "/filesystem/%252Fetc/passwd"
    )
    async with _runner_app_client(runner):
        if operation == "write":
            await client.put(url, json={"content": "x", "encoding": "utf-8"})
        else:
            await client.get(url, params={"download": "true"} if operation == "download" else None)

    assert seen == ["%2Fetc/passwd"]


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "resource",
    [
        "environments/default/filesystem",
        "environments/default/diff",
        "github/diff",
        "environments/default/search",
    ],
)
@pytest.mark.parametrize("name", ["docs/release #1?.md", "notes/%2Fdata.txt"])
async def test_resource_reads_preserve_literal_paths(
    client: httpx.AsyncClient, resource: str, name: str
) -> None:
    runner = FastAPI()
    seen: list[tuple[str, str]] = []

    @runner.get(f"/v1/sessions/{{session_id}}/resources/{resource}/{{relative_path:path}}")
    async def serve(request: Request, session_id: str, relative_path: str) -> JSONResponse:
        del session_id
        seen.append((relative_path, request.query_params.get("q", "")))
        return JSONResponse({"path": relative_path})

    base = "/v1/sessions/79b22ebd2309e48fdeb450c65611d51b/resources"
    async with _runner_app_client(runner):
        response = await client.get(f"{base}/{resource}/{quote(name)}", params={"q": "notes"})
    assert response.status_code == 200, response.text
    assert seen == [(name, "notes" if resource.endswith("search") else "")]


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "method,resource",
    [
        ("GET", "environments/default/filesystem"),
        ("PUT", "environments/default/filesystem"),
        ("PATCH", "environments/default/filesystem"),
        ("DELETE", "environments/default/filesystem"),
        ("GET", "environments/default/diff"),
        ("GET", "github/diff"),
        ("GET", "environments/default/search"),
    ],
)
async def test_resource_paths_reject_parent_segments_before_forwarding(
    client: httpx.AsyncClient, method: str, resource: str
) -> None:
    runner = _FakeRunnerClient(payload={})
    set_runner_router(_FakeRunnerRouter(runner))  # type: ignore[arg-type]
    base = "/v1/sessions/79b22ebd2309e48fdeb450c65611d51b/resources"
    response = await client.request(
        method,
        f"{base}/{resource}/folder/%2E%2E/notes.txt",
        params={"q": "notes"},
        json={"content": "notes", "encoding": "utf-8", "old_text": "old", "new_text": "new"},
    )
    assert response.status_code == 400, response.text
    assert runner.calls == []


@pytest.mark.asyncio
async def test_filesystem_write_proxies_to_runner(
    client: httpx.AsyncClient,
) -> None:
    """PUT /environments/{id}/filesystem/{path} proxies to runner."""
    fake_runner = _FakeRunnerClient(payload=_fs_write_payload())
    set_runner_router(_FakeRunnerRouter(fake_runner))  # type: ignore[arg-type]

    resp = await client.put(
        "/v1/sessions/79b22ebd2309e48fdeb450c65611d51b/resources/environments/default/filesystem/new.txt",
        json={"content": "hello", "encoding": "utf-8"},
    )
    assert resp.status_code == 200
    assert resp.json()["created"] is True
    assert fake_runner.calls == [
        (
            "PUT",
            "/v1/sessions/79b22ebd2309e48fdeb450c65611d51b/resources/environments/default/filesystem/new.txt",
        ),
    ]


@pytest.mark.asyncio
@pytest.mark.parametrize("fail_first_wake", [False, True])
@pytest.mark.parametrize("operation", ["save", "download"])
async def test_filesystem_operation_reconnects_runner_on_live_host(
    client: httpx.AsyncClient,
    app: FastAPI,
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    fail_first_wake: bool,
    operation: str,
) -> None:
    """Save and Download reconnect before forwarding, including Retry after a failed wake."""
    from dataclasses import replace
    from types import SimpleNamespace

    from omnigent.server.routes import sessions as sessions_module
    from omnigent.server.routes._sessions import orchestration

    session_id = "79b22ebd2309e48fdeb450c65611d51b"
    store = app.state.test_conversation_store
    conv = store._conversations[session_id]
    conv.host_id = "host_save"
    conv.runner_id = "runner_old"
    conv.workspace = "/workspace"
    registry = app.state.test_host_registry
    app.state.host_registry = registry
    registry.register(
        conv.host_id,
        object(),  # type: ignore[arg-type]
        HostHelloFrame(version="0.1.0-test", frame_protocol_version=1, name="save-host"),
        owner=None,
    )
    payload = bytes(range(256))
    (tmp_path / "download.bin").write_bytes(payload)
    runner = FastAPI()
    runner_calls: list[tuple[str, str]] = []

    @runner.api_route(_FS_ROUTE, methods=["GET", "PUT"], response_model=None)
    async def _serve(request: Request) -> FileResponse | JSONResponse:
        runner_calls.append((request.method, request.url.path))
        if request.method == "GET":
            assert request.query_params["download"] == "true"
            return FileResponse(tmp_path / "download.bin", filename="download.bin")
        return JSONResponse(_fs_write_payload())

    connected = False

    class _SleepingRouter(_FakeRunnerRouter):
        def client_for_session_resources(
            self, session_id: str, *, conversation: Conversation | None = None
        ) -> _RoutedRunner:
            if not connected:
                raise OmnigentError("runner disconnected", code=ErrorCode.RUNNER_UNAVAILABLE)
            assert conversation is not None and conversation.runner_id == "runner_new"
            return super().client_for_session_resources(session_id, conversation=conversation)

    attempts = 0

    async def _launch(*_args: Any, **_kwargs: Any) -> Any:
        nonlocal connected, attempts
        attempts += 1
        assert runner_calls == []
        if fail_first_wake and attempts == 1:
            raise OmnigentError("wake timed out", code=ErrorCode.RUNNER_UNAVAILABLE)
        # Recovery replaces the row: forwarding with the old binding would fail.
        store._conversations[session_id] = replace(conv, runner_id="runner_new")
        connected = True
        return SimpleNamespace(runner_id="runner_new", error_code=None, error=None)

    async def _wait(*_args: Any, **kwargs: Any) -> Any:
        assert kwargs["runner_id"] == "runner_new"
        assert connected
        return fake_runner

    async def _no_managed_wake(**_kwargs: Any) -> bool:
        return False

    monkeypatch.setattr(sessions_module, "_HOST_BOUND_RUNNER_CONNECT_GRACE_S", 0)
    monkeypatch.setattr(
        orchestration, "_maybe_wake_stale_resumable_managed_sandbox", _no_managed_wake
    )
    monkeypatch.setattr(orchestration, "_launch_runner_on_host", _launch)
    monkeypatch.setattr(orchestration, "_wait_for_runner_client", _wait)
    url = f"/v1/sessions/{session_id}/resources/environments/default/filesystem/new.txt"
    body = {"content": "edited without a chat message", "encoding": "utf-8"}

    method = "PUT" if operation == "save" else "GET"
    request_kwargs = {"json": body} if operation == "save" else {"params": {"download": "true"}}
    async with _runner_app_client(runner) as fake_runner:
        set_runner_router(_SleepingRouter(fake_runner))  # type: ignore[arg-type]
        if fail_first_wake:
            failed = await client.request(method, url, **request_kwargs)
            assert failed.status_code == 503
            assert failed.json()["error"]["message"] == "wake timed out"
            assert runner_calls == []

        response = await client.request(method, url, **request_kwargs)
    assert response.status_code == 200, response.text
    if operation == "download":
        assert response.content == payload
        assert response.headers["content-disposition"] == 'attachment; filename="download.bin"'
    assert runner_calls == [(method, url)]
    assert attempts == (2 if fail_first_wake else 1)
    assert store.appended_items == []


@pytest.mark.asyncio
@pytest.mark.parametrize("operation", ["save", "download"])
async def test_filesystem_operation_authorizes_before_reconnecting(
    client: httpx.AsyncClient,
    monkeypatch: pytest.MonkeyPatch,
    operation: str,
) -> None:
    """An invalid session must not trigger runner recovery."""
    from unittest.mock import AsyncMock

    from omnigent.server.routes.sessions import routes_resources

    wake = AsyncMock()
    monkeypatch.setattr(routes_resources, "ensure_runner_connected", wake)
    url = "/v1/sessions/missing/resources/environments/default/filesystem/new.txt"
    response = (
        await client.put(url, json={"content": "hello", "encoding": "utf-8"})
        if operation == "save"
        else await client.get(url, params={"download": "true"})
    )
    assert response.status_code == 404
    wake.assert_not_awaited()


@pytest.mark.asyncio
async def test_filesystem_write_publishes_changed_files_invalidation(
    client: httpx.AsyncClient,
) -> None:
    """Successful filesystem writes publish a session filesystem invalidation."""
    fake_runner = _FakeRunnerClient(payload=_fs_write_payload())
    set_runner_router(_FakeRunnerRouter(fake_runner))  # type: ignore[arg-type]
    stream = session_stream.subscribe(
        "79b22ebd2309e48fdeb450c65611d51b", ready_event={"type": "test.ready"}
    )
    try:
        assert await anext(stream) == {"type": "test.ready"}

        resp = await client.put(
            "/v1/sessions/79b22ebd2309e48fdeb450c65611d51b/resources/environments/default/filesystem/new.txt",
            json={"content": "hello", "encoding": "utf-8"},
        )
        event = await asyncio.wait_for(anext(stream), timeout=1)
    finally:
        await stream.aclose()

    assert resp.status_code == 200
    assert event == {
        "type": "session.changed_files.invalidated",
        "session_id": "79b22ebd2309e48fdeb450c65611d51b",
        "environment_id": "default",
    }


@pytest.mark.asyncio
async def test_filesystem_edit_proxies_to_runner(
    client: httpx.AsyncClient,
) -> None:
    """PATCH /environments/{id}/filesystem/{path} proxies to runner."""
    fake_runner = _FakeRunnerClient(payload=_fs_edit_payload())
    set_runner_router(_FakeRunnerRouter(fake_runner))  # type: ignore[arg-type]

    resp = await client.patch(
        "/v1/sessions/79b22ebd2309e48fdeb450c65611d51b/resources/environments/default/filesystem/hello.txt",
        json={"old_text": "hello", "new_text": "goodbye"},
    )
    assert resp.status_code == 200
    assert resp.json()["replacements"] == 1
    assert fake_runner.calls == [
        (
            "PATCH",
            "/v1/sessions/79b22ebd2309e48fdeb450c65611d51b/resources/environments/default/filesystem/hello.txt",
        ),
    ]


@pytest.mark.asyncio
@pytest.mark.parametrize("method", ["PUT", "PATCH"])
@pytest.mark.parametrize(
    ("body", "detail"),
    [
        (b"", "Request body must be a JSON object: Expecting value"),
        (b"not json", "Request body must be a JSON object: Expecting value"),
        (b"\xc3\x28", "Request body must be a JSON object: 'utf-8' codec can't decode"),
        (b"[" * 100_000 + b"]" * 100_000, "Request body must be a JSON object: maximum"),
        (b"null", "Request body must be a JSON object."),
        (b"[]", "Request body must be a JSON object."),
        (b'"text"', "Request body must be a JSON object."),
        (b"123", "Request body must be a JSON object."),
    ],
    ids=[
        "empty",
        "not_json",
        "invalid_utf8",
        "too_deep",
        "null",
        "empty_list",
        "string",
        "number",
    ],
)
async def test_file_write_and_edit_refuse_a_body_that_is_not_a_json_object(
    client: httpx.AsyncClient, method: str, body: bytes, detail: str
) -> None:
    """A write or edit whose body isn't a JSON object gets a 400 and never reaches the runner."""
    fake_runner = _FakeRunnerClient(payload=_fs_edit_payload())
    set_runner_router(_FakeRunnerRouter(fake_runner))  # type: ignore[arg-type]

    resp = await client.request(
        method,
        "/v1/sessions/79b22ebd2309e48fdeb450c65611d51b/resources/environments/default/filesystem/hello.txt",
        content=body,
        headers={"content-type": "application/json"},
    )

    assert resp.status_code == 400, resp.text
    assert resp.json()["detail"].startswith(detail), resp.text
    assert fake_runner.calls == []


_LARGE_WRITE_PATH = (
    "/v1/sessions/79b22ebd2309e48fdeb450c65611d51b/resources/environments/default"
    "/filesystem/big.txt"
)


def _bind_test_session_to_runner(app: FastAPI) -> None:
    store = app.state.test_conversation_store
    conversation = store._conversations["79b22ebd2309e48fdeb450c65611d51b"]
    store._conversations[conversation.id] = dataclasses.replace(
        conversation, runner_id="runner_one"
    )


@pytest.mark.asyncio
@pytest.mark.parametrize("runner_takes_chunks", [True, False], ids=["new_runner", "old_runner"])
async def test_a_large_file_write_reaches_the_runner_unparsed_only_if_it_takes_chunks(
    client: httpx.AsyncClient, app: FastAPI, runner_takes_chunks: bool
) -> None:
    """A large body goes as received to a runner that checks it, else as today."""
    from omnigent.runner.transports.ws_tunnel.frames import (
        BODY_CHUNK_MAX_BYTES,
        CAP_REQUEST_BODY_CHUNKS,
    )

    _bind_test_session_to_runner(app)
    fake_runner = _FakeRunnerClient(payload=_fs_write_payload())
    capabilities = (CAP_REQUEST_BODY_CHUNKS,) if runner_takes_chunks else ()
    set_runner_router(_FakeRunnerRouter(fake_runner, capabilities=capabilities))  # type: ignore[arg-type]
    document = {"content": "x" * (BODY_CHUNK_MAX_BYTES + 10), "encoding": "utf-8"}
    raw = json.dumps(document).encode()

    resp = await client.put(
        _LARGE_WRITE_PATH, content=raw, headers={"content-type": "application/json"}
    )

    assert resp.status_code == 200, resp.text
    expected = ("content", raw) if runner_takes_chunks else ("json", document)
    assert fake_runner.put_bodies == [expected]


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("large", "runner_takes_chunks"),
    [(False, False), (True, True), (True, False)],
    ids=["small", "large_new_runner", "large_old_runner"],
)
async def test_a_file_write_forwards_if_match_and_relays_a_412(
    client: httpx.AsyncClient, app: FastAPI, large: bool, runner_takes_chunks: bool
) -> None:
    """A save's ``If-Match`` reaches the runner on every body path, and its 412 comes back."""
    from omnigent.runner.transports.ws_tunnel.frames import (
        BODY_CHUNK_MAX_BYTES,
        CAP_REQUEST_BODY_CHUNKS,
    )

    _bind_test_session_to_runner(app)
    refusal: dict[str, object] = {
        "error": {"code": "precondition_failed", "message": "Path 'big.txt' changed"}
    }
    fake_runner = _FakeRunnerClient(payload=refusal, status_code=412)
    capabilities = (CAP_REQUEST_BODY_CHUNKS,) if runner_takes_chunks else ()
    set_runner_router(_FakeRunnerRouter(fake_runner, capabilities=capabilities))  # type: ignore[arg-type]
    size = BODY_CHUNK_MAX_BYTES + 10 if large else 10
    raw = json.dumps({"content": "x" * size, "encoding": "utf-8"}).encode()

    resp = await client.put(
        _LARGE_WRITE_PATH,
        content=raw,
        headers={"content-type": "application/json", "If-Match": '"abc"'},
    )

    assert resp.status_code == 412, resp.text
    assert resp.json()["detail"] == "Path 'big.txt' changed"
    [sent] = fake_runner.put_headers
    assert sent is not None
    assert sent["If-Match"] == '"abc"'


@pytest.mark.asyncio
async def test_a_large_invalid_body_gets_a_400_from_either_runner(
    client: httpx.AsyncClient, app: FastAPI
) -> None:
    """An older runner's write is refused here; a new runner refuses it with the same 400."""
    from omnigent.runner.transports.ws_tunnel.frames import (
        BODY_CHUNK_MAX_BYTES,
        CAP_REQUEST_BODY_CHUNKS,
    )

    _bind_test_session_to_runner(app)
    raw = b"[" + b"1," * BODY_CHUNK_MAX_BYTES + b"1]"
    older = _FakeRunnerClient(payload=_fs_write_payload())
    set_runner_router(_FakeRunnerRouter(older))  # type: ignore[arg-type]
    resp = await client.put(
        _LARGE_WRITE_PATH, content=raw, headers={"content-type": "application/json"}
    )
    assert resp.status_code == 400, resp.text
    assert resp.json()["detail"] == "Request body must be a JSON object."
    assert older.put_bodies == []

    refusal: dict[str, object] = {
        "error": {"code": "invalid_input", "message": "Request body must be a JSON object."}
    }
    newer = _FakeRunnerClient(payload=refusal, status_code=400)
    set_runner_router(_FakeRunnerRouter(newer, capabilities=(CAP_REQUEST_BODY_CHUNKS,)))  # type: ignore[arg-type]
    resp = await client.put(
        _LARGE_WRITE_PATH, content=raw, headers={"content-type": "application/json"}
    )
    assert resp.status_code == 400, resp.text
    assert resp.json()["detail"] == "Request body must be a JSON object."
    assert newer.put_bodies == [("content", raw)]


@pytest.mark.asyncio
async def test_filesystem_delete_proxies_to_runner(
    client: httpx.AsyncClient,
) -> None:
    """DELETE /environments/{id}/filesystem/{path} proxies to runner."""
    fake_runner = _FakeRunnerClient(payload=_fs_delete_payload())
    set_runner_router(_FakeRunnerRouter(fake_runner))  # type: ignore[arg-type]

    resp = await client.delete(
        "/v1/sessions/79b22ebd2309e48fdeb450c65611d51b/resources/environments/default/filesystem/old.txt",
    )
    assert resp.status_code == 200
    assert resp.json()["deleted"] is True


@pytest.mark.asyncio
async def test_filesystem_proxy_validates_session(
    client: httpx.AsyncClient,
) -> None:
    """Filesystem proxy rejects unknown sessions."""
    fake_runner = _FakeRunnerClient(payload=_fs_list_payload())
    set_runner_router(_FakeRunnerRouter(fake_runner))  # type: ignore[arg-type]

    resp = await client.get(
        "/v1/sessions/5eca720dc2bc6cdc3a99028d7bd0f917/resources/environments/default/filesystem",
    )
    assert resp.status_code == 404
    assert not fake_runner.calls


# ── Server shell proxy test ──────────────────────────────────────


@pytest.mark.asyncio
async def test_shell_proxies_to_runner(
    client: httpx.AsyncClient,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """POST /environments/{id}/shell validates session then proxies."""
    published: list[tuple[str, dict[str, Any]]] = []
    monkeypatch.setattr(
        session_stream,
        "publish",
        lambda conversation_id, event: published.append((conversation_id, event)),
    )
    shell_payload = {
        "object": "session.environment.shell_result",
        "stdout": "hello\n",
        "stderr": "",
        "exit_code": 0,
        "timed_out": False,
        "cwd": "/workspace",
    }
    fake_runner = _FakeRunnerClient(payload=shell_payload)
    set_runner_router(_FakeRunnerRouter(fake_runner))  # type: ignore[arg-type]

    resp = await client.post(
        "/v1/sessions/79b22ebd2309e48fdeb450c65611d51b/resources/environments/default/shell",
        json={"command": "echo hello"},
    )
    assert resp.status_code == 200
    body = resp.json()
    assert body["object"] == "session.environment.shell_result"
    assert body["stdout"] == "hello\n"
    assert body["exit_code"] == 0
    assert body["timed_out"] is False
    assert fake_runner.calls == [
        (
            "POST",
            "/v1/sessions/79b22ebd2309e48fdeb450c65611d51b/resources/environments/default/shell",
        ),
    ]
    assert published == []


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("status", "response_body", "kind"),
    [
        (502, "", "empty"),
        (503, "private-upstream-body", "invalid_json"),
        (403, "private-upstream-body", "invalid_json"),
        (200, "private-upstream-body", "invalid_json"),
        (200, "[]", "non_object"),
    ],
    ids=["empty-gateway-error", "unavailable", "forbidden", "non-json-success", "array-success"],
)
@pytest.mark.parametrize(
    ("method", "resource_path", "body"),
    [
        ("POST", "shell", {"command": "private-shell-command"}),
        ("PUT", "filesystem/new.txt", {"content": "private-file-content"}),
        ("PATCH", "filesystem/existing.txt", {"old_text": "old", "new_text": "new"}),
        ("DELETE", "filesystem/old.txt", None),
    ],
)
async def test_resource_mutation_invalid_response_preserves_status_without_replaying(
    client: httpx.AsyncClient,
    caplog: pytest.LogCaptureFixture,
    status: int,
    response_body: str,
    kind: str,
    method: str,
    resource_path: str,
    body: dict[str, Any] | None,
) -> None:
    """Unreadable replies retain error status, safe evidence and mutation uncertainty."""
    path = (
        "/v1/sessions/79b22ebd2309e48fdeb450c65611d51b/resources/environments/default/"
        + resource_path
    )
    fake_runner = _FakeRunnerClient(
        text_responses={
            path: (
                status,
                response_body,
                {"content-type": "private-content-type", "x-request-id": "private-request-id"},
            )
        }
    )
    set_runner_router(_FakeRunnerRouter(fake_runner))  # type: ignore[arg-type]

    with caplog.at_level(logging.ERROR):
        response = await client.request(method, path, json=body)

    assert response.status_code == (status if status >= 400 else 502)
    assert "operation may have completed" in response.json()["detail"]
    assert fake_runner.calls == [(method, path)]
    records = [
        record
        for record in caplog.records
        if getattr(record, "event_name", None) == "runner_resource_response_invalid"
    ]
    assert len(records) == 1
    attributes = records[0].attributes
    assert attributes["http_status"] == status
    assert attributes["method"] == method
    assert attributes["response_kind"] == kind
    assert attributes["response_bytes"] == len(response_body)
    assert attributes["content_type"] == "other"
    assert "private-" not in response.text + records[0].getMessage() + json.dumps(attributes)


# ── Conversation deletion cleanup test ───────────────────────────


@pytest.mark.asyncio
async def test_session_file_cleanup_on_delete(
    file_client: httpx.AsyncClient,
    file_store: Any,
    artifact_store: _InMemoryArtifactStore,
) -> None:
    """Session file cleanup removes metadata and artifact bytes."""
    upload = await file_client.post(
        "/v1/sessions/79b22ebd2309e48fdeb450c65611d51b/resources/files",
        files={"file": ("cleanup.txt", b"session data", "text/plain")},
    )
    file_id = upload.json()["id"]
    assert artifact_store.get(file_id) is not None

    deleted_ids = file_store.delete_all_for_session("79b22ebd2309e48fdeb450c65611d51b")
    assert file_id in deleted_ids
    for fid in deleted_ids:
        artifact_store.delete(fid)

    assert file_store.get(file_id, session_id="79b22ebd2309e48fdeb450c65611d51b") is None
    assert file_id not in artifact_store._blobs


# ── Resource event persistence tests ─────────────────────────────


@pytest.mark.asyncio
async def test_file_upload_persists_resource_event(
    file_client: httpx.AsyncClient,
    file_conv_store: _ConversationStore,
) -> None:
    """Uploading a file persists a resource_event conversation item."""
    await file_client.post(
        "/v1/sessions/79b22ebd2309e48fdeb450c65611d51b/resources/files",
        files={"file": ("persist.txt", b"data", "text/plain")},
    )

    events = [i for i in file_conv_store.appended_items if i.type == "resource_event"]
    assert len(events) == 1
    assert events[0].data.event_type == "session.resource.created"
    assert events[0].data.resource_type == "file"
    assert events[0].data.resource is not None


@pytest.mark.asyncio
async def test_file_delete_persists_resource_event(
    file_client: httpx.AsyncClient,
    file_conv_store: _ConversationStore,
) -> None:
    """Deleting a file persists a resource_event conversation item."""
    upload = await file_client.post(
        "/v1/sessions/79b22ebd2309e48fdeb450c65611d51b/resources/files",
        files={"file": ("del.txt", b"gone", "text/plain")},
    )
    file_id = upload.json()["id"]
    file_conv_store.appended_items.clear()

    await file_client.delete(
        f"/v1/sessions/79b22ebd2309e48fdeb450c65611d51b/resources/files/{file_id}",
    )

    events = [i for i in file_conv_store.appended_items if i.type == "resource_event"]
    assert len(events) == 1
    assert events[0].data.event_type == "session.resource.deleted"
    assert events[0].data.resource_id == file_id
    assert events[0].data.resource_type == "file"


class _FakeStreamCtx:
    """Async-context-manager body for ``_FakeStreamingRunnerClient.stream``.

    Yields the configured SSE frame strings in order, then ends — the
    relay loop returns when it reads the terminal ``[DONE]`` frame.

    :param frames: SSE frame strings (each already terminated by a
        blank line) to yield from ``aiter_text``.
    """

    def __init__(self, frames: list[str]) -> None:
        self._frames = frames

    async def __aenter__(self) -> _FakeStreamCtx:
        """Enter the context, returning self as the response object."""
        return self

    async def __aexit__(self, *exc: object) -> bool:
        """Exit the context without suppressing exceptions."""
        return False

    def raise_for_status(self) -> None:
        """The scripted stream represents a successful HTTP response."""

    async def aiter_text(self) -> AsyncIterator[str]:
        """Yield each configured SSE frame string in order."""
        for frame in self._frames:
            yield frame


class _FakeStreamingRunnerClient:
    """Runner-client stub whose ``stream`` yields fixed SSE frames.

    Real stub class (not ``MagicMock``) so an unexpected method call
    raises ``AttributeError`` loudly instead of silently passing.

    :param frames: SSE frame strings the relay will consume from the
        runner's ``GET /v1/sessions/{id}/stream``.
    """

    def __init__(self, frames: list[str]) -> None:
        self._frames = frames
        self.stream_urls: list[str] = []

    def stream(self, method: str, url: str, timeout: object = None) -> _FakeStreamCtx:
        """Record the URL and return the canned streaming context."""
        del method, timeout
        self.stream_urls.append(url)
        return _FakeStreamCtx(self._frames)


def _sse_frame(payload: dict[str, Any]) -> str:
    """Encode one SSE ``data:`` frame from a JSON payload.

    :param payload: The event dict to JSON-encode.
    :returns: A complete SSE frame string ending in a blank line.
    """
    import json

    return "data: " + json.dumps(payload) + "\n\n"


class _ScriptedStreamCtx:
    """Stream context that runs side-effect hooks between SSE frames.

    Each step is either an SSE frame string (yielded to the relay) or a
    zero-arg callable (run between frames). Because the relay fully
    processes one frame before pulling the next chunk, a callable step
    runs at a deterministic point — after every prior frame's processing
    and before any later frame's — which is how these tests install the
    stop fence "mid-turn" exactly the way the ``POST /events`` route does.

    :param steps: Ordered frames and hooks to execute.
    """

    def __init__(self, steps: list[str | Callable[[], None]]) -> None:
        self._steps = steps

    async def __aenter__(self) -> _ScriptedStreamCtx:
        """Enter the context, returning self as the response object."""
        return self

    async def __aexit__(self, *exc: object) -> bool:
        """Exit the context without suppressing exceptions."""
        return False

    def raise_for_status(self) -> None:
        """The scripted stream represents a successful HTTP response."""

    async def aiter_text(self) -> AsyncIterator[str]:
        """Yield frame steps in order, running callable steps in between."""
        for step in self._steps:
            if callable(step):
                step()
            else:
                yield step


class _ScriptedStreamingRunnerClient:
    """Runner-client stub whose ``stream`` interleaves frames and hooks.

    Real stub class (not ``MagicMock``) so an unexpected method call
    raises ``AttributeError`` loudly instead of silently passing.

    :param steps: SSE frame strings and zero-arg hooks, in order — see
        :class:`_ScriptedStreamCtx`.
    """

    def __init__(self, steps: list[str | Callable[[], None]]) -> None:
        self._steps = steps

    def stream(self, method: str, url: str, timeout: object = None) -> _ScriptedStreamCtx:
        """Return the scripted streaming context."""
        del method, url, timeout
        return _ScriptedStreamCtx(self._steps)


@pytest.mark.asyncio
async def test_relay_persists_terminal_resource_created_from_runner() -> None:
    """The relay persists a ``resource_event`` for a runner-emitted create.

    An agent ``sys_terminal_launch`` makes the runner emit
    ``session.resource.created`` on its SSE stream. The Omnigent relay must
    persist a durable ``resource_event`` item so a client reconnecting
    mid-turn rediscovers the terminal in the snapshot — matching the
    REST resource path.
    """
    from omnigent.server.routes.sessions import _relay_runner_stream

    store = _ConversationStore()
    client = _FakeStreamingRunnerClient(
        [
            _sse_frame(
                {
                    "type": "session.resource.created",
                    "resource": {
                        "id": "terminal_zsh_s1",
                        "type": "terminal",
                        "name": "zsh:s1",
                        "metadata": {"terminal_name": "zsh", "session_key": "s1"},
                    },
                }
            ),
            "data: [DONE]\n\n",
        ]
    )

    await _relay_runner_stream("79b22ebd2309e48fdeb450c65611d51b", client, store)  # type: ignore[arg-type]

    events = [i for i in store.appended_items if i.type == "resource_event"]
    # Exactly one durable item — the created event. Zero would mean the
    # relay dropped it (the bug this change fixes); more than one would
    # mean a non-resource frame leaked into the resource-event path.
    assert len(events) == 1, f"expected 1 resource_event, got {store.appended_items}"
    assert events[0].data.event_type == "session.resource.created"
    assert events[0].data.resource_id == "terminal_zsh_s1"
    assert events[0].data.resource_type == "terminal"
    # Persisted item carries the full resource dict for snapshot replay.
    assert events[0].data.resource is not None
    assert events[0].data.resource["id"] == "terminal_zsh_s1"
    # Resource events thread on the session id (matches the REST path).
    assert events[0].response_id == "79b22ebd2309e48fdeb450c65611d51b"


@pytest.mark.asyncio
async def test_relay_does_not_persist_transient_terminal_resource_created() -> None:
    """Retry recovery publishes terminal readiness without changing history."""
    from omnigent.server.routes.sessions import _relay_runner_stream

    store = _ConversationStore()
    client = _FakeStreamingRunnerClient(
        [
            _sse_frame(
                {
                    "type": "session.resource.created",
                    "persist_resource_event": False,
                    "resource": {
                        "id": "terminal_claude_main",
                        "type": "terminal",
                        "name": "claude:main",
                        "metadata": {"terminal_name": "claude", "session_key": "main"},
                    },
                }
            ),
            "data: [DONE]\n\n",
        ]
    )

    await _relay_runner_stream("79b22ebd2309e48fdeb450c65611d51b", client, store)  # type: ignore[arg-type]

    events = [item for item in store.appended_items if item.type == "resource_event"]
    assert events == []


@pytest.mark.asyncio
async def test_relay_persists_terminal_resource_deleted_from_runner() -> None:
    """The relay persists a ``resource_event`` for a runner-emitted delete.

    The symmetric teardown: an agent ``sys_terminal_close`` makes the
    runner emit ``session.resource.deleted``; the relay persists the
    durable delete item.
    """
    from omnigent.server.routes.sessions import _relay_runner_stream

    store = _ConversationStore()
    client = _FakeStreamingRunnerClient(
        [
            _sse_frame(
                {
                    "type": "session.resource.deleted",
                    "resource_id": "terminal_zsh_s1",
                    "resource_type": "terminal",
                    "session_id": "79b22ebd2309e48fdeb450c65611d51b",
                }
            ),
            "data: [DONE]\n\n",
        ]
    )

    await _relay_runner_stream("79b22ebd2309e48fdeb450c65611d51b", client, store)  # type: ignore[arg-type]

    events = [i for i in store.appended_items if i.type == "resource_event"]
    assert len(events) == 1, f"expected 1 resource_event, got {store.appended_items}"
    assert events[0].data.event_type == "session.resource.deleted"
    assert events[0].data.resource_id == "terminal_zsh_s1"
    assert events[0].data.resource_type == "terminal"
    # Delete carries no resource body.
    assert events[0].data.resource is None


@pytest.mark.asyncio
async def test_relay_persists_failed_status_error_labels_from_runner() -> None:
    """Runner ``session.status: failed`` error details survive reload."""
    from omnigent.server.routes.sessions import _relay_runner_stream

    store = _ConversationStore()
    client = _FakeStreamingRunnerClient(
        [
            _sse_frame(
                {
                    "type": "session.status",
                    "status": "failed",
                    "error": {
                        "code": "required_terminal_exited",
                        "message": "Required terminal exited unexpectedly",
                    },
                }
            ),
            "data: [DONE]\n\n",
        ]
    )

    await _relay_runner_stream("79b22ebd2309e48fdeb450c65611d51b", client, store)  # type: ignore[arg-type]

    assert (
        store._conversations["79b22ebd2309e48fdeb450c65611d51b"].labels[
            "omnigent.last_task_error_code"
        ]
        == "required_terminal_exited"
    )
    assert (
        store._conversations["79b22ebd2309e48fdeb450c65611d51b"].labels[
            "omnigent.last_task_error_message"
        ]
        == "Required terminal exited unexpectedly"
    )


@pytest.mark.asyncio
async def test_relay_truncates_long_error_message_before_persisting() -> None:
    """A >256-char error message is truncated before the label write.

    Long messages (tracebacks, 5xx bodies) overflow the String(256)
    ``conversation_labels.value`` column and previously caused a
    ``DataError`` that silently dropped the failure reason — the session
    rendered as bare ``"failed"`` with no explanation on reload.
    Truncation must happen inside the relay (the real call site) so no
    long message ever reaches the store.
    """
    from omnigent.server.routes.sessions import _LABEL_VALUE_MAX_LEN, _relay_runner_stream

    store = _ConversationStore()
    long_message = "Runner MCP execute failed: " + "x" * 300  # 327 chars, well over 256
    client = _FakeStreamingRunnerClient(
        [
            _sse_frame(
                {
                    "type": "session.status",
                    "status": "failed",
                    "error": {
                        "code": "mcp_error",
                        "message": long_message,
                    },
                }
            ),
            "data: [DONE]\n\n",
        ]
    )

    await _relay_runner_stream("79b22ebd2309e48fdeb450c65611d51b", client, store)  # type: ignore[arg-type]

    stored = store._conversations["79b22ebd2309e48fdeb450c65611d51b"].labels[
        "omnigent.last_task_error_message"
    ]
    assert len(stored) <= _LABEL_VALUE_MAX_LEN


@pytest.mark.asyncio
async def test_relay_persists_routing_decision_before_assistant_output() -> None:
    """The relay persists a turn-start ``routing_decision`` item BEFORE the
    turn's assistant output.

    The runner's cost advisor emits the router's verdict as a
    ``response.output_item.done`` (item type ``routing_decision``) at turn
    start, before ``response.in_progress`` and any assistant message. The
    relay must persist it as a durable, display-only item at that position
    so a reload renders the chip before the answer it sized — not after.
    """
    from omnigent.server.routes.sessions import _relay_runner_stream

    store = _ConversationStore()
    client = _FakeStreamingRunnerClient(
        [
            _sse_frame(
                {
                    "type": "response.output_item.done",
                    "item": {
                        "type": "routing_decision",
                        "model": "databricks-claude-opus-4-8",
                        "tier": "expensive",
                        "applied": True,
                        "rationale": "multi-file refactor needs deep reasoning",
                    },
                }
            ),
            _sse_frame({"type": "response.in_progress", "response": {"id": "resp_turn"}}),
            _sse_frame(
                {
                    "type": "response.output_item.done",
                    "item": {
                        "type": "message",
                        "role": "assistant",
                        "content": [{"type": "output_text", "text": "Done refactoring."}],
                        # Field name the relay's parse_item_data expects for an
                        # assistant message (serialized as ``model`` on the wire).
                        "agent": "databricks-claude-opus-4-8",
                    },
                }
            ),
            "data: [DONE]\n\n",
        ]
    )

    await _relay_runner_stream("79b22ebd2309e48fdeb450c65611d51b", client, store)  # type: ignore[arg-type]

    # Arrival order is preserved, and the router item lands BEFORE the
    # assistant message. If the order flipped (or the routing item were
    # dropped), the chip would render after the answer or not at all.
    types_in_order = [i.type for i in store.appended_items]
    assert types_in_order == ["routing_decision", "message"], (
        f"expected [routing_decision, message], got {types_in_order}"
    )
    routing = store.appended_items[0]
    # Every render field round-tripped through RoutingDecisionData on
    # persist — a parse failure would have dropped the item entirely.
    assert routing.data.model == "databricks-claude-opus-4-8"
    assert routing.data.applied is True
    assert routing.data.rationale == "multi-file refactor needs deep reasoning"


@pytest.mark.asyncio
async def test_relay_routing_decision_live_event_carries_persisted_id() -> None:
    """The relay re-publishes the routing decision live with the store id.

    The raw runner event has no item id, so a turn-start snapshot refetch
    (which fetches the just-persisted item with its store id) would render
    a SECOND chip alongside the live one. The relay must publish the live
    ``response.output_item.done`` carrying the persisted item id so the
    web UI dedups both copies by ``ctx.itemId`` — exactly one chip.
    """
    from omnigent.runtime import session_stream
    from omnigent.server.routes.sessions import _relay_runner_stream

    published: list[dict[str, Any]] = []
    routing_seen = asyncio.Event()

    async def _consume() -> None:
        async for event in session_stream.subscribe("79b22ebd2309e48fdeb450c65611d51b"):
            published.append(event)
            item = event.get("item")
            if isinstance(item, dict) and item.get("type") == "routing_decision":
                routing_seen.set()

    consumer = asyncio.create_task(_consume())
    await asyncio.sleep(0)
    try:
        store = _ConversationStore()
        client = _FakeStreamingRunnerClient(
            [
                _sse_frame(
                    {
                        "type": "response.output_item.done",
                        "item": {
                            "type": "routing_decision",
                            "model": "databricks-claude-haiku-4-5",
                            "tier": "cheap",
                            "applied": False,
                            "rationale": "trivial question",
                        },
                    }
                ),
                "data: [DONE]\n\n",
            ]
        )
        await _relay_runner_stream("79b22ebd2309e48fdeb450c65611d51b", client, store)  # type: ignore[arg-type]
        await asyncio.wait_for(routing_seen.wait(), timeout=1)
    finally:
        consumer.cancel()
        with contextlib.suppress(asyncio.CancelledError):
            await consumer

    routing_items = [i for i in store.appended_items if i.type == "routing_decision"]
    # Persisted exactly once (the dedicated relay branch handles it and
    # ``continue``s, so the general persist path doesn't also store it).
    assert len(routing_items) == 1, f"expected 1 persisted item, got {store.appended_items}"
    persisted_id = routing_items[0].id

    routing_live = [
        e
        for e in published
        if isinstance(e.get("item"), dict) and e["item"].get("type") == "routing_decision"
    ]
    # Exactly one live frame, carrying the SAME id as the persisted item —
    # a null/missing id (the raw runner event) would not dedup against a
    # snapshot-merged copy and would double-render the chip.
    assert len(routing_live) == 1, f"expected 1 live routing frame, got {published}"
    assert routing_live[0]["item"]["id"] == persisted_id
    # Verdict fields survive the live re-publish too.
    assert routing_live[0]["item"]["applied"] is False
    assert routing_live[0]["item"]["model"] == "databricks-claude-haiku-4-5"


@pytest.mark.asyncio
async def test_relay_drops_malformed_routing_decision() -> None:
    """A malformed routing item (empty model) is dropped, not persisted.

    The runner should never emit one, but a bad frame must not poison the
    relay or persist a chip that can't render. The frame is parsed by
    ``RoutingDecisionData`` (which rejects an empty model); on failure the
    relay drops it.
    """
    from omnigent.server.routes.sessions import _relay_runner_stream

    store = _ConversationStore()
    client = _FakeStreamingRunnerClient(
        [
            _sse_frame(
                {
                    "type": "response.output_item.done",
                    "item": {
                        "type": "routing_decision",
                        "model": "",
                        "tier": "expensive",
                        "applied": True,
                        "rationale": "x",
                    },
                }
            ),
            "data: [DONE]\n\n",
        ]
    )

    await _relay_runner_stream("79b22ebd2309e48fdeb450c65611d51b", client, store)  # type: ignore[arg-type]

    routing = [i for i in store.appended_items if i.type == "routing_decision"]
    # Empty-model frame dropped — zero persisted. A persisted item would
    # mean the relay stored a chip with no model to render.
    assert routing == []


@pytest.mark.asyncio
async def test_relay_does_not_persist_session_level_response_error() -> None:
    """The relay does not persist a startup ``response.error`` orphan.

    A runner can emit ``response.error`` before any response lifecycle
    frame while auto-creating a native terminal. That is a session
    status signal, not a transcript turn. Persisting it would create a
    top-of-transcript error that is duplicated when the next user
    message fast-fails and records its own ordered ``message,error``
    pair.
    """
    from omnigent.server.routes.sessions import _relay_runner_stream

    store = _ConversationStore()
    client = _FakeStreamingRunnerClient(
        [
            _sse_frame(
                {
                    "type": "response.error",
                    "source": "execution",
                    "error": {
                        "code": "native_terminal_start_failed",
                        "message": "Native Codex requires the 'codex' CLI on PATH.",
                    },
                }
            ),
            "data: [DONE]\n\n",
        ]
    )

    await _relay_runner_stream("79b22ebd2309e48fdeb450c65611d51b", client, store)  # type: ignore[arg-type]

    errors = [i for i in store.appended_items if i.type == "error"]
    assert errors == []


@pytest.mark.asyncio
async def test_relay_persists_in_turn_response_error_once_from_runner() -> None:
    """The relay durably stores an in-turn runner error banner once.

    Once a ``response.in_progress`` frame establishes the active turn,
    a following ``response.error`` is transcript-scoped. The relay
    persists that visible error payload so refresh shows the banner, but
    still dedupes identical frames so history is not spammed.
    """
    from omnigent.server.routes.sessions import _relay_runner_stream

    store = _ConversationStore()
    client = _FakeStreamingRunnerClient(
        [
            _sse_frame(
                {
                    "type": "response.in_progress",
                    "response": {"id": "resp_turn"},
                }
            ),
            _sse_frame(
                {
                    "type": "response.error",
                    "source": "execution",
                    "error": {
                        "code": "native_terminal_start_failed",
                        "message": "Native Codex requires the 'codex' CLI on PATH.",
                    },
                }
            ),
            _sse_frame(
                {
                    "type": "response.error",
                    "source": "execution",
                    "error": {
                        "code": "native_terminal_start_failed",
                        "message": "Native Codex requires the 'codex' CLI on PATH.",
                    },
                }
            ),
            "data: [DONE]\n\n",
        ]
    )

    await _relay_runner_stream("79b22ebd2309e48fdeb450c65611d51b", client, store)  # type: ignore[arg-type]

    errors = [i for i in store.appended_items if i.type == "error"]
    # One durable error proves the first in-turn frame was persisted;
    # zero would mean refresh loses the banner, while two would mean
    # reconnect/retry frames can spam the transcript.
    assert len(errors) == 1, f"expected 1 durable error item, got {store.appended_items}"
    assert errors[0].response_id == "resp_turn"
    assert errors[0].data.source == "execution"
    assert errors[0].data.code == "native_terminal_start_failed"
    assert errors[0].data.message == "Native Codex requires the 'codex' CLI on PATH."


@pytest.mark.asyncio
async def test_relay_dedupes_duplicate_error_persistence_but_forwards_live_frames() -> None:
    """Duplicate runner errors are deduped only in durable history.

    Reconnect can make a runner re-emit the same startup failure. The
    relay still forwards the runner's live stream exactly, but it
    persists only the first matching banner until another user message
    starts a new transcript turn.
    """
    from omnigent.runtime import session_stream
    from omnigent.server.routes.sessions import _relay_runner_stream

    published: list[dict[str, Any]] = []
    live_errors_seen = asyncio.Event()

    async def _consume() -> None:
        async for event in session_stream.subscribe("79b22ebd2309e48fdeb450c65611d51b"):
            published.append(event)
            if len([item for item in published if item.get("type") == "response.error"]) == 2:
                live_errors_seen.set()

    consumer = asyncio.create_task(_consume())
    await asyncio.sleep(0)
    try:
        store = _ConversationStore()
        client = _FakeStreamingRunnerClient(
            [
                _sse_frame(
                    {
                        "type": "response.in_progress",
                        "response": {"id": "resp_turn"},
                    }
                ),
                _sse_frame(
                    {
                        "type": "response.error",
                        "source": "execution",
                        "error": {
                            "code": "native_terminal_start_failed",
                            "message": "Native Codex requires the 'codex' CLI on PATH.",
                        },
                    }
                ),
                _sse_frame(
                    {
                        "type": "response.error",
                        "source": "execution",
                        "error": {
                            "code": "native_terminal_start_failed",
                            "message": "Native Codex requires the 'codex' CLI on PATH.",
                        },
                    }
                ),
                "data: [DONE]\n\n",
            ]
        )

        await _relay_runner_stream("79b22ebd2309e48fdeb450c65611d51b", client, store)  # type: ignore[arg-type]
        await asyncio.wait_for(live_errors_seen.wait(), timeout=1)
    finally:
        consumer.cancel()
        with contextlib.suppress(asyncio.CancelledError):
            await consumer

    error_events = [event for event in published if event.get("type") == "response.error"]
    # Two live frames proves persistence dedupe does not alter the
    # producer stream; one would mean reconnect frames are being
    # suppressed before clients see them.
    assert len(error_events) == 2
    errors = [i for i in store.appended_items if i.type == "error"]
    # One durable item is the transcript dedupe invariant: zero loses
    # the refresh banner, while two duplicates the same runner failure.
    assert len(errors) == 1


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "failure_context",
    [
        pytest.param(None, id="legacy"),
        pytest.param("malformed", id="malformed-context"),
        pytest.param(
            {
                "failure_id": "err_synthetic_startup",
                "failure_source": "native_terminal_start",
                "exception_type": "RuntimeError",
                "exception_cause_type": "FileNotFoundError",
                "native_launch_os_errno": 2,
                "native_launch_os_errno_name": "ENOENT",
                "native_launch_code_origin": "omnigent.runner.native.orchestration.launch:42",
                "origin": "forged",
                "exception_message": "private launch path",
            },
            id="structured-context",
        ),
    ],
)
async def test_native_dispatch_fast_fails_and_consumes_message_on_terminal_error(
    caplog: pytest.LogCaptureFixture,
    failure_context: object,
) -> None:
    """Definitive native terminal failure consumes the user message quickly.

    The Omnigent server first asks the runner to ensure the native terminal.
    When the runner returns a structured startup failure, Omnigent must not
    create a pending input or forward into the dead terminal. It should
    persist the user message plus a durable error item instead.
    """
    from omnigent.server.routes.sessions import _dispatch_session_event_to_runner

    store = _ConversationStore()
    conv = store.get_conversation("64a784c3aa907d1774f44313546947c6")
    assert conv is not None
    client = _FakeRunnerClient(
        responses={
            "/v1/sessions/64a784c3aa907d1774f44313546947c6/resources/terminals": (
                500,
                {
                    "error": {
                        "code": "native_terminal_start_failed",
                        "message": "Native Claude requires the 'claude' CLI on PATH.",
                    },
                    **(
                        {"failure_context": failure_context} if failure_context is not None else {}
                    ),
                },
            )
        }
    )
    body = SessionEventInput(
        type="message",
        data={"role": "user", "content": [{"type": "input_text", "text": "try again"}]},
    )

    result = await _dispatch_session_event_to_runner(
        "64a784c3aa907d1774f44313546947c6",
        conv,
        body,
        store,  # type: ignore[arg-type]
        client,  # type: ignore[arg-type]
        agent_name="claude-native-ui",
        file_store=None,
        artifact_store=None,
        created_by="alice@example.com",
        factory=None,
    )

    assert result.pending_id is None
    assert result.item_id is not None
    assert [call[0] for call in client.post_json_calls] == [
        "/v1/sessions/64a784c3aa907d1774f44313546947c6/resources/terminals"
    ]
    messages = [i for i in store.appended_items if i.type == "message"]
    errors = [i for i in store.appended_items if i.type == "error"]
    assert [i.type for i in store.appended_items] == ["message", "error"]
    # One message means the failed turn was consumed. Zero would leave
    # the input pending forever; two would mean the Omnigent fast-fail path
    # duplicated the user's message.
    assert len(messages) == 1
    assert messages[0].created_by == "alice@example.com"
    assert messages[0].data.content == [{"type": "input_text", "text": "try again"}]
    # One error means the consumed message has exactly one visible
    # failure sibling. Zero would be silent after refresh; two would
    # duplicate the same terminal-start failure.
    assert len(errors) == 1
    assert errors[0].data.code == "native_terminal_start_failed"
    assert errors[0].data.message == "Native Claude requires the 'claude' CLI on PATH."
    [record] = [
        r for r in caplog.records if getattr(r, "event_name", None) == "session_turn_failed"
    ]
    assert record.attributes["origin"] == "native_terminal_boot_failed"
    if isinstance(failure_context, dict):
        assert record.attributes["failure_id"] == failure_context["failure_id"]
        assert record.attributes["exception_cause_type"] == "FileNotFoundError"
        assert record.attributes["native_launch_os_errno"] == "2"
        assert record.attributes["native_launch_os_errno_name"] == "ENOENT"
        assert record.attributes["native_launch_code_origin"].endswith(".launch:42")
        assert "private launch path" not in str(record.attributes)
    else:
        assert "failure_id" not in record.attributes


@pytest.mark.asyncio
@pytest.mark.parametrize("agent_revision", [None, "bundle.zip:mcp:selection-v2"])
async def test_kiro_native_dispatch_forwards_without_persisting(
    caplog: pytest.LogCaptureFixture,
    agent_revision: str | None,
) -> None:
    """Kiro web-chat input is mirrored by Kiro's session forwarder."""
    from omnigent.runtime import pending_inputs
    from omnigent.server.routes.sessions import _dispatch_session_event_to_runner

    pending_inputs.reset_for_tests()
    store = _ConversationStore()
    conv = store.get_conversation("823dbd1aab969b5a813fac59bb977a77")
    assert conv is not None
    client = _FakeRunnerClient()
    body = SessionEventInput(
        type="message",
        data={
            "role": "user",
            "content": [{"type": "input_text", "text": "hello"}],
            "stable_id": "a" * 32,
        },
    )
    caplog.set_level("INFO")

    try:
        result = await _dispatch_session_event_to_runner(
            "823dbd1aab969b5a813fac59bb977a77",
            conv,
            body,
            store,  # type: ignore[arg-type]
            client,  # type: ignore[arg-type]
            agent_name="kiro-native-ui",
            agent_revision=agent_revision,
            file_store=None,
            artifact_store=None,
            created_by="alice@example.com",
            factory=None,
        )

        assert result.item_id is None
        assert result.pending_id is not None
        assert result.pending_id.startswith("pending_")
        assert [call[0] for call in client.post_json_calls] == [
            "/v1/sessions/823dbd1aab969b5a813fac59bb977a77/resources/terminals",
            "/v1/sessions/823dbd1aab969b5a813fac59bb977a77/events",
        ]
        pending = pending_inputs.snapshot_for("823dbd1aab969b5a813fac59bb977a77")
        assert len(pending) == 1
        assert pending[0]["content"] == [{"type": "input_text", "text": "hello"}]
        assert store.appended_items == []
        forwarded = client.post_json_calls[1][1]
        assert forwarded["agent_id"] == "2c515637c67d0717ad0bebc2747b71bc"
        if agent_revision is None:
            assert "agent_revision" not in forwarded
        else:
            assert forwarded["agent_revision"] == agent_revision
        assert forwarded["model"] == "kiro-native-ui"
        assert forwarded["input_stable_id"] == "a" * 32
        assert forwarded["pending_id"] == result.pending_id
        assert len(forwarded["delivery_attempt_id"]) == 32
        assert forwarded["input_enqueued_at_ms"] > 0
        repeated = await _dispatch_session_event_to_runner(
            conv.id,
            conv,
            body,
            store,
            client,  # type: ignore[arg-type]
            agent_name="kiro-native-ui",
            agent_revision=agent_revision,
            file_store=None,
            artifact_store=None,
            created_by="alice@example.com",
            factory=None,
        )
        assert repeated.pending_id == result.pending_id
        assert len([call for call in client.post_json_calls if call[0].endswith("/events")]) == 1
        events = {getattr(r, "event_name", None): r for r in caplog.records}
        for event_name in (
            "native_input_enqueued",
            "turn_dispatched",
            "native_input_retry_deduplicated",
        ):
            attrs = events[event_name].attributes
            assert attrs["input_stable_id"] == "a" * 32
            assert attrs["pending_id"] == result.pending_id
            assert attrs["delivery_attempt_id"] == forwarded["delivery_attempt_id"]
            assert "hello" not in repr(attrs)
    finally:
        pending_inputs.reset_for_tests()


@pytest.mark.asyncio
async def test_codex_side_dispatch_forwards_without_pending_input_diagnostics(
    caplog: pytest.LogCaptureFixture,
) -> None:
    """A side-chat command bypasses the parent's pending-input queue."""
    from omnigent.native.input_diagnostics import INPUT_FIELDS, input_delivery_scope
    from omnigent.runtime import pending_inputs
    from omnigent.server.routes.sessions import _dispatch_session_event_to_runner

    pending_inputs.reset_for_tests()
    store = _ConversationStore()
    conv = store.get_conversation("823dbd1aab969b5a813fac59bb977a77")
    assert conv is not None
    conv.labels["omnigent.wrapper"] = "codex-native-ui"
    client = _FakeRunnerClient()
    body = SessionEventInput(
        type="message",
        data={
            "role": "user",
            "content": [{"type": "input_text", "text": "/side explain this function"}],
            "stable_id": "a" * 32,
        },
    )
    caplog.set_level("INFO")

    try:
        with input_delivery_scope({"input_stable_id": "b" * 32}):
            result = await _dispatch_session_event_to_runner(
                conv.id,
                conv,
                body,
                store,
                client,  # type: ignore[arg-type]
                agent_name="codex-native-ui",
                file_store=None,
                artifact_store=None,
                factory=None,
            )

        assert result.item_id is None
        assert result.pending_id is None
        assert pending_inputs.snapshot_for(conv.id) == []
        assert store.appended_items == []
        [forwarded] = [
            payload for path, payload in client.post_json_calls if path.endswith("/events")
        ]
        assert forwarded["content"] == body.data["content"]
        assert not INPUT_FIELDS.intersection(forwarded)
        assert not any(
            str(getattr(record, "event_name", "")).startswith("native_input_")
            for record in caplog.records
        )
    finally:
        pending_inputs.reset_for_tests()


@pytest.mark.asyncio
@pytest.mark.parametrize("cancelled", [False, True])
async def test_kiro_native_dispatch_clears_pending_when_injection_fails(
    cancelled: bool, caplog: pytest.LogCaptureFixture
) -> None:
    """A failed Kiro tmux injection must not leave a ghost pending input."""
    from omnigent.runtime import pending_inputs
    from omnigent.server.routes.sessions import _dispatch_session_event_to_runner

    pending_inputs.reset_for_tests()
    store = _ConversationStore()
    conv = store.get_conversation("823dbd1aab969b5a813fac59bb977a77")
    assert conv is not None

    class _FailingForwardClient(_FakeRunnerClient):
        def _make_response(self, method: str, url: str) -> httpx.Response:
            if cancelled and url.endswith("/events"):
                raise asyncio.CancelledError()
            return super()._make_response(method, url)

    client = _FailingForwardClient(
        responses={
            "/v1/sessions/823dbd1aab969b5a813fac59bb977a77/events": (500, {"error": "tmux failed"})
        }
    )
    body = SessionEventInput(
        type="message",
        data={
            "role": "user",
            "content": [{"type": "input_text", "text": "private prompt"}],
            "stable_id": "a" * 32,
        },
    )
    caplog.set_level("INFO")

    try:
        with pytest.raises(asyncio.CancelledError if cancelled else HTTPException):
            await _dispatch_session_event_to_runner(
                "823dbd1aab969b5a813fac59bb977a77",
                conv,
                body,
                store,  # type: ignore[arg-type]
                client,  # type: ignore[arg-type]
                agent_name="kiro-native-ui",
                file_store=None,
                artifact_store=None,
                created_by="alice@example.com",
                factory=None,
            )

        assert [call[0] for call in client.post_json_calls] == [
            "/v1/sessions/823dbd1aab969b5a813fac59bb977a77/resources/terminals",
            "/v1/sessions/823dbd1aab969b5a813fac59bb977a77/events",
        ]
        assert store.appended_items == []
        assert pending_inputs.snapshot_for("823dbd1aab969b5a813fac59bb977a77") == []
        [record] = [
            record
            for record in caplog.records
            if getattr(record, "event_name", None) == "native_input_forward_finished"
        ]
        forwarded = client.post_json_calls[1][1]
        attrs = record.attributes
        assert attrs["outcome"] == ("cancelled" if cancelled else "error")
        assert attrs["input_stable_id"] == "a" * 32
        for key in ("pending_id", "delivery_attempt_id", "input_enqueued_at_ms"):
            assert attrs[key] == forwarded[key]
        assert "private prompt" not in repr(attrs)
    finally:
        pending_inputs.reset_for_tests()


@pytest.mark.asyncio
async def test_kiro_external_prompt_matches_pending_and_reports_skipped_input() -> None:
    """A failed Kiro prompt must not make the next prompt clear the wrong pending input."""
    from omnigent.runtime import pending_inputs
    from omnigent.server.routes.sessions import _persist_external_conversation_item

    pending_inputs.reset_for_tests()
    store = _ConversationStore()
    conv = store.get_conversation("823dbd1aab969b5a813fac59bb977a77")
    assert conv is not None
    first = pending_inputs.record(
        "823dbd1aab969b5a813fac59bb977a77",
        [{"type": "input_text", "text": "!!!! XOXOX !!!!"}],
        created_by="alice@example.com",
    )
    second = pending_inputs.record(
        "823dbd1aab969b5a813fac59bb977a77",
        [{"type": "input_text", "text": "tell me a joke"}],
        created_by="alice@example.com",
    )
    body = SessionEventInput(
        type="external_conversation_item",
        data={
            "item_type": "message",
            "item_data": {
                "role": "user",
                "content": [{"type": "input_text", "text": "tell me a joke"}],
            },
            "response_id": "kiro:prompt-joke",
        },
    )

    try:
        item_id = await _persist_external_conversation_item(
            "823dbd1aab969b5a813fac59bb977a77",
            conv,
            body,
            store,  # type: ignore[arg-type]
        )

        assert item_id == "item_2"
        assert pending_inputs.snapshot_for("823dbd1aab969b5a813fac59bb977a77") == []
        assert [item.type for item in store.appended_items] == ["message", "error", "message"]
        skipped_user, skipped_error, matched_user = store.appended_items
        assert skipped_user.data.role == "user"
        assert skipped_user.data.content == [{"type": "input_text", "text": "!!!! XOXOX !!!!"}]
        assert skipped_user.created_by == "alice@example.com"
        assert skipped_error.data.code == "kiro_native_prompt_not_recorded"
        assert matched_user.data.role == "user"
        assert matched_user.data.content == [{"type": "input_text", "text": "tell me a joke"}]
        assert matched_user.created_by == "alice@example.com"
        assert first != second
    finally:
        pending_inputs.reset_for_tests()


@pytest.mark.asyncio
async def test_kiro_skipped_entries_persist_before_the_matched_item() -> None:
    """Failed Kiro prompts must precede the accepted prompt in stored order."""
    from omnigent.runtime import pending_inputs
    from omnigent.server.routes.sessions import _persist_external_conversation_item

    pending_inputs.reset_for_tests()
    store = _ConversationStore()
    sid = "823dbd1aab969b5a813fac59bb977a77"
    conv = store.get_conversation(sid)
    assert conv is not None
    for text in ("first failed", "second failed", "tell me a joke"):
        pending_inputs.record(
            sid, [{"type": "input_text", "text": text}], created_by="alice@example.com"
        )
    body = SessionEventInput(
        type="external_conversation_item",
        data={
            "item_type": "message",
            "item_data": {
                "role": "user",
                "content": [{"type": "input_text", "text": "tell me a joke"}],
            },
            "response_id": "kiro:prompt-joke",
            "source_id": "kiro:prompt-joke:0",
        },
    )

    try:
        item_id = await _persist_external_conversation_item(
            sid,
            conv,
            body,
            store,  # type: ignore[arg-type]
        )

        # Stored order mirrors the live broadcast: both skipped web inputs
        # (each a user message + error pair) precede the accepted prompt.
        assert [i.type for i in store.appended_items] == [
            "message",
            "error",
            "message",
            "error",
            "message",
        ]
        first_user, _err1, second_user, _err2, matched_user = store.appended_items
        assert first_user.data.content == [{"type": "input_text", "text": "first failed"}]
        assert second_user.data.content == [{"type": "input_text", "text": "second failed"}]
        assert matched_user.data.content == [{"type": "input_text", "text": "tell me a joke"}]
        assert item_id == matched_user.id
        assert pending_inputs.snapshot_for(sid) == []
    finally:
        pending_inputs.reset_for_tests()


@pytest.mark.asyncio
async def test_kiro_duplicate_repost_restores_skipped_entries_unpersisted() -> None:
    """A duplicate re-post restores skipped drains instead of persisting them."""
    from omnigent.runtime import pending_inputs
    from omnigent.server.routes.sessions import _persist_external_conversation_item

    class _DedupingStore(_ConversationStore):
        """Store whose matched item is already persisted: every append dedupes."""

        def append(
            self,
            conversation_id: str,
            items: list[Any],
            *,
            delivery_claim: DeliveryClaim | None = None,
        ) -> list[Any]:
            result = [
                ConversationItem(
                    id=item.stable_id or f"item_{i}",
                    type=item.type,
                    status="completed",
                    response_id=item.response_id,
                    created_at=1,
                    data=item.data,
                    deduplicated=True,
                )
                for i, item in enumerate(items)
            ]
            self.appended_items.extend(result)
            return result

    pending_inputs.reset_for_tests()
    store = _DedupingStore()
    sid = "823dbd1aab969b5a813fac59bb977a77"
    conv = store.get_conversation(sid)
    assert conv is not None
    recorded = [
        pending_inputs.record(
            sid, [{"type": "input_text", "text": text}], created_by="alice@example.com"
        )
        for text in ("first failed", "second failed", "tell me a joke")
    ]
    body = SessionEventInput(
        type="external_conversation_item",
        data={
            "item_type": "message",
            "item_data": {
                "role": "user",
                "content": [{"type": "input_text", "text": "tell me a joke"}],
            },
            "response_id": "kiro:prompt-joke",
            "source_id": "kiro:prompt-joke:0",
        },
    )

    try:
        await _persist_external_conversation_item(
            sid,
            conv,
            body,
            store,  # type: ignore[arg-type]
        )

        # The batch was submitted but all items came back deduplicated (retry
        # of an already-committed message); skipped drains are restored.
        assert all(item.deduplicated for item in store.appended_items)
        snapshot = pending_inputs.snapshot_for(sid)
        assert [entry["pending_id"] for entry in snapshot] == recorded
    finally:
        pending_inputs.reset_for_tests()


@pytest.mark.asyncio
async def test_claude_native_mirror_matches_pending_text_and_reports_lost_input() -> None:
    """A web message Claude never recorded must not take the next message's drain.

    A pasted message the TUI never recorded (a dying host, a hook that failed
    closed) leaves its entry at the head of the queue. Draining by position
    would hand that entry to the NEXT mirrored message and name it in
    ``session.input.consumed``, so every client settles the wrong bubble and the
    new message renders twice. The mirror's text selects its own entry; the
    skipped one is persisted as an undelivered message with an error.
    """
    from omnigent.runtime import pending_inputs
    from omnigent.server.routes.sessions import _persist_external_conversation_item

    pending_inputs.reset_for_tests()
    store = _ConversationStore()
    sid = "64a784c3aa907d1774f44313546947c6"
    conv = store.get_conversation(sid)
    assert conv is not None
    pending_inputs.record(
        sid, [{"type": "input_text", "text": "lost in the reconnect"}], created_by="a@example.com"
    )
    pending_inputs.record(
        sid, [{"type": "input_text", "text": "still here?"}], created_by="a@example.com"
    )
    body = SessionEventInput(
        type="external_conversation_item",
        data={
            "item_type": "message",
            "item_data": {
                "role": "user",
                "content": [{"type": "input_text", "text": "still here?"}],
            },
            "response_id": "resp_still_here",
            "source_id": "claude:still-here:0",
        },
    )

    try:
        item_id = await _persist_external_conversation_item(
            sid,
            conv,
            body,
            store,  # type: ignore[arg-type]
        )

        assert [item.type for item in store.appended_items] == ["message", "error", "message"]
        lost_user, lost_error, matched_user = store.appended_items
        assert lost_user.data.content == [{"type": "input_text", "text": "lost in the reconnect"}]
        assert lost_user.created_by == "a@example.com"
        assert lost_error.data.code == "native_prompt_not_recorded"
        assert lost_error.data.message.startswith("Claude never recorded this message")
        assert matched_user.data.content == [{"type": "input_text", "text": "still here?"}]
        assert matched_user.created_by == "a@example.com"
        assert item_id == matched_user.id
        assert pending_inputs.snapshot_for(sid) == []
    finally:
        pending_inputs.reset_for_tests()


@pytest.mark.asyncio
async def test_claude_native_mirror_without_text_match_drains_the_oldest_entry() -> None:
    """A mirror whose text the transcript reformatted still drains by position.

    Nothing is skipped and no undelivered pair is written: the oldest entry is
    the message, exactly as before text matching existed.
    """
    from omnigent.runtime import pending_inputs
    from omnigent.server.routes.sessions import _persist_external_conversation_item

    pending_inputs.reset_for_tests()
    store = _ConversationStore()
    sid = "64a784c3aa907d1774f44313546947c6"
    conv = store.get_conversation(sid)
    assert conv is not None
    pending_id = pending_inputs.record(
        sid,
        [{"type": "input_text", "text": "> quoted line\n\nwhat about this?"}],
        created_by="a@example.com",
    )
    body = SessionEventInput(
        type="external_conversation_item",
        data={
            "item_type": "message",
            "item_data": {
                "role": "user",
                "content": [{"type": "input_text", "text": "quoted line -- what about this?"}],
            },
            "response_id": "resp_reformatted",
            "source_id": "claude:reformatted:0",
        },
    )

    try:
        await _persist_external_conversation_item(
            sid,
            conv,
            body,
            store,  # type: ignore[arg-type]
        )

        assert [item.type for item in store.appended_items] == ["message"]
        assert store.appended_items[0].created_by is None
        assert pending_inputs.snapshot_for(sid) == []
        assert pending_id  # the drained entry was the reformatted message itself
    finally:
        pending_inputs.reset_for_tests()


@pytest.mark.asyncio
async def test_claude_native_mirror_without_text_match_never_takes_an_interrupted_entry() -> None:
    """A message typed in the TUI after a cancelled web message is not the cancelled one.

    With no text match the mirror falls back to the oldest entry. A cancelled
    entry is never that guess: the TUI message would inherit its attachment,
    author and client id, and the entry would be reported as settled.
    """
    from omnigent.runtime import pending_inputs
    from omnigent.server.routes.sessions import _persist_external_conversation_item

    pending_inputs.reset_for_tests()
    store = _ConversationStore()
    sid = "64a784c3aa907d1774f44313546947c6"
    conv = store.get_conversation(sid)
    assert conv is not None
    cancelled = pending_inputs.record(
        sid,
        [
            {"type": "input_image", "file_id": "file_shot1", "filename": "shot.png"},
            {"type": "input_text", "text": "the cancelled web message"},
        ],
        created_by="alice@example.com",
        stable_id="ab" * 16,
    )
    pending_inputs.mark_interrupted(sid, [cancelled])
    body = SessionEventInput(
        type="external_conversation_item",
        data={
            "item_type": "message",
            "item_data": {
                "role": "user",
                "content": [{"type": "input_text", "text": "typed in the terminal"}],
            },
            "response_id": "resp_typed",
        },
    )

    try:
        await _persist_external_conversation_item(
            sid,
            conv,
            body,
            store,  # type: ignore[arg-type]
            created_by="bob@example.com",
        )

        assert [item.type for item in store.appended_items] == ["message"]
        typed = store.appended_items[0]
        assert typed.data.content == [{"type": "input_text", "text": "typed in the terminal"}]
        assert typed.created_by == "bob@example.com"
        assert store.persisted_by_stable_id == {}
        # The cancelled entry is untouched: hidden, and left to a later match or the TTL.
        assert pending_inputs.pending_ids(sid) == [cancelled]
        assert pending_inputs.snapshot_for(sid) == []
    finally:
        pending_inputs.reset_for_tests()


@pytest.mark.asyncio
async def test_claude_native_mirror_matches_text_behind_attachment_markers() -> None:
    """Attachment marker lines the executor prepends don't defeat the text match."""
    from omnigent.runtime import pending_inputs
    from omnigent.server.routes.sessions import _persist_external_conversation_item

    pending_inputs.reset_for_tests()
    store = _ConversationStore()
    sid = "64a784c3aa907d1774f44313546947c6"
    conv = store.get_conversation(sid)
    assert conv is not None
    pending_inputs.record(
        sid, [{"type": "input_text", "text": "lost"}], created_by="a@example.com"
    )
    image = {"type": "input_image", "file_id": "file_x", "filename": "shot.png"}
    pending_inputs.record(
        sid, [image, {"type": "input_text", "text": "look at this"}], created_by="a@example.com"
    )
    mirrored_text = "[Attached: /tmp/omnigent/shot.png]\n\nlook at this"
    body = SessionEventInput(
        type="external_conversation_item",
        data={
            "item_type": "message",
            "item_data": {
                "role": "user",
                "content": [{"type": "input_text", "text": mirrored_text}],
            },
            "response_id": "resp_attached",
            "source_id": "claude:attached:0",
        },
    )

    try:
        await _persist_external_conversation_item(
            sid,
            conv,
            body,
            store,  # type: ignore[arg-type]
        )

        assert [item.type for item in store.appended_items] == ["message", "error", "message"]
        lost_user, _lost_error, matched_user = store.appended_items
        assert lost_user.data.content == [{"type": "input_text", "text": "lost"}]
        assert lost_user.data.user_authored is True
        assert image in matched_user.data.content
        assert {"type": "input_text", "text": mirrored_text} in matched_user.data.content
        assert pending_inputs.snapshot_for(sid) == []
    finally:
        pending_inputs.reset_for_tests()


@pytest.mark.asyncio
@pytest.mark.parametrize("with_text", [False, True])
@pytest.mark.parametrize("with_document", [False, True])
async def test_native_image_echo_matches_its_pending_attachments(
    with_text: bool, with_document: bool, monkeypatch: pytest.MonkeyPatch
) -> None:
    from omnigent.runtime import pending_inputs
    from omnigent.server.routes.sessions import _persist_external_conversation_item

    published: list[dict[str, Any]] = []
    monkeypatch.setattr(session_stream, "publish", lambda _sid, event: published.append(event))
    pending_inputs.reset_for_tests()
    store = _ConversationStore()
    sid = "64a784c3aa907d1774f44313546947c6"
    conv = store.get_conversation(sid)
    assert conv is not None
    png = {"type": "input_image", "file_id": "uploaded_png", "filename": "image.png"}
    svg = {"type": "input_image", "file_id": "uploaded_svg", "filename": "diagram.svg"}
    document = {"type": "input_file", "file_id": "uploaded_pdf", "filename": "document.pdf"}
    text = [{"type": "input_text", "text": "check this"}] if with_text else []
    files = [png] if with_text else [png, svg]
    markers = [] if with_text else ["[Attached: /tmp/diagram.svg]"]
    if with_document:
        files.append(document)
        markers.append("[Attached: /tmp/document.pdf]")
    if with_text:
        pending_inputs.record(
            sid,
            ([document] if with_document else []) + text,
            created_by="older@example.test",
        )
    current = pending_inputs.record(sid, [*files, *text], created_by="sender@example.test")
    mirror_text = "\n\n".join([*markers, *(["check this"] if with_text else [])])
    native = {"type": "input_image", "file_id": "native_png"}
    content = [native, {"type": "input_text", "text": mirror_text}]
    body = SessionEventInput(
        type="external_conversation_item",
        data={
            "item_type": "message",
            "item_data": {"role": "user", "content": content},
            "response_id": "resp_native_images",
            "source_id": "claude:native_images:0",
        },
    )
    try:
        await _persist_external_conversation_item(sid, conv, body, store)  # type: ignore[arg-type]
        assert [item.type for item in store.appended_items] == (
            ["message", "error", "message"] if with_text else ["message"]
        )
        saved = store.appended_items[-1]
        assert saved.created_by == "sender@example.test"
        assert [block for block in saved.data.content if block["type"] == "input_image"] == (
            [png] if with_text else [png, svg]
        )
        assert [block for block in saved.data.content if block["type"] == "input_file"] == (
            [document] if with_document else []
        )
        receipts = [
            event["data"] for event in published if event["type"] == "session.input.consumed"
        ]
        assert len(receipts) == (2 if with_text else 1)
        assert receipts[-1]["item_id"] == saved.id
        assert receipts[-1]["cleared_pending_id"] == current
        assert receipts[-1]["data"]["content"] == saved.data.content
        assert pending_inputs.snapshot_for(sid) == []
    finally:
        pending_inputs.reset_for_tests()


@pytest.mark.asyncio
@pytest.mark.parametrize("with_older", [False, True])
@pytest.mark.parametrize("with_text", [False, True])
async def test_an_echo_that_left_its_images_out_matches_by_their_count(
    with_older: bool, with_text: bool, monkeypatch: pytest.MonkeyPatch
) -> None:
    from omnigent.runtime import pending_inputs
    from omnigent.server.routes.sessions import _persist_external_conversation_item

    published: list[dict[str, Any]] = []
    monkeypatch.setattr(session_stream, "publish", lambda _sid, event: published.append(event))
    pending_inputs.reset_for_tests()
    store = _ConversationStore()
    sid = "64a784c3aa907d1774f44313546947c6"
    conv = store.get_conversation(sid)
    assert conv is not None
    text = [{"type": "input_text", "text": "describe"}] if with_text else []
    png = {"type": "input_image", "file_id": "uploaded_png", "filename": "image.png"}
    if with_older:
        document = {"type": "input_file", "file_id": "uploaded_pdf", "filename": "document.pdf"}
        pending_inputs.record(sid, [document, *text], created_by="older@example.test")
    current = pending_inputs.record(sid, [png, *text], created_by="sender@example.test")
    label = "[Image #1] describe" if with_text else "[Image #1]"
    body = SessionEventInput(
        type="external_conversation_item",
        data={
            "item_type": "message",
            "item_data": {"role": "user", "content": [{"type": "input_text", "text": label}]},
            "response_id": "resp_left_out",
            "source_id": "claude:left_out:0",
            "native_image_count": 1,
        },
    )
    try:
        await _persist_external_conversation_item(sid, conv, body, store)  # type: ignore[arg-type]
        assert [item.type for item in store.appended_items] == (
            ["message", "error", "message"] if with_older else ["message"]
        )
        saved = store.appended_items[-1]
        assert saved.created_by == "sender@example.test"
        assert saved.data.content == [png, *text]
        receipts = [
            event["data"] for event in published if event["type"] == "session.input.consumed"
        ]
        assert receipts[-1]["item_id"] == saved.id
        assert receipts[-1]["cleared_pending_id"] == current
        assert pending_inputs.snapshot_for(sid) == []
    finally:
        pending_inputs.reset_for_tests()


@pytest.mark.asyncio
async def test_an_unmatched_echo_keeps_the_labels_of_its_left_out_images() -> None:
    from omnigent.runtime import pending_inputs
    from omnigent.server.routes.sessions import _persist_external_conversation_item

    pending_inputs.reset_for_tests()
    store = _ConversationStore()
    sid = "64a784c3aa907d1774f44313546947c6"
    conv = store.get_conversation(sid)
    assert conv is not None
    content = [{"type": "input_text", "text": "[Image #1] pasted in the terminal"}]
    body = SessionEventInput(
        type="external_conversation_item",
        data={
            "item_type": "message",
            "item_data": {"role": "user", "content": content},
            "response_id": "resp_terminal_paste",
            "source_id": "claude:terminal_paste:0",
            "native_image_count": 1,
        },
    )
    try:
        await _persist_external_conversation_item(sid, conv, body, store)  # type: ignore[arg-type]
        assert [item.data.content for item in store.appended_items] == [content]
    finally:
        pending_inputs.reset_for_tests()


@pytest.mark.asyncio
@pytest.mark.parametrize("harness", ["opencode-native", "codex-native"])
async def test_other_native_harnesses_keep_their_existing_echo_matching(
    harness: str, monkeypatch: pytest.MonkeyPatch
) -> None:
    from omnigent.native.native_coding_agents import native_coding_agent_for_harness
    from omnigent.runtime import pending_inputs
    from omnigent.server.routes.sessions import _persist_external_conversation_item

    native_agent = native_coding_agent_for_harness(harness)
    assert native_agent is not None
    pending_inputs.reset_for_tests()
    store = _ConversationStore()
    sid = "64a784c3aa907d1774f44313546947c6"
    # Resolved through the session's own wrapper label, as the server resolves it.
    store._conversations[sid].labels["omnigent.wrapper"] = native_agent.wrapper_label
    conv = store.get_conversation(sid)
    assert conv is not None
    pending_inputs.record(sid, [{"type": "input_text", "text": "lost"}])
    pending_inputs.record(
        sid,
        [
            {"type": "input_image", "file_id": "png"},
            {"type": "input_file", "file_id": "pdf", "filename": "document.pdf"},
            {"type": "input_text", "text": "check this"},
        ],
        created_by="sender@example.test",
    )
    body = SessionEventInput(
        type="external_conversation_item",
        data={
            "item_type": "message",
            "response_id": "resp_other_native",
            "source_id": f"{harness}:image_file:0",
            "item_data": {
                "role": "user",
                "content": [
                    {"type": "input_image", "file_id": "native_png"},
                    {"type": "input_text", "text": "check this"},
                ],
            },
        },
    )
    try:
        await _persist_external_conversation_item(sid, conv, body, store)  # type: ignore[arg-type]
        assert [item.type for item in store.appended_items] == ["message", "error", "message"]
        assert store.appended_items[-1].created_by == "sender@example.test"
        # The harness echoed its own image, which stands: no queued upload replaces it.
        assert store.appended_items[-1].data.content == [
            {"type": "input_image", "file_id": "native_png"},
            {"type": "input_text", "text": "check this"},
        ]
        assert pending_inputs.snapshot_for(sid) == []
    finally:
        pending_inputs.reset_for_tests()


@pytest.mark.asyncio
async def test_claude_native_retried_mirror_leaves_the_queue_alone() -> None:
    """A forwarder retry of an already-persisted mirror must not drain anything.

    The retried text can match a NEWER identical queued message; draining that
    would skip everything queued in between and mark it undelivered although
    it may still be on its way. The store already holds the item under its
    source-derived id, so the retry returns that id and changes nothing.
    """
    from omnigent.runtime import pending_inputs
    from omnigent.server.routes.sessions import _persist_external_conversation_item

    pending_inputs.reset_for_tests()
    store = _ConversationStore()
    sid = "64a784c3aa907d1774f44313546947c6"
    conv = store.get_conversation(sid)
    assert conv is not None
    body = SessionEventInput(
        type="external_conversation_item",
        data={
            "item_type": "message",
            "item_data": {"role": "user", "content": [{"type": "input_text", "text": "yes"}]},
            "response_id": "resp_yes",
            "source_id": "claude:yes:0",
        },
    )

    try:
        first_id = await _persist_external_conversation_item(
            sid,
            conv,
            body,
            store,  # type: ignore[arg-type]
        )
        assert [item.type for item in store.appended_items] == ["message"]
        # Meanwhile the person queues a message still on its way, then "yes" again.
        in_flight = pending_inputs.record(sid, [{"type": "input_text", "text": "continue"}])
        again = pending_inputs.record(sid, [{"type": "input_text", "text": "yes"}])

        retried_id = await _persist_external_conversation_item(
            sid,
            conv,
            body,
            store,  # type: ignore[arg-type]
        )

        assert retried_id == first_id
        assert [item.type for item in store.appended_items] == ["message"]
        assert [entry["pending_id"] for entry in pending_inputs.snapshot_for(sid)] == [
            in_flight,
            again,
        ]
    finally:
        pending_inputs.reset_for_tests()


@pytest.mark.asyncio
@pytest.mark.parametrize("prior_state", ["plain", "uncertain", "interrupted"])
async def test_claude_native_mirrored_slash_command_drains_its_queued_entry(
    prior_state: str,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A web-typed command mirrored as a slash_command clears its own queued entry.

    Without this the entry outlives the executed command and the next ordinary
    message would skip it, persisting a false "not delivered" error for a
    command Claude ran. Older entries are left in place, and the receipt names
    the command's entry so clients drop that bubble, not their oldest.
    """
    from omnigent.runtime import pending_inputs
    from omnigent.server.routes.sessions import _persist_external_conversation_item

    published: list[dict[str, Any]] = []
    monkeypatch.setattr(session_stream, "publish", lambda _sid, event: published.append(event))
    pending_inputs.reset_for_tests()
    store = _ConversationStore()
    sid = "64a784c3aa907d1774f44313546947c6"
    conv = store.get_conversation(sid)
    assert conv is not None
    older = pending_inputs.record(sid, [{"type": "input_text", "text": "still on its way"}])
    if prior_state == "uncertain":
        pending_inputs.mark_uncertain(sid)
    elif prior_state == "interrupted":
        pending_inputs.mark_interrupted(sid, [older])
    command = pending_inputs.record(sid, [{"type": "input_text", "text": "/model sonnet"}])
    body = SessionEventInput(
        type="external_conversation_item",
        data={
            "item_type": "slash_command",
            "item_data": {
                "agent": "claude-native-ui",
                "kind": "command",
                "name": "model",
                "arguments": "sonnet",
            },
            "response_id": "resp_model",
            "source_id": "claude:model:0",
        },
    )

    try:
        await _persist_external_conversation_item(
            sid,
            conv,
            body,
            store,  # type: ignore[arg-type]
        )

        assert [item.type for item in store.appended_items] == ["slash_command"]
        assert [event["cleared_pending_id"] for event in published] == [command]
        assert pending_inputs.pending_ids(sid) == [older]
        assert [entry["pending_id"] for entry in pending_inputs.snapshot_for(sid)] == (
            [] if prior_state == "interrupted" else [older]
        )
        delayed = pending_inputs.resolve_matching_text(sid, "still on its way")
        assert delayed.matched is not None and delayed.matched.pending_id == older
        assert delayed.matched.interrupted == (prior_state == "interrupted")
    finally:
        pending_inputs.reset_for_tests()


@pytest.mark.asyncio
async def test_claude_native_overlapping_retries_persist_nothing_extra() -> None:
    """Two overlapping posts of one mirror persist it once and skip nothing.

    The store probe alone cannot catch a retry that arrives while the first
    append is still in flight. The per-conversation lock makes probe, drain and
    append one critical section, so the retry observes the first commit and
    returns its id even though messages were queued in between — none of which
    may be marked undelivered.
    """
    from omnigent.runtime import pending_inputs
    from omnigent.server.routes.sessions import _persist_external_conversation_item

    pending_inputs.reset_for_tests()
    store = _BlockingStore()
    sid = "64a784c3aa907d1774f44313546947c6"
    conv = store.get_conversation(sid)
    assert conv is not None
    body = SessionEventInput(
        type="external_conversation_item",
        data={
            "item_type": "message",
            "item_data": {"role": "user", "content": [{"type": "input_text", "text": "yes"}]},
            "response_id": "resp_yes",
            "source_id": "claude:yes:0",
        },
    )

    async def persist() -> str:
        return await _persist_external_conversation_item(
            sid,
            conv,
            body,
            store,  # type: ignore[arg-type]
        )

    try:
        first = asyncio.create_task(persist())
        await asyncio.to_thread(store.first_append_started.wait, 5)
        # While the first append is in flight the person queues a message that
        # is still on its way, then "yes" again — and the forwarder retries.
        in_flight = pending_inputs.record(sid, [{"type": "input_text", "text": "continue"}])
        again = pending_inputs.record(sid, [{"type": "input_text", "text": "yes"}])
        second = asyncio.create_task(persist())
        await asyncio.sleep(0.05)
        assert not second.done(), "the retry must wait for the first attempt"
        store.release_first_append.set()

        first_id = await first
        second_id = await second

        assert second_id == first_id
        assert store.append_count == 1
        assert [item.type for item in store.appended_items] == ["message"]
        assert [entry["pending_id"] for entry in pending_inputs.snapshot_for(sid)] == [
            in_flight,
            again,
        ]
    finally:
        store.release_first_append.set()
        pending_inputs.reset_for_tests()


class _BlockingStore(_ConversationStore):
    """Store whose first append parks until the test releases it, then optionally raises."""

    def __init__(self, *, fail_first_append: bool = False) -> None:
        super().__init__()
        self.fail_first_append = fail_first_append
        self.first_append_started = threading.Event()
        self.release_first_append = threading.Event()
        self.append_count = 0

    def append(
        self,
        conversation_id: str,
        items: list[Any],
        *,
        delivery_claim: DeliveryClaim | None = None,
    ) -> list[Any]:
        self.append_count += 1
        if self.append_count == 1:
            self.first_append_started.set()
            assert self.release_first_append.wait(timeout=5)
            if self.fail_first_append:
                raise RuntimeError("database unavailable")
        return super().append(conversation_id, items, delivery_claim=delivery_claim)


class _FailOnceStore(_ConversationStore):
    """Store whose first append raises; later appends behave normally."""

    def __init__(self) -> None:
        super().__init__()
        self.failures_left = 1

    def append(
        self,
        conversation_id: str,
        items: list[Any],
        *,
        delivery_claim: DeliveryClaim | None = None,
    ) -> list[Any]:
        if self.failures_left:
            self.failures_left -= 1
            raise RuntimeError("database unavailable")
        return super().append(conversation_id, items, delivery_claim=delivery_claim)


@pytest.mark.asyncio
async def test_claude_native_failed_append_restores_the_queue_for_the_retry(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A mirror whose append fails leaves the queue as it was, so the retry lands right.

    Text matching removes the matched entry and the skipped older ones before
    the append. If the append raises, they must go back in their original
    order; otherwise the retry matches nothing, drains whatever is oldest, and
    the lost message's undelivered pair is never written.
    """
    from omnigent.runtime import pending_inputs
    from omnigent.server.routes.sessions import _persist_external_conversation_item

    published: list[tuple[str, dict[str, Any]]] = []
    monkeypatch.setattr(
        session_stream,
        "publish",
        lambda conversation_id, event: published.append((conversation_id, event)),
    )
    pending_inputs.reset_for_tests()
    store = _FailOnceStore()
    sid = "64a784c3aa907d1774f44313546947c6"
    conv = store.get_conversation(sid)
    assert conv is not None
    lost = pending_inputs.record(sid, [{"type": "input_text", "text": "lost in the reconnect"}])
    matched = pending_inputs.record(sid, [{"type": "input_text", "text": "still here?"}])
    body = SessionEventInput(
        type="external_conversation_item",
        data={
            "item_type": "message",
            "item_data": {
                "role": "user",
                "content": [{"type": "input_text", "text": "still here?"}],
            },
            "response_id": "resp_still_here",
            "source_id": "claude:still-here:0",
        },
    )

    try:
        with pytest.raises(RuntimeError, match="database unavailable"):
            await _persist_external_conversation_item(
                sid,
                conv,
                body,
                store,  # type: ignore[arg-type]
            )
        assert store.appended_items == []
        assert [entry["pending_id"] for entry in pending_inputs.snapshot_for(sid)] == [
            lost,
            matched,
        ]

        # The forwarder retries the same mirror once the store is back.
        item_id = await _persist_external_conversation_item(
            sid,
            conv,
            body,
            store,  # type: ignore[arg-type]
        )

        assert [item.type for item in store.appended_items] == ["message", "error", "message"]
        assert item_id == store.appended_items[-1].id
        assert pending_inputs.snapshot_for(sid) == []
        receipts = [
            event["data"]["cleared_pending_id"]
            for _conversation_id, event in published
            if event.get("type") == "session.input.consumed"
        ]
        assert receipts == [lost, matched]
    finally:
        pending_inputs.reset_for_tests()


@pytest.mark.asyncio
async def test_kiro_prompt_with_literal_attachment_text_matches_its_entry() -> None:
    """A marker-like phrase the person typed is not stripped, so Kiro's exact match holds."""
    from omnigent.runtime import pending_inputs
    from omnigent.server.routes.sessions import _persist_external_conversation_item

    pending_inputs.reset_for_tests()
    store = _ConversationStore()
    sid = "823dbd1aab969b5a813fac59bb977a77"
    conv = store.get_conversation(sid)
    assert conv is not None
    text = "explain [Attached: example]"
    pending_inputs.record(sid, [{"type": "input_text", "text": text}], created_by="a@example.com")
    body = SessionEventInput(
        type="external_conversation_item",
        data={
            "item_type": "message",
            "item_data": {"role": "user", "content": [{"type": "input_text", "text": text}]},
            "response_id": "kiro:prompt-literal",
            "source_id": "kiro:prompt-literal:0",
        },
    )

    try:
        await _persist_external_conversation_item(
            sid,
            conv,
            body,
            store,  # type: ignore[arg-type]
        )

        assert [item.type for item in store.appended_items] == ["message"]
        assert store.appended_items[0].created_by == "a@example.com"
        assert pending_inputs.snapshot_for(sid) == []
    finally:
        pending_inputs.reset_for_tests()


@pytest.mark.asyncio
@pytest.mark.parametrize("expire_during_append", [False, True])
@pytest.mark.parametrize("prior_state", ["plain", "uncertain", "interrupted"])
async def test_claude_native_failed_slash_command_append_restores_its_entry(
    prior_state: str,
    expire_during_append: bool,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A slash-command mirror whose append fails puts its queued entry back, in order."""
    from omnigent.runtime import pending_inputs
    from omnigent.server.routes.sessions import _persist_external_conversation_item

    pending_inputs.reset_for_tests()
    now = [100.0]
    monkeypatch.setattr(pending_inputs, "_now", lambda: now[0])
    store = _BlockingStore(fail_first_append=True)
    sid = "64a784c3aa907d1774f44313546947c6"
    conv = store.get_conversation(sid)
    assert conv is not None
    older = pending_inputs.record(sid, [{"type": "input_text", "text": "still on its way"}])
    if prior_state == "uncertain":
        pending_inputs.mark_uncertain(sid)
    elif prior_state == "interrupted":
        pending_inputs.mark_interrupted(sid, [older])
    command = pending_inputs.record(sid, [{"type": "input_text", "text": "/model sonnet"}])
    body = SessionEventInput(
        type="external_conversation_item",
        data={
            "item_type": "slash_command",
            "item_data": {
                "agent": "claude-native-ui",
                "kind": "command",
                "name": "model",
                "arguments": "sonnet",
            },
            "response_id": "resp_model",
            "source_id": "claude:model:0",
        },
    )

    try:
        persist = asyncio.create_task(
            _persist_external_conversation_item(
                sid,
                conv,
                body,
                store,  # type: ignore[arg-type]
            )
        )
        try:
            assert await asyncio.to_thread(store.first_append_started.wait, 2)
            if expire_during_append:
                now[0] += pending_inputs._TTL_S + 1
                assert pending_inputs.snapshot_for(sid) == []
        finally:
            store.release_first_append.set()
        with pytest.raises(RuntimeError, match="database unavailable"):
            await persist
        assert store.appended_items == []
        assert pending_inputs.pending_ids(sid) == [older, command]
        assert [entry["pending_id"] for entry in pending_inputs.snapshot_for(sid)] == (
            [command] if prior_state == "interrupted" else [older, command]
        )

        await _persist_external_conversation_item(
            sid,
            conv,
            body,
            store,  # type: ignore[arg-type]
        )

        assert [item.type for item in store.appended_items] == ["slash_command"]
        assert pending_inputs.pending_ids(sid) == [older]
        assert [entry["pending_id"] for entry in pending_inputs.snapshot_for(sid)] == (
            [] if prior_state == "interrupted" else [older]
        )
        pending_inputs.record(sid, [{"type": "input_text", "text": "continue"}])
        await _persist_external_conversation_item(
            sid,
            conv,
            SessionEventInput(
                type="external_conversation_item",
                data={
                    "item_type": "message",
                    "item_data": {
                        "role": "user",
                        "content": [{"type": "input_text", "text": "continue"}],
                    },
                    "response_id": "resp_continue",
                    "source_id": "claude:continue:0",
                },
            ),
            store,  # type: ignore[arg-type]
        )
        errors = [item.data.code for item in store.appended_items if item.type == "error"]
        assert errors == (["native_prompt_not_recorded"] if prior_state == "plain" else [])
        assert pending_inputs.snapshot_for(sid) == []
    finally:
        pending_inputs.reset_for_tests()


@pytest.mark.asyncio
async def test_claude_native_failed_append_keeps_held_entries_when_the_queue_refills(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Entries a persist has drained survive a refill of the queue during a failed append.

    Full queue: a lost message A at the head, B behind it, then filler. Mirror B
    (A skipped, B matched). While the append is in flight three new messages
    arrive, then the append fails. Only unheld entries count against the cap,
    so the refill evicts the oldest filler once it overflows, never A or B; the
    retry then persists A as undelivered, matches B, and the receipts name A
    then B.
    """
    from omnigent.runtime import pending_inputs
    from omnigent.server.routes.sessions import _persist_external_conversation_item

    published: list[tuple[str, dict[str, Any]]] = []
    monkeypatch.setattr(
        session_stream,
        "publish",
        lambda conversation_id, event: published.append((conversation_id, event)),
    )
    pending_inputs.reset_for_tests()
    store = _BlockingStore(fail_first_append=True)
    sid = "64a784c3aa907d1774f44313546947c6"
    conv = store.get_conversation(sid)
    assert conv is not None
    cap = pending_inputs._MAX_ENTRIES_PER_CONVERSATION
    lost = pending_inputs.record(sid, [{"type": "input_text", "text": "lost in the reconnect"}])
    matched = pending_inputs.record(sid, [{"type": "input_text", "text": "still here?"}])
    filler = [
        pending_inputs.record(sid, [{"type": "input_text", "text": f"filler {i}"}])
        for i in range(cap - 2)
    ]
    body = SessionEventInput(
        type="external_conversation_item",
        data={
            "item_type": "message",
            "item_data": {
                "role": "user",
                "content": [{"type": "input_text", "text": "still here?"}],
            },
            "response_id": "resp_still_here",
            "source_id": "claude:still-here:0",
        },
    )

    async def persist() -> str:
        return await _persist_external_conversation_item(
            sid,
            conv,
            body,
            store,  # type: ignore[arg-type]
        )

    try:
        first = asyncio.create_task(persist())
        await asyncio.to_thread(store.first_append_started.wait, 5)
        newer = [
            pending_inputs.record(sid, [{"type": "input_text", "text": f"new {i}"}])
            for i in range(3)
        ]
        store.release_first_append.set()
        with pytest.raises(RuntimeError, match="database unavailable"):
            await first

        # The refill evicted the oldest filler entry, not the held ones.
        assert [entry["pending_id"] for entry in pending_inputs.snapshot_for(sid)] == [
            lost,
            matched,
            *filler[1:],
            *newer,
        ]
        assert store.appended_items == []

        item_id = await persist()

        assert [item.type for item in store.appended_items] == ["message", "error", "message"]
        assert item_id == store.appended_items[-1].id
        assert [entry["pending_id"] for entry in pending_inputs.snapshot_for(sid)] == [
            *filler[1:],
            *newer,
        ]
        receipts = [
            event["data"]["cleared_pending_id"]
            for _conversation_id, event in published
            if event.get("type") == "session.input.consumed"
        ]
        assert receipts == [lost, matched]
    finally:
        store.release_first_append.set()
        pending_inputs.reset_for_tests()


@pytest.mark.asyncio
async def test_claude_native_cancelled_mirror_still_settles_its_held_entries(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A request cancelled mid-append still releases its held entries and publishes.

    The persist is shielded from the caller's cancellation: the append thread
    runs to completion, the held entries are released (or unheld on failure),
    and the receipts go out. Without that they would stay held until the TTL
    and a retry, finding the item persisted, would return without ever
    acknowledging them.
    """
    from omnigent.runtime import pending_inputs
    from omnigent.server.routes.sessions import _persist_external_conversation_item

    published: list[tuple[str, dict[str, Any]]] = []
    monkeypatch.setattr(
        session_stream,
        "publish",
        lambda conversation_id, event: published.append((conversation_id, event)),
    )
    pending_inputs.reset_for_tests()
    store = _BlockingStore()
    sid = "64a784c3aa907d1774f44313546947c6"
    conv = store.get_conversation(sid)
    assert conv is not None
    lost = pending_inputs.record(sid, [{"type": "input_text", "text": "lost in the reconnect"}])
    matched = pending_inputs.record(sid, [{"type": "input_text", "text": "still here?"}])
    body = SessionEventInput(
        type="external_conversation_item",
        data={
            "item_type": "message",
            "item_data": {
                "role": "user",
                "content": [{"type": "input_text", "text": "still here?"}],
            },
            "response_id": "resp_still_here",
            "source_id": "claude:still-here:0",
        },
    )

    async def persist() -> str:
        return await _persist_external_conversation_item(
            sid,
            conv,
            body,
            store,  # type: ignore[arg-type]
        )

    try:
        request = asyncio.create_task(persist())
        assert await asyncio.to_thread(store.first_append_started.wait, budget(5))
        request.cancel()
        with pytest.raises(asyncio.CancelledError):
            await request
        # Still in flight: the entries stay held, so nothing else can drain them.
        assert [entry["pending_id"] for entry in pending_inputs.snapshot_for(sid)] == [
            lost,
            matched,
        ]
        assert pending_inputs.resolve_matching_text(sid, "still here?").matched is None

        store.release_first_append.set()
        # Settlement precedes title seeding and publication of the final receipt.
        await poll_until_async(
            lambda: any(
                event.get("type") == "session.input.consumed"
                and event["data"]["cleared_pending_id"] == matched
                for _conversation_id, event in published
            ),
            timeout_s=budget(5),
        )

        assert pending_inputs.snapshot_for(sid) == []
        assert [item.type for item in store.appended_items] == ["message", "error", "message"]
        receipts = [
            event["data"]["cleared_pending_id"]
            for _conversation_id, event in published
            if event.get("type") == "session.input.consumed"
        ]
        assert receipts == [lost, matched]
        # The forwarder's retry is a no-op.
        assert await persist() == store.appended_items[-1].id
        assert len(store.appended_items) == 3
    finally:
        store.release_first_append.set()
        pending_inputs.reset_for_tests()


@pytest.mark.asyncio
async def test_claude_native_attachment_message_is_not_confused_with_a_typed_marker(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """An image message's mirror settles its own entry, not an older typed look-alike.

    Queue a lost plain message ``[Attached: literal] same`` and then an image
    with the text ``same``. The executor pastes the image behind a generated
    marker line, so the mirror reads ``[Attached: <path>]\\n\\nsame``: it must
    match the image message (persisting its image block and naming its entry
    in the receipt) and surface the older lost message as undelivered.
    """
    from omnigent.runtime import pending_inputs
    from omnigent.server.routes.sessions import _persist_external_conversation_item

    published: list[tuple[str, dict[str, Any]]] = []
    monkeypatch.setattr(
        session_stream,
        "publish",
        lambda conversation_id, event: published.append((conversation_id, event)),
    )
    pending_inputs.reset_for_tests()
    store = _ConversationStore()
    sid = "64a784c3aa907d1774f44313546947c6"
    conv = store.get_conversation(sid)
    assert conv is not None
    typed = pending_inputs.record(
        sid, [{"type": "input_text", "text": "[Attached: literal] same"}]
    )
    image = {"type": "input_image", "file_id": "file_x", "filename": "shot.png"}
    with_image = pending_inputs.record(sid, [image, {"type": "input_text", "text": "same"}])
    mirrored_text = "[Attached: /tmp/omnigent/shot.png]\n\nsame"
    body = SessionEventInput(
        type="external_conversation_item",
        data={
            "item_type": "message",
            "item_data": {
                "role": "user",
                "content": [{"type": "input_text", "text": mirrored_text}],
            },
            "response_id": "resp_same",
            "source_id": "claude:same:0",
        },
    )

    try:
        item_id = await _persist_external_conversation_item(
            sid,
            conv,
            body,
            store,  # type: ignore[arg-type]
        )

        assert [item.type for item in store.appended_items] == ["message", "error", "message"]
        lost_user, _lost_error, matched_user = store.appended_items
        assert lost_user.data.content == [
            {"type": "input_text", "text": "[Attached: literal] same"}
        ]
        assert image in matched_user.data.content
        assert item_id == matched_user.id
        assert pending_inputs.snapshot_for(sid) == []
        receipts = [
            event["data"]["cleared_pending_id"]
            for _conversation_id, event in published
            if event.get("type") == "session.input.consumed"
        ]
        assert receipts == [typed, with_image]
    finally:
        pending_inputs.reset_for_tests()


@pytest.mark.asyncio
async def test_claude_native_source_less_mirror_never_marks_older_entries_undelivered() -> None:
    """A mirror with no source id cannot be told from a retry, so it surfaces nothing.

    Forwarders that omit ``source_id`` retry a POST whose response was lost.
    Such a retry may text-match a newer identical queued message; branding the
    entries in between undelivered would be a false failure. Without a
    retry-safe identity the older entries stay queued for their own mirrors.
    """
    from omnigent.runtime import pending_inputs
    from omnigent.server.routes.sessions import _persist_external_conversation_item

    pending_inputs.reset_for_tests()
    store = _ConversationStore()
    sid = "64a784c3aa907d1774f44313546947c6"
    conv = store.get_conversation(sid)
    assert conv is not None

    def mirror(text: str, response_id: str) -> SessionEventInput:
        return SessionEventInput(
            type="external_conversation_item",
            data={
                "item_type": "message",
                "item_data": {"role": "user", "content": [{"type": "input_text", "text": text}]},
                "response_id": response_id,
            },
        )

    try:
        # A's mirror lands, but its response is lost on the way back.
        pending_inputs.record(sid, [{"type": "input_text", "text": "yes"}])
        await _persist_external_conversation_item(sid, conv, mirror("yes", "resp_a"), store)  # type: ignore[arg-type]
        in_flight = pending_inputs.record(sid, [{"type": "input_text", "text": "continue"}])
        again = pending_inputs.record(sid, [{"type": "input_text", "text": "yes"}])

        # The forwarder retries A; the text matches the newer "yes".
        await _persist_external_conversation_item(sid, conv, mirror("yes", "resp_a"), store)  # type: ignore[arg-type]

        assert [item.type for item in store.appended_items] == ["message", "message"]
        assert [entry["pending_id"] for entry in pending_inputs.snapshot_for(sid)] == [in_flight]
        assert again not in [entry["pending_id"] for entry in pending_inputs.snapshot_for(sid)]

        # B's own mirror still finds its entry.
        await _persist_external_conversation_item(
            sid,
            conv,
            mirror("continue", "resp_b"),
            store,  # type: ignore[arg-type]
        )
        assert [item.type for item in store.appended_items] == ["message", "message", "message"]
        assert pending_inputs.snapshot_for(sid) == []
    finally:
        pending_inputs.reset_for_tests()


@pytest.mark.asyncio
async def test_claude_native_append_stays_bounded_after_a_rolled_back_overflow() -> None:
    """A hold, refill, fail cycle cannot make the next append exceed its row bound.

    Hold the whole cap for an append, record another cap's worth while it is
    parked, fail the append (everything unheld: twice the cap queued), then
    mirror the newest message. The drain surfaces at most a cap of skipped
    entries, so the append writes at most ``2 * cap + 1`` rows and the rest
    stays queued for later drains.
    """
    from omnigent.runtime import pending_inputs
    from omnigent.server.routes.sessions import _persist_external_conversation_item

    pending_inputs.reset_for_tests()
    store = _BlockingStore(fail_first_append=True)
    sid = "64a784c3aa907d1774f44313546947c6"
    conv = store.get_conversation(sid)
    assert conv is not None
    cap = pending_inputs._MAX_ENTRIES_PER_CONVERSATION
    first_wave = [
        pending_inputs.record(sid, [{"type": "input_text", "text": f"a{i}"}]) for i in range(cap)
    ]

    def mirror(text: str) -> SessionEventInput:
        return SessionEventInput(
            type="external_conversation_item",
            data={
                "item_type": "message",
                "item_data": {"role": "user", "content": [{"type": "input_text", "text": text}]},
                "response_id": f"resp_{text}",
                "source_id": f"claude:{text}:0",
            },
        )

    try:
        first = asyncio.create_task(
            _persist_external_conversation_item(sid, conv, mirror(f"a{cap - 1}"), store)  # type: ignore[arg-type]
        )
        await asyncio.to_thread(store.first_append_started.wait, 5)
        second_wave = [
            pending_inputs.record(sid, [{"type": "input_text", "text": f"b{i}"}])
            for i in range(cap)
        ]
        store.release_first_append.set()
        with pytest.raises(RuntimeError, match="database unavailable"):
            await first
        assert len(pending_inputs.snapshot_for(sid)) == 2 * cap

        await _persist_external_conversation_item(sid, conv, mirror(f"b{cap - 1}"), store)  # type: ignore[arg-type]

        assert len(store.appended_items) == 2 * cap + 1
        assert [item.type for item in store.appended_items[-3:]] == ["message", "error", "message"]
        assert [entry["pending_id"] for entry in pending_inputs.snapshot_for(sid)] == second_wave[
            :-1
        ]
        assert first_wave[0] not in [
            entry["pending_id"] for entry in pending_inputs.snapshot_for(sid)
        ]
    finally:
        store.release_first_append.set()
        pending_inputs.reset_for_tests()


@pytest.mark.asyncio
async def test_claude_native_reformatted_mirror_never_brands_later_messages_undelivered(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A positional drain leaves no entry that a later match could call undelivered.

    Lost A sits ahead of B. B's mirror comes back reformatted beyond what
    matching normalizes, so it drains A by position and B's own entry stays
    queued although B was delivered. When C's exact mirror jumps over B, B
    must not be persisted a second time as undelivered; it is drained quietly.
    """
    from omnigent.runtime import pending_inputs
    from omnigent.server.routes.sessions import _persist_external_conversation_item

    published: list[tuple[str, dict[str, Any]]] = []
    monkeypatch.setattr(
        session_stream,
        "publish",
        lambda conversation_id, event: published.append((conversation_id, event)),
    )
    pending_inputs.reset_for_tests()
    store = _ConversationStore()
    sid = "64a784c3aa907d1774f44313546947c6"
    conv = store.get_conversation(sid)
    assert conv is not None

    def mirror(text: str, key: str) -> SessionEventInput:
        return SessionEventInput(
            type="external_conversation_item",
            data={
                "item_type": "message",
                "item_data": {"role": "user", "content": [{"type": "input_text", "text": text}]},
                "response_id": f"resp_{key}",
                "source_id": f"claude:{key}:0",
            },
        )

    try:
        lost = pending_inputs.record(
            sid, [{"type": "input_text", "text": "lost in the reconnect"}]
        )
        pending_inputs.record(
            sid, [{"type": "input_text", "text": "> quoted\n\nwhat about this?"}]
        )
        # B is delivered, but its mirror is reformatted: no match, so A drains by position.
        await _persist_external_conversation_item(
            sid,
            conv,
            mirror("quoted -- what about this?", "b"),
            store,  # type: ignore[arg-type]
        )
        assert [item.type for item in store.appended_items] == ["message"]
        assert len(pending_inputs.snapshot_for(sid)) == 1

        third = pending_inputs.record(sid, [{"type": "input_text", "text": "and now?"}])
        await _persist_external_conversation_item(sid, conv, mirror("and now?", "c"), store)  # type: ignore[arg-type]

        assert [item.type for item in store.appended_items] == ["message", "message"]
        assert pending_inputs.snapshot_for(sid) == []
        receipts = [
            event["data"]["cleared_pending_id"]
            for _conversation_id, event in published
            if event.get("type") == "session.input.consumed"
        ]
        assert receipts == [lost, third]
    finally:
        pending_inputs.reset_for_tests()


@pytest.mark.asyncio
@pytest.mark.parametrize("with_context", [False, True])
async def test_native_dispatch_reports_malformed_runner_error_body(
    caplog: pytest.LogCaptureFixture, with_context: bool
) -> None:
    """Opaque framework 500 bodies become explicit ensure errors.

    If the runner/tunnel returns a plain ``Internal Server Error`` body
    instead of the structured native startup error JSON, Omnigent still fast
    fails the message. The transcript should not invent a missing
    native CLI cause or persist the raw HTTP body; it should say the
    runner returned a malformed ensure response.
    """
    from omnigent.server.routes.sessions import _dispatch_session_event_to_runner

    store = _ConversationStore()
    conv = store.get_conversation("64a784c3aa907d1774f44313546947c6")
    assert conv is not None
    response_text = "Internal Server Error"
    if with_context:
        response_text = json.dumps(
            {
                "error": "runner_request_failed",
                "failure_context": {
                    "failure_id": "err_opaque_startup",
                    "failure_source": "runner_request",
                    "exception_type": "RuntimeError",
                    "native_launch_code_origin": "omnigent.runner.native.orchestration.launch:42",
                    "origin": "forged",
                },
            }
        )
    client = _FakeRunnerClient(
        text_responses={
            "/v1/sessions/64a784c3aa907d1774f44313546947c6/resources/terminals": (
                500,
                response_text,
                {"content-type": "text/plain"},
            )
        }
    )
    body = SessionEventInput(
        type="message",
        data={"role": "user", "content": [{"type": "input_text", "text": "retry"}]},
    )

    result = await _dispatch_session_event_to_runner(
        "64a784c3aa907d1774f44313546947c6",
        conv,
        body,
        store,  # type: ignore[arg-type]
        client,  # type: ignore[arg-type]
        agent_name="claude-native-ui",
        file_store=None,
        artifact_store=None,
        created_by=None,
        factory=None,
    )

    assert result.pending_id is None
    errors = [i for i in store.appended_items if i.type == "error"]
    # One durable error proves the failed user message is consumed with
    # a visible banner. Zero would leave the turn silent after refresh;
    # two would duplicate the AP-side fast-fail record.
    assert len(errors) == 1
    assert errors[0].data.code == "native_terminal_ensure_failed"
    assert (
        errors[0].data.message
        == "Native Claude terminal ensure failed with malformed runner response (HTTP 500)."
    )
    [record] = [
        r for r in caplog.records if getattr(r, "event_name", None) == "session_turn_failed"
    ]
    assert record.attributes["origin"] == "native_terminal_boot_failed"
    if with_context:
        assert record.attributes["failure_id"] == "err_opaque_startup"
        assert record.attributes["native_launch_code_origin"].endswith(".launch:42")
    else:
        assert "failure_id" not in record.attributes


@pytest.mark.asyncio
async def test_native_dispatch_transport_error_does_not_fallback_to_forwarding() -> None:
    """Runner transport failure is a definitive AP-side ensure error.

    If Omnigent cannot reach the runner's terminal ensure endpoint, it must
    consume the user message and record an explicit ensure failure. It
    should not fall back to forwarding the message and waiting on the
    old boot grace path, because that reintroduces the slow hang.
    """
    from omnigent.server.routes.sessions import _dispatch_session_event_to_runner

    store = _ConversationStore()
    conv = store.get_conversation("64a784c3aa907d1774f44313546947c6")
    assert conv is not None
    client = _FakeRunnerClient(
        exc=httpx.ConnectError(
            "connection refused",
            request=httpx.Request(
                "POST",
                "/v1/sessions/64a784c3aa907d1774f44313546947c6/resources/terminals",
            ),
        )
    )
    body = SessionEventInput(
        type="message",
        data={"role": "user", "content": [{"type": "input_text", "text": "retry"}]},
    )

    result = await _dispatch_session_event_to_runner(
        "64a784c3aa907d1774f44313546947c6",
        conv,
        body,
        store,  # type: ignore[arg-type]
        client,  # type: ignore[arg-type]
        agent_name="claude-native-ui",
        file_store=None,
        artifact_store=None,
        created_by=None,
        factory=None,
    )

    assert result.pending_id is None
    assert [call[0] for call in client.post_json_calls] == [
        "/v1/sessions/64a784c3aa907d1774f44313546947c6/resources/terminals"
    ]
    assert [i.type for i in store.appended_items] == ["message", "error"]
    errors = [i for i in store.appended_items if i.type == "error"]
    # One error proves the transport failure was surfaced durably. Zero
    # would be silent after refresh; two would mean the fast-fail path
    # duplicated its own banner.
    assert len(errors) == 1
    assert errors[0].data.code == "native_terminal_ensure_failed"
    assert (
        errors[0].data.message
        == "Native Claude terminal ensure request failed. connection refused"
    )


@pytest.mark.asyncio
async def test_native_dispatch_tunnel_close_is_definitive_ensure_error() -> None:
    """A WS-tunnel drop during terminal ensure fails the turn durably.

    WSTunnelTransport raises bare ``ConnectionError`` — not an
    ``httpx.HTTPError`` — when the runner's tunnel closes mid-request
    ("tunnel closed before request completed"). Before this fix the
    exception escaped the ensure probe's ``except httpx.HTTPError``
    clause to the global catch-all, so the web client saw an opaque
    500 ``internal_error`` instead of the durable ensure-failure turn
    error. The dispatch must treat it exactly like an httpx transport
    failure: consume the user message and persist an explicit error.
    """
    from omnigent.server.routes.sessions import _dispatch_session_event_to_runner

    store = _ConversationStore()
    conv = store.get_conversation("64a784c3aa907d1774f44313546947c6")
    assert conv is not None
    client = _FakeRunnerClient(exc=ConnectionError("tunnel closed before request completed"))
    body = SessionEventInput(
        type="message",
        data={"role": "user", "content": [{"type": "input_text", "text": "retry"}]},
    )

    result = await _dispatch_session_event_to_runner(
        "64a784c3aa907d1774f44313546947c6",
        conv,
        body,
        store,  # type: ignore[arg-type]
        client,  # type: ignore[arg-type]
        agent_name="claude-native-ui",
        file_store=None,
        artifact_store=None,
        created_by=None,
        factory=None,
    )

    assert result.pending_id is None
    # message + error proves the fast-fail path consumed the input and
    # recorded a visible failure; an escaped ConnectionError would have
    # raised out of the dispatch instead of returning a result at all.
    assert [i.type for i in store.appended_items] == ["message", "error"]
    errors = [i for i in store.appended_items if i.type == "error"]
    assert len(errors) == 1
    assert errors[0].data.code == "native_terminal_ensure_failed"
    assert (
        errors[0].data.message
        == "Native Claude terminal ensure request failed. tunnel closed before request completed"
    )


class _FailingEnsureRunnerClient(_FakeRunnerClient):
    """Fake runner whose terminal-ensure POSTs fail with a scripted sequence, then succeed."""

    def __init__(self, ensure_path: str, failures: list[Exception]) -> None:
        super().__init__()
        self._ensure_path = ensure_path
        self._failures = list(failures)
        self.drops = 0

    def _make_response(self, method: str, url: str) -> httpx.Response:
        if url == self._ensure_path and self._failures:
            self.drops += 1
            self.calls.append((method, url))
            raise self._failures.pop(0)
        return super()._make_response(method, url)


def _ensure_request(path: str) -> httpx.Request:
    return httpx.Request("POST", f"http://runner{path}")


_TUNNEL_CLOSED = "tunnel closed before request completed"


class _ReconnectWaitRouter:
    """Fake router recording reconnect waits and answering them canned."""

    def __init__(self, *, reconnects: bool) -> None:
        self._reconnects = reconnects
        self.waits: list[tuple[str, float]] = []

    def require_runtime_support(self, conversation: Conversation) -> None:
        """These reconnect fixtures have no registry MCPs."""

    async def wait_for_runner(self, runner_id: str, *, timeout_s: float) -> bool:
        self.waits.append((runner_id, timeout_s))
        return self._reconnects


@pytest.mark.asyncio
@pytest.mark.parametrize("drop_kind", ["tunnel_closed", "runner_offline"])
async def test_native_dispatch_tunnel_drop_retries_ensure_after_runner_reconnects(
    drop_kind: str,
) -> None:
    """A tunnel drop mid-ensure waits for the runner and asks again.

    The runner behind a dropped tunnel is usually alive but stalled; it
    re-registers and the terminal it was creating is still there. Failing
    the message on the drop threw the user's input away while the server
    itself re-ran the ensure on reconnect moments later. Both shapes the
    tunnel transport raises qualify: the bare ``ConnectionError`` of a drop
    under an in-flight request and the ``httpx.ConnectError`` of a runner
    already offline when the request is sent.
    """
    import dataclasses

    from omnigent.runtime import pending_inputs
    from omnigent.server.routes._sessions import orchestration as orchestration_module
    from omnigent.server.routes.sessions import _dispatch_session_event_to_runner

    pending_inputs.reset_for_tests()
    store = _ConversationStore()
    conv = store.get_conversation("64a784c3aa907d1774f44313546947c6")
    assert conv is not None
    conv = dataclasses.replace(conv, runner_id="runner_one")
    terminals_path = "/v1/sessions/64a784c3aa907d1774f44313546947c6/resources/terminals"
    drop: Exception = (
        ConnectionError(_TUNNEL_CLOSED)
        if drop_kind == "tunnel_closed"
        else httpx.ConnectError(
            "runner 'runner_one' is offline", request=_ensure_request(terminals_path)
        )
    )
    client = _FailingEnsureRunnerClient(terminals_path, [drop])
    router = _ReconnectWaitRouter(reconnects=True)
    body = SessionEventInput(
        type="message",
        data={"role": "user", "content": [{"type": "input_text", "text": "retry"}]},
    )

    try:
        result = await _dispatch_session_event_to_runner(
            "64a784c3aa907d1774f44313546947c6",
            conv,
            body,
            store,  # type: ignore[arg-type]
            client,  # type: ignore[arg-type]
            agent_name="claude-native-ui",
            file_store=None,
            artifact_store=None,
            created_by=None,
            runner_router=router,  # type: ignore[arg-type]
            factory=None,
        )

        assert router.waits == [
            ("runner_one", orchestration_module._NATIVE_TERMINAL_ENSURE_RECONNECT_GRACE_S)
        ]
        assert client.drops == 1
        # Two ensure attempts, then the message forwards as usual.
        assert [call for call in client.calls if call[0] == "POST"] == [
            ("POST", terminals_path),
            ("POST", terminals_path),
            ("POST", "/v1/sessions/64a784c3aa907d1774f44313546947c6/events"),
        ]
        assert result.pending_id is not None
        assert [i.type for i in store.appended_items if i.type == "error"] == []
    finally:
        pending_inputs.reset_for_tests()


@pytest.mark.asyncio
async def test_native_dispatch_tunnel_drop_fails_when_runner_stays_gone() -> None:
    """A runner that never re-registers within the grace fails the turn as before."""
    import dataclasses

    from omnigent.server.routes.sessions import _dispatch_session_event_to_runner

    store = _ConversationStore()
    conv = store.get_conversation("64a784c3aa907d1774f44313546947c6")
    assert conv is not None
    conv = dataclasses.replace(conv, runner_id="runner_one")
    terminals_path = "/v1/sessions/64a784c3aa907d1774f44313546947c6/resources/terminals"
    client = _FailingEnsureRunnerClient(terminals_path, [ConnectionError(_TUNNEL_CLOSED)])
    router = _ReconnectWaitRouter(reconnects=False)
    body = SessionEventInput(
        type="message",
        data={"role": "user", "content": [{"type": "input_text", "text": "retry"}]},
    )

    result = await _dispatch_session_event_to_runner(
        "64a784c3aa907d1774f44313546947c6",
        conv,
        body,
        store,  # type: ignore[arg-type]
        client,  # type: ignore[arg-type]
        agent_name="claude-native-ui",
        file_store=None,
        artifact_store=None,
        created_by=None,
        runner_router=router,  # type: ignore[arg-type]
        factory=None,
    )

    assert len(router.waits) == 1
    # No second ensure attempt against a runner that never came back.
    assert [call for call in client.calls if call[0] == "POST"] == [("POST", terminals_path)]
    assert result.pending_id is None
    errors = [i for i in store.appended_items if i.type == "error"]
    assert len(errors) == 1
    assert errors[0].data.code == "native_terminal_ensure_failed"
    assert (
        errors[0].data.message
        == "Native Claude terminal ensure request failed. tunnel closed before request completed"
    )


@pytest.mark.asyncio
async def test_native_dispatch_unrelated_transport_error_fails_without_waiting() -> None:
    """A transport error that is not a tunnel drop keeps the immediate durable failure."""
    import dataclasses

    from omnigent.server.routes.sessions import _dispatch_session_event_to_runner

    store = _ConversationStore()
    conv = store.get_conversation("64a784c3aa907d1774f44313546947c6")
    assert conv is not None
    conv = dataclasses.replace(conv, runner_id="runner_one")
    terminals_path = "/v1/sessions/64a784c3aa907d1774f44313546947c6/resources/terminals"
    client = _FailingEnsureRunnerClient(
        terminals_path,
        [httpx.ReadTimeout("read timed out", request=_ensure_request(terminals_path))],
    )
    router = _ReconnectWaitRouter(reconnects=True)
    body = SessionEventInput(
        type="message",
        data={"role": "user", "content": [{"type": "input_text", "text": "retry"}]},
    )

    result = await _dispatch_session_event_to_runner(
        "64a784c3aa907d1774f44313546947c6",
        conv,
        body,
        store,  # type: ignore[arg-type]
        client,  # type: ignore[arg-type]
        agent_name="claude-native-ui",
        file_store=None,
        artifact_store=None,
        created_by=None,
        runner_router=router,  # type: ignore[arg-type]
        factory=None,
    )

    assert router.waits == []
    assert [call for call in client.calls if call[0] == "POST"] == [("POST", terminals_path)]
    assert result.pending_id is None
    errors = [i for i in store.appended_items if i.type == "error"]
    assert len(errors) == 1
    assert errors[0].data.code == "native_terminal_ensure_failed"
    assert errors[0].data.message == "Native Claude terminal ensure request failed. read timed out"


@pytest.mark.asyncio
async def test_native_dispatch_tunnel_drop_retry_failure_is_durable_after_one_attempt() -> None:
    """A retry that also fails stops there and reports the retry's error."""
    import dataclasses

    from omnigent.server.routes.sessions import _dispatch_session_event_to_runner

    store = _ConversationStore()
    conv = store.get_conversation("64a784c3aa907d1774f44313546947c6")
    assert conv is not None
    conv = dataclasses.replace(conv, runner_id="runner_one")
    terminals_path = "/v1/sessions/64a784c3aa907d1774f44313546947c6/resources/terminals"
    client = _FailingEnsureRunnerClient(
        terminals_path,
        [
            ConnectionError(_TUNNEL_CLOSED),
            httpx.ConnectError(
                "runner 'runner_one' is offline", request=_ensure_request(terminals_path)
            ),
        ],
    )
    router = _ReconnectWaitRouter(reconnects=True)
    body = SessionEventInput(
        type="message",
        data={"role": "user", "content": [{"type": "input_text", "text": "retry"}]},
    )

    result = await _dispatch_session_event_to_runner(
        "64a784c3aa907d1774f44313546947c6",
        conv,
        body,
        store,  # type: ignore[arg-type]
        client,  # type: ignore[arg-type]
        agent_name="claude-native-ui",
        file_store=None,
        artifact_store=None,
        created_by=None,
        runner_router=router,  # type: ignore[arg-type]
        factory=None,
    )

    # One wait, two ensure attempts, no third; the message is not forwarded.
    assert len(router.waits) == 1
    assert [call for call in client.calls if call[0] == "POST"] == [
        ("POST", terminals_path),
        ("POST", terminals_path),
    ]
    assert result.pending_id is None
    errors = [i for i in store.appended_items if i.type == "error"]
    assert len(errors) == 1
    assert errors[0].data.code == "native_terminal_ensure_failed"
    assert (
        errors[0].data.message
        == "Native Claude terminal ensure request failed. runner 'runner_one' is offline"
    )


_RUNNER_UNREACHABLE = "The runner is unreachable. Reconnect the host and retry your message."


@pytest.fixture
def published_stream_events(monkeypatch: pytest.MonkeyPatch) -> list[dict[str, Any]]:
    """Capture what the server publishes to a session's live stream."""
    published: list[dict[str, Any]] = []
    monkeypatch.setattr(
        "omnigent.server.routes.sessions.session_stream.publish",
        lambda _session_id, event: published.append(event),
    )
    return published


def _host_bound_native_conv(store: _ConversationStore) -> Conversation:
    """The canned native session row, bound to a host and to a runner on it."""
    import dataclasses

    conv = store.get_conversation("64a784c3aa907d1774f44313546947c6")
    assert conv is not None
    return dataclasses.replace(conv, runner_id="runner_one", host_id="host_x")


def _tunnel_loss(kind: str, terminals_path: str) -> Exception:
    """A tunnel-loss failure: a drop under the request, or a runner already offline."""
    if kind == "tunnel_closed":
        return ConnectionError(_TUNNEL_CLOSED)
    return httpx.ConnectError(
        "runner 'runner_one' is offline", request=_ensure_request(terminals_path)
    )


async def _send_native_message(
    store: _ConversationStore,
    conv: Conversation,
    client: _FailingEnsureRunnerClient,
    router: _ReconnectWaitRouter,
) -> Any:
    """Send a user message to the native session through the event dispatch."""
    from omnigent.server.routes.sessions import _dispatch_session_event_to_runner

    body = SessionEventInput(
        type="message",
        data={"role": "user", "content": [{"type": "input_text", "text": "retry"}]},
    )
    return await _dispatch_session_event_to_runner(
        conv.id,
        conv,
        body,
        store,  # type: ignore[arg-type]
        client,  # type: ignore[arg-type]
        agent_name="claude-native-ui",
        file_store=None,
        artifact_store=None,
        created_by=None,
        runner_router=router,  # type: ignore[arg-type]
        factory=None,
    )


@pytest.mark.asyncio
@pytest.mark.parametrize("drop_kind", ["tunnel_closed", "runner_offline"])
async def test_native_dispatch_host_bound_tunnel_drop_refuses_send_when_runner_stays_gone(
    drop_kind: str,
    published_stream_events: list[dict[str, Any]],
) -> None:
    """A host-bound send whose runner never re-registers is refused with the input kept.

    The ensure never reached the runner, so nothing shows the terminal failed
    to boot. Recording a failed turn would consume the message and leave the
    session failed after the host returns.
    """
    from omnigent.runtime import pending_inputs
    from omnigent.server.routes._sessions import orchestration as orchestration_module

    pending_inputs.reset_for_tests()
    store = _ConversationStore()
    conv = _host_bound_native_conv(store)
    terminals_path = f"/v1/sessions/{conv.id}/resources/terminals"
    drop = _tunnel_loss(drop_kind, terminals_path)
    client = _FailingEnsureRunnerClient(terminals_path, [drop])
    router = _ReconnectWaitRouter(reconnects=False)

    with pytest.raises(OmnigentError) as exc:
        await _send_native_message(store, conv, client, router)

    assert exc.value.code == ErrorCode.RUNNER_UNAVAILABLE
    assert exc.value.message == _RUNNER_UNREACHABLE
    assert exc.value.__cause__ is drop
    assert router.waits == [
        ("runner_one", orchestration_module._NATIVE_TERMINAL_ENSURE_RECONNECT_GRACE_S)
    ]
    # No second ensure attempt and no message forward.
    assert [call for call in client.calls if call[0] == "POST"] == [("POST", terminals_path)]
    # Nothing consumed: no user or error item, no failed status, no optimistic bubble.
    assert store.appended_items == []
    assert published_stream_events == []
    assert not pending_inputs.has_pending(conv.id)


@pytest.mark.asyncio
async def test_native_dispatch_host_bound_retry_failure_refuses_send_after_one_attempt(
    published_stream_events: list[dict[str, Any]],
) -> None:
    """A repeat ensure that loses the tunnel again stops there and keeps the message."""
    from omnigent.runtime import pending_inputs

    pending_inputs.reset_for_tests()
    store = _ConversationStore()
    conv = _host_bound_native_conv(store)
    terminals_path = f"/v1/sessions/{conv.id}/resources/terminals"
    retry_drop = _tunnel_loss("runner_offline", terminals_path)
    client = _FailingEnsureRunnerClient(
        terminals_path, [_tunnel_loss("tunnel_closed", terminals_path), retry_drop]
    )
    router = _ReconnectWaitRouter(reconnects=True)

    with pytest.raises(OmnigentError) as exc:
        await _send_native_message(store, conv, client, router)

    assert exc.value.code == ErrorCode.RUNNER_UNAVAILABLE
    assert exc.value.message == _RUNNER_UNREACHABLE
    assert exc.value.__cause__ is retry_drop
    # One wait, two ensure attempts, no third; the message is not forwarded.
    assert len(router.waits) == 1
    assert [call for call in client.calls if call[0] == "POST"] == [
        ("POST", terminals_path),
        ("POST", terminals_path),
    ]
    assert store.appended_items == []
    assert published_stream_events == []
    assert not pending_inputs.has_pending(conv.id)


@pytest.mark.asyncio
@pytest.mark.parametrize("drop_kind", ["tunnel_closed", "runner_offline"])
async def test_native_dispatch_host_bound_tunnel_drop_forwards_after_runner_reconnects(
    drop_kind: str,
) -> None:
    """A host-bound send still rides out a short drop: the repeat ensure succeeds."""
    from omnigent.runtime import pending_inputs

    pending_inputs.reset_for_tests()
    store = _ConversationStore()
    conv = _host_bound_native_conv(store)
    terminals_path = f"/v1/sessions/{conv.id}/resources/terminals"
    client = _FailingEnsureRunnerClient(terminals_path, [_tunnel_loss(drop_kind, terminals_path)])
    router = _ReconnectWaitRouter(reconnects=True)

    try:
        result = await _send_native_message(store, conv, client, router)

        assert len(router.waits) == 1
        assert [call for call in client.calls if call[0] == "POST"] == [
            ("POST", terminals_path),
            ("POST", terminals_path),
            ("POST", f"/v1/sessions/{conv.id}/events"),
        ]
        assert result.pending_id is not None
        assert [i for i in store.appended_items if i.type == "error"] == []
    finally:
        pending_inputs.reset_for_tests()


@pytest.mark.asyncio
@pytest.mark.parametrize("drops_first", [False, True], ids=["timeout_first", "timeout_on_repeat"])
@pytest.mark.parametrize("initial_status", ["idle", "running"])
async def test_native_dispatch_host_bound_readiness_timeout_keeps_input(
    drops_first: bool,
    initial_status: str,
    published_stream_events: list[dict[str, Any]],
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A readiness timeout cannot consume input that has not reached the native agent."""
    from omnigent.runtime import pending_inputs
    from omnigent.server.routes import sessions as sessions_module

    store = _ConversationStore()
    conv = _host_bound_native_conv(store)
    monkeypatch.setitem(sessions_module._session_status_cache, conv.id, initial_status)
    terminals_path = f"/v1/sessions/{conv.id}/resources/terminals"
    timeout = httpx.ReadTimeout("read timed out", request=_ensure_request(terminals_path))
    failures: list[Exception] = [timeout]
    if drops_first:
        failures.insert(0, _tunnel_loss("tunnel_closed", terminals_path))
    client = _FailingEnsureRunnerClient(terminals_path, failures)
    router = _ReconnectWaitRouter(reconnects=True)

    with pytest.raises(OmnigentError) as exc:
        await _send_native_message(store, conv, client, router)

    assert exc.value.code == ErrorCode.RUNNER_UNAVAILABLE
    assert exc.value.__cause__ is timeout
    assert "before your message was sent" in exc.value.message
    assert len(router.waits) == int(drops_first)
    ensure_attempts = [("POST", terminals_path)] * len(failures)
    assert [call for call in client.calls if call[0] == "POST"] == ensure_attempts
    assert store.appended_items == []
    assert published_stream_events == []
    assert not pending_inputs.has_pending(conv.id)
    assert sessions_module._session_status_cache[conv.id] == initial_status


@pytest.mark.asyncio
async def test_native_dispatch_host_bound_non_timeout_failure_stays_durable() -> None:
    """A transport failure outside the readiness timeout keeps its existing failure."""
    store = _ConversationStore()
    conv = _host_bound_native_conv(store)
    terminals_path = f"/v1/sessions/{conv.id}/resources/terminals"
    client = _FailingEnsureRunnerClient(
        terminals_path, [httpx.ReadError("read failed", request=_ensure_request(terminals_path))]
    )
    router = _ReconnectWaitRouter(reconnects=True)

    result = await _send_native_message(store, conv, client, router)

    assert router.waits == []
    assert [call for call in client.calls if call[0] == "POST"] == [("POST", terminals_path)]
    assert result.pending_id is None
    assert [item.type for item in store.appended_items] == ["message", "error"]
    assert store.appended_items[1].data.code == "native_terminal_ensure_failed"
    assert store.appended_items[1].data.message == (
        "Native Claude terminal ensure request failed. read failed"
    )


@pytest.mark.asyncio
@pytest.mark.parametrize("missing", ["router", "runner_id"])
async def test_ensure_native_terminal_ready_host_bound_refuses_unwaitable_tunnel_loss(
    missing: str,
) -> None:
    """With no router or runner id to wait on, a host-bound tunnel loss is still refused."""
    import dataclasses

    from omnigent.server.routes.sessions import _ensure_native_terminal_ready

    store = _ConversationStore()
    conv = _host_bound_native_conv(store)
    terminals_path = f"/v1/sessions/{conv.id}/resources/terminals"
    client = _FailingEnsureRunnerClient(
        terminals_path, [_tunnel_loss("tunnel_closed", terminals_path)]
    )
    router = _ReconnectWaitRouter(reconnects=True)
    if missing == "runner_id":
        conv = dataclasses.replace(conv, runner_id=None)

    with pytest.raises(OmnigentError) as exc:
        await _ensure_native_terminal_ready(
            client,  # type: ignore[arg-type]
            conv.id,
            conv,
            runner_router=None if missing == "router" else router,  # type: ignore[arg-type]
        )

    assert exc.value.code == ErrorCode.RUNNER_UNAVAILABLE
    assert router.waits == []
    assert len(client.calls) == 1


@pytest.mark.asyncio
@pytest.mark.parametrize("late_answer", [503, 200])
async def test_ensure_native_terminal_ready_clears_the_model_options_hold(
    monkeypatch: pytest.MonkeyPatch, late_answer: int
) -> None:
    """The pre-send ensure that re-creates a reaped pane lets the picker refill at once."""
    from omnigent.server.routes.sessions import _ensure_native_terminal_ready

    store = _ConversationStore()
    conv = _host_bound_native_conv(store)
    old, old_fetch = await _catalog_fetch_on_the_old_backend(monkeypatch, conv.id, late_answer)
    client = _FailingEnsureRunnerClient(f"/v1/sessions/{conv.id}/resources/terminals", [])

    outcome = await _ensure_native_terminal_ready(
        client,  # type: ignore[arg-type]
        conv.id,
        conv,
        runner_router=_ReconnectWaitRouter(reconnects=True),  # type: ignore[arg-type]
    )

    assert outcome.error is None
    await _assert_the_new_pane_is_asked_at_once(conv.id, old, old_fetch)


@pytest.mark.asyncio
async def test_ensure_native_terminal_ready_retries_over_the_runners_new_tunnel() -> None:
    """Over the real tunnel transport, a mid-request drop waits for re-registration and retries.

    Uses the real ``TunnelRegistry``/``WSTunnelTransport``/``RunnerRouter``:
    deregistering the runner aborts the in-flight ensure with the transport's
    own ``ConnectionError``, and the probe must stay pending until the runner
    registers a new tunnel, then repeat the request over it.
    """
    import dataclasses

    from omnigent.runner.routing import RunnerRouter
    from omnigent.runner.transports.ws_tunnel.frames import (
        HelloFrame,
        ResponseBodyFrame,
        ResponseEndFrame,
        ResponseHeadFrame,
    )
    from omnigent.runner.transports.ws_tunnel.registry import TunnelRegistry
    from omnigent.runner.transports.ws_tunnel.transport import WSTunnelTransport
    from omnigent.server.routes.sessions import _ensure_native_terminal_ready

    class _IdleWS:
        async def send_text(self, data: str) -> None:
            return None

        async def receive_text(self) -> str:
            return await asyncio.Future()

    hello = HelloFrame(
        runner_version="0.1.0", frame_protocol_version=1, harnesses=["claude-native"], envs=[]
    )
    registry = TunnelRegistry()
    registry.register("runner_one", _IdleWS(), hello)
    store = _ConversationStore()
    conv = store.get_conversation("64a784c3aa907d1774f44313546947c6")
    assert conv is not None
    conv = dataclasses.replace(conv, runner_id="runner_one")
    router = RunnerRouter(registry=registry, conversation_store=store)  # type: ignore[arg-type]
    client = httpx.AsyncClient(
        transport=WSTunnelTransport(registry, "runner_one"), base_url="http://runner"
    )

    async def _in_flight_request_id() -> str:
        for _ in range(400):
            session = registry.get("runner_one")
            if session is not None and session.in_flight:
                return next(iter(session.in_flight))
            await asyncio.sleep(0.005)
        raise AssertionError("ensure request never reached the tunnel")

    try:
        task = asyncio.create_task(
            _ensure_native_terminal_ready(client, conv.id, conv, runner_router=router)
        )
        await _in_flight_request_id()
        # The runner's tunnel dies under the in-flight ensure.
        registry.deregister("runner_one")
        await asyncio.sleep(0.02)
        assert not task.done(), "the drop must park the ensure, not fail it"

        # The runner re-registers; the ensure repeats over the new tunnel.
        registry.register("runner_one", _IdleWS(), hello)
        req_id = await _in_flight_request_id()
        registry.route_response_frame(
            "runner_one",
            ResponseHeadFrame(
                id=req_id, status=200, headers=[["content-type", "application/json"]]
            ),
        )
        registry.route_response_frame(
            "runner_one", ResponseBodyFrame(id=req_id, body="{}", encoding="utf-8")
        )
        registry.route_response_frame("runner_one", ResponseEndFrame(id=req_id))

        outcome = await asyncio.wait_for(task, timeout=5.0)
        assert outcome.error is None
    finally:
        await client.aclose()
        await router.aclose()


@pytest.mark.asyncio
async def test_native_dispatch_persists_error_for_each_user_retry() -> None:
    """A fresh user retry gets its own durable terminal error.

    Reconnect spam should dedupe, but a user sending a new message to a
    still-broken native terminal is a new transcript turn. The error
    must be written after that user message so refresh still shows why
    the retry failed.
    """
    from omnigent.server.routes.sessions import _dispatch_session_event_to_runner

    store = _ConversationStore()
    conv = store.get_conversation("64a784c3aa907d1774f44313546947c6")
    assert conv is not None
    client = _FakeRunnerClient(
        responses={
            "/v1/sessions/64a784c3aa907d1774f44313546947c6/resources/terminals": (
                500,
                {
                    "error": {
                        "code": "native_terminal_start_failed",
                        "message": "Native Claude requires the 'claude' CLI on PATH.",
                    }
                },
            )
        }
    )

    for text in ("first retry", "second retry"):
        body = SessionEventInput(
            type="message",
            data={"role": "user", "content": [{"type": "input_text", "text": text}]},
        )
        result = await _dispatch_session_event_to_runner(
            "64a784c3aa907d1774f44313546947c6",
            conv,
            body,
            store,  # type: ignore[arg-type]
            client,  # type: ignore[arg-type]
            agent_name="claude-native-ui",
            file_store=None,
            artifact_store=None,
            created_by=None,
            factory=None,
        )
        assert result.pending_id is None

    messages = [i for i in store.appended_items if i.type == "message"]
    errors = [i for i in store.appended_items if i.type == "error"]
    assert [m.data.content[0]["text"] for m in messages] == ["first retry", "second retry"]
    assert [i.type for i in store.appended_items] == ["message", "error", "message", "error"]
    # Two errors proves dedupe resets after each new user message. One
    # would incorrectly treat a user retry as reconnect spam; three or
    # more would mean one retry wrote duplicate banners.
    assert len(errors) == 2
    assert [call[0] for call in client.post_json_calls] == [
        "/v1/sessions/64a784c3aa907d1774f44313546947c6/resources/terminals",
        "/v1/sessions/64a784c3aa907d1774f44313546947c6/resources/terminals",
    ]
    assert all(
        e.data.message == "Native Claude requires the 'claude' CLI on PATH." for e in errors
    )


@pytest.mark.asyncio
async def test_native_dispatch_records_same_error_after_recovery_boundary() -> None:
    """A retry after intervening activity gets its own error.

    If a native terminal recovers enough to produce assistant output
    and then later hits the same startup failure again, the user's new
    retry should record a new visible error instead of being suppressed
    by the previous failure.
    """
    from omnigent.entities import MessageData, NewConversationItem
    from omnigent.server.routes.sessions import _dispatch_session_event_to_runner

    store = _ConversationStore()
    conv = store.get_conversation("64a784c3aa907d1774f44313546947c6")
    assert conv is not None
    client = _FakeRunnerClient(
        responses={
            "/v1/sessions/64a784c3aa907d1774f44313546947c6/resources/terminals": (
                500,
                {
                    "error": {
                        "code": "native_terminal_start_failed",
                        "message": "Native Claude requires the 'claude' CLI on PATH.",
                    }
                },
            )
        }
    )

    first = SessionEventInput(
        type="message",
        data={"role": "user", "content": [{"type": "input_text", "text": "first retry"}]},
    )
    await _dispatch_session_event_to_runner(
        "64a784c3aa907d1774f44313546947c6",
        conv,
        first,
        store,  # type: ignore[arg-type]
        client,  # type: ignore[arg-type]
        agent_name="claude-native-ui",
        file_store=None,
        artifact_store=None,
        created_by=None,
        factory=None,
    )
    store.append(
        "64a784c3aa907d1774f44313546947c6",
        [
            NewConversationItem(
                type="message",
                response_id="resp_recovered",
                data=MessageData(
                    role="assistant",
                    agent="claude-native-ui",
                    content=[{"type": "output_text", "text": "recovered"}],
                ),
            )
        ],
    )
    second = SessionEventInput(
        type="message",
        data={"role": "user", "content": [{"type": "input_text", "text": "second retry"}]},
    )
    await _dispatch_session_event_to_runner(
        "64a784c3aa907d1774f44313546947c6",
        conv,
        second,
        store,  # type: ignore[arg-type]
        client,  # type: ignore[arg-type]
        agent_name="claude-native-ui",
        file_store=None,
        artifact_store=None,
        created_by=None,
        factory=None,
    )

    errors = [i for i in store.appended_items if i.type == "error"]
    # Two errors proves a later user retry after intervening activity is
    # not suppressed by session-global dedupe. One would hide the second
    # failure; three or more would indicate duplicate persistence.
    assert len(errors) == 2
    assert all(
        e.data.message == "Native Claude requires the 'claude' CLI on PATH." for e in errors
    )


@pytest.mark.asyncio
async def test_relay_skips_malformed_resource_created_from_runner() -> None:
    """A ``session.resource.created`` missing its ``resource`` persists nothing.

    A malformed frame must not poison the relay or persist a partial
    item — the snapshot endpoint stays the source of truth.
    """
    from omnigent.server.routes.sessions import _relay_runner_stream

    store = _ConversationStore()
    client = _FakeStreamingRunnerClient(
        [
            _sse_frame({"type": "session.resource.created"}),
            "data: [DONE]\n\n",
        ]
    )

    await _relay_runner_stream("79b22ebd2309e48fdeb450c65611d51b", client, store)  # type: ignore[arg-type]

    events = [i for i in store.appended_items if i.type == "resource_event"]
    assert events == []


@pytest.mark.asyncio
@pytest.mark.parametrize("terminal_type", ["response.completed", "response.failed"])
@pytest.mark.parametrize("reported_model", ["claude-opus-4-8", "<synthetic>"])
async def test_relay_persists_harness_reported_model(
    terminal_type: str,
    reported_model: str,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """SDK terminal usage records the concrete model on the session snapshot."""
    from omnigent.server.routes.sessions import _relay_runner_stream

    session_id = "79b22ebd2309e48fdeb450c65611d51b"
    published: list[dict[str, Any]] = []
    monkeypatch.setattr(
        "omnigent.server.routes.sessions.session_stream.publish",
        lambda _session_id, event: published.append(event),
    )
    store = _ConversationStore()
    client = _FakeStreamingRunnerClient(
        [
            _sse_frame(
                {
                    "type": terminal_type,
                    "response": {
                        "id": "resp_model",
                        "model": "repro_agent",
                        "usage": {
                            "input_tokens": 0,
                            "output_tokens": 0,
                            "total_tokens": 0,
                            "model": reported_model,
                        },
                    },
                }
            ),
            "data: [DONE]\n\n",
        ]
    )

    await _relay_runner_stream(session_id, client, store)  # type: ignore[arg-type]

    expected = None if reported_model == "<synthetic>" else reported_model
    assert store.get_conversation(session_id).reported_model == expected  # type: ignore[union-attr]
    model_events = [event for event in published if event.get("type") == "session.model"]
    assert model_events == (
        []
        if expected is None
        else [
            {
                "type": "session.model",
                "conversation_id": session_id,
                "model": "claude-opus-4-8",
            }
        ]
    )


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "frame_payload",
    [
        # created: empty-string id / type are malformed — isinstance(str)
        # admits "" but it can't resolve to a real resource.
        {"type": "session.resource.created", "resource": {"id": "", "type": "terminal"}},
        {"type": "session.resource.created", "resource": {"id": "terminal_zsh_s1", "type": ""}},
        # deleted: same for the flat id / type fields.
        {
            "type": "session.resource.deleted",
            "resource_id": "",
            "resource_type": "terminal",
            "session_id": "79b22ebd2309e48fdeb450c65611d51b",
        },
        {
            "type": "session.resource.deleted",
            "resource_id": "terminal_zsh_s1",
            "resource_type": "",
            "session_id": "79b22ebd2309e48fdeb450c65611d51b",
        },
    ],
)
async def test_relay_skips_empty_resource_id_or_type_from_runner(
    frame_payload: dict[str, Any],
) -> None:
    """Empty-string resource id/type frames persist nothing.

    A frame whose id or type is ``""`` is malformed — persisting it
    would leave a ``resource_event`` item the snapshot can't map back
    to a real resource. The relay must drop it (regression guard for
    the ``isinstance(x, str)``-only check that accepted ``""``).
    """
    from omnigent.server.routes.sessions import _relay_runner_stream

    store = _ConversationStore()
    client = _FakeStreamingRunnerClient([_sse_frame(frame_payload), "data: [DONE]\n\n"])

    await _relay_runner_stream("79b22ebd2309e48fdeb450c65611d51b", client, store)  # type: ignore[arg-type]

    events = [i for i in store.appended_items if i.type == "resource_event"]
    assert events == []


@pytest.mark.asyncio
async def test_relay_pairs_function_call_output_with_call_response_id() -> None:
    """
    A ``function_call_output`` persists with its call's ``response_id``.

    When the harness starts a new response before the tool result
    arrives, the relay's ``current_response_id`` has already advanced.
    Without the call_id → response_id tracking, the output gets the
    new id and the web UI can't pair it with the spinner — the tool
    card shows "Waiting for output" forever.
    """
    from omnigent.server.routes.sessions import _relay_runner_stream

    store = _ConversationStore()
    client = _FakeStreamingRunnerClient(
        [
            _sse_frame(
                {
                    "type": "response.in_progress",
                    "response": {"id": "resp_first"},
                }
            ),
            # function_call: the relay records call_id → response_id
            # from the raw event even though parse_item_data fails
            # (serialization alias mismatch for the ``model`` field).
            _sse_frame(
                {
                    "type": "response.output_item.done",
                    "item": {
                        "type": "function_call",
                        "id": "item_fc1",
                        "call_id": "call_abc",
                        "name": "github_write_api_call",
                        "arguments": '{"comment_body": "/merge"}',
                        "status": "completed",
                        "model": "nessie",
                        "response_id": "resp_first",
                    },
                }
            ),
            # New response starts BEFORE tool result arrives.
            _sse_frame(
                {
                    "type": "response.in_progress",
                    "response": {"id": "resp_second"},
                }
            ),
            _sse_frame(
                {
                    "type": "response.output_item.done",
                    "item": {
                        "type": "function_call_output",
                        "id": "item_fco1",
                        "call_id": "call_abc",
                        "output": "Comment posted.",
                        "response_id": "resp_second",
                    },
                }
            ),
            "data: [DONE]\n\n",
        ]
    )

    await _relay_runner_stream("79b22ebd2309e48fdeb450c65611d51b", client, store)  # type: ignore[arg-type]

    outputs = [i for i in store.appended_items if i.type == "function_call_output"]
    # Exactly one output — the single tool result in the stream. Zero
    # would mean the relay dropped it; more than one means a duplicate.
    assert len(outputs) == 1
    # The output must share the CALL's response_id, not the second
    # response's id that current_response_id would have contained.
    assert outputs[0].response_id == "resp_first", (
        f"function_call_output got response_id={outputs[0].response_id!r}; "
        f"expected 'resp_first' (the matching function_call's response_id)"
    )


@pytest.mark.asyncio
async def test_relay_publishes_inflight_frames_and_discards_on_exit() -> None:
    """
    The relay feeds the in-flight index, then discards it on exit.

    Drives the REAL relay with the runner's actual SSE frame shapes —
    ``response.created`` + ``response.output_text.delta`` — and ends the
    stream with NO terminal ``response.*`` (a runner death / Stop /
    tunnel drop mid-turn). Two properties:

    * **Producer:** the relay republishes the lifecycle + text frames
      through ``session_stream.publish`` (captured via a concurrent
      subscriber). Those are exactly what ``record_publish`` accumulates
      into the in-flight index for snapshot replay — so the populate
      path is real, not just asserted in isolation.
    * **Leak fix:** when the relay task exits without a terminal event,
      its ``finally`` calls ``inflight_text.discard`` so the entry is
      gone. Without that discard, a turn ended by Stop / runner death
      would strand the entry forever and replay stale text on the next
      reload (and grow the index unbounded).
    """
    from omnigent.runtime import inflight_text, session_stream
    from omnigent.server.routes.sessions import _relay_runner_stream

    inflight_text.reset_for_tests()
    published: list[dict[str, Any]] = []

    async def _consume() -> None:
        async for event in session_stream.subscribe("79b22ebd2309e48fdeb450c65611d51b"):
            published.append(event)

    try:
        consumer = asyncio.create_task(_consume())
        # One loop turn lets the subscriber register its slot before the
        # relay starts publishing, so nothing is missed.
        await asyncio.sleep(0)

        store = _ConversationStore()
        client = _FakeStreamingRunnerClient(
            [
                _sse_frame(
                    {
                        "type": "response.created",
                        "response": {
                            "id": "resp_mid",
                            "model": "nessie",
                            "status": "queued",
                            "created_at": 1,
                        },
                    }
                ),
                _sse_frame({"type": "response.output_text.delta", "delta": "Planning "}),
                _sse_frame({"type": "response.output_text.delta", "delta": "the work."}),
                # No response.completed / cancelled — the turn is still
                # streaming when the stream ends (runner death / Stop).
                "data: [DONE]\n\n",
            ]
        )

        await _relay_runner_stream("79b22ebd2309e48fdeb450c65611d51b", client, store)  # type: ignore[arg-type]
        session_stream.close("79b22ebd2309e48fdeb450c65611d51b")
        await consumer

        # Producer: the relay published the lifecycle + text frames that
        # feed the in-flight index. Missing either would mean the relay
        # stopped republishing them and the index could never populate.
        published_types = [e.get("type") for e in published]
        assert "response.created" in published_types, published_types
        assert published_types.count("response.output_text.delta") == 2, published_types
        # The turn never completed → no assistant message persisted.
        assert [i for i in store.appended_items if i.type == "message"] == [], (
            "an unfinished turn must not persist an assistant message"
        )
        # Leak fix: the relay's teardown discarded the entry. A non-empty
        # result means the finally discard was dropped and a Stop / runner
        # death would strand stale text (replayed on the next reload).
        assert inflight_text.snapshot_for("79b22ebd2309e48fdeb450c65611d51b") == [], (
            "relay exit must discard the in-flight entry"
        )
    finally:
        inflight_text.reset_for_tests()
        session_stream._subscribers.clear()


@pytest.mark.asyncio
async def test_relay_fences_cancelled_turn_and_resumes_on_next_turn(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A Stop fences the turn: its trailing deltas aren't persisted or forwarded.

    Repro of the stop-mid-stream bug: after the user Stops, the cancelled
    turn's remaining deltas must be DROPPED — not persisted to the transcript
    and not forwarded to the live stream. Dropped deltas never enter the text
    buffer, so the turn's ``response.completed`` (which now lifts the fence
    and is processed normally) flushes nothing for the abandoned tail. The
    follow-up turn persists + forwards normally so it has a real effect.
    """
    from omnigent.runtime import session_stream
    from omnigent.server.routes import sessions as sessions_module
    from omnigent.server.routes.sessions import _relay_runner_stream

    sid = "693c79ed3286f353bfb89489e0f4f643"
    published: list[dict[str, Any]] = []

    def _capture(session_id: str, event: dict[str, Any]) -> None:
        """Record events the relay forwards to the live stream for *sid*."""
        if session_id == sid:
            published.append(event)

    monkeypatch.setattr(session_stream, "publish", _capture)

    store = _ConversationStore()
    client = _FakeStreamingRunnerClient(
        [
            # Cancelled turn's trailing content — the session is already fenced.
            _sse_frame({"type": "response.output_text.delta", "delta": "ABANDONED"}),
            _sse_frame({"type": "response.completed", "response": {"id": "r1", "model": "m"}}),
            # Follow-up turn: running lifts the fence, then a real reply.
            _sse_frame({"type": "session.status", "status": "running"}),
            _sse_frame({"type": "response.output_text.delta", "delta": "REAL REPLY"}),
            _sse_frame({"type": "response.completed", "response": {"id": "r2", "model": "m"}}),
            "data: [DONE]\n\n",
        ]
    )

    # The Stop fenced the session before this relay run (set by the route).
    sessions_module._interrupt_fenced_sessions.add(sid)
    try:
        await _relay_runner_stream(sid, client, store)  # type: ignore[arg-type]
    finally:
        sessions_module._interrupt_fenced_sessions.discard(sid)

    # Exactly one assistant message persisted — the follow-up reply. The
    # cancelled turn's delta+completed were dropped. If 2 (or "ABANDONED"),
    # the fence leaked and the abandoned reply reached the transcript.
    messages = [
        i for i in store.appended_items if i.type == "message" and i.data.role == "assistant"
    ]
    assert len(messages) == 1, f"expected 1 assistant message, got {[m.data for m in messages]}"
    assert messages[0].data.content[0]["text"] == "REAL REPLY"

    # The follow-up turn's running status lifted the fence.
    assert sid not in sessions_module._interrupt_fenced_sessions

    # The cancelled turn's content was never forwarded to the live stream;
    # only the follow-up's reply was.
    published_deltas = [
        e.get("delta") for e in published if e.get("type") == "response.output_text.delta"
    ]
    assert "ABANDONED" not in published_deltas, (
        f"cancelled-turn delta must not be forwarded; got {published_deltas}"
    )
    assert "REAL REPLY" in published_deltas


@pytest.mark.asyncio
@pytest.mark.parametrize("fail_first_append", [False, True])
@pytest.mark.parametrize("with_client_id", [False, True])
async def test_relay_settles_queued_native_message_on_failed_turn(
    monkeypatch: pytest.MonkeyPatch,
    caplog: pytest.LogCaptureFixture,
    fail_first_append: bool,
    with_client_id: bool,
) -> None:
    """A failed native turn commits the queued web message ahead of its error item.

    Native sessions do not persist a web message at POST time; the transcript
    forwarder mirrors it back and drains its queued entry. When the runner
    reports the turn failed, the harness never received the message, so the
    relay commits the queued entry as the user message (sender intact),
    publishes the consumed event that swaps the optimistic bubble, and leaves
    nothing queued for a later mirrored message to drain by mistake.
    """
    from omnigent.runtime import pending_inputs
    from omnigent.server.routes._sessions.orchestration import (
        _settle_undelivered_native_input,
    )
    from omnigent.server.routes.sessions import _relay_runner_stream

    pending_inputs.reset_for_tests()
    sid = "64a784c3aa907d1774f44313546947c6"
    store = _FailOnceStore() if fail_first_append else _ConversationStore()
    content = [{"type": "input_text", "text": "set up the worktree"}]
    stable_id = "7f3a9c1e5b2d4f6a8c0e1d2b3a4f5c6d" if with_client_id else None
    pending_id = pending_inputs.record(
        sid,
        content,
        created_by="alice@example.com",
        stable_id=stable_id,
    )
    original = pending_inputs.delivery_attributes_for(sid, pending_id)
    identity = {
        key: value
        for key, value in original.items()
        if key in {"input_stable_id", "pending_id", "delivery_attempt_id"}
    }
    caplog.set_level(logging.INFO)
    # A second message the runner is still holding for the next turn.
    queued_next = pending_inputs.record(
        sid,
        [{"type": "input_text", "text": "then run the tests"}],
        created_by="alice@example.com",
        stable_id="8a4b0d2f6c3e5a7b9d1f2e3c4b5a6d7e",
    )
    published: list[dict[str, Any]] = []
    real_publish = session_stream.publish

    def _capture(session_id: str, event: dict[str, Any]) -> None:
        published.append(event)
        real_publish(session_id, event)

    monkeypatch.setattr("omnigent.server.routes.sessions.session_stream.publish", _capture)
    client = _ScriptedStreamingRunnerClient(
        [
            _sse_frame(
                {"type": "response.in_progress", "response": {"id": "resp_fail", "model": "codex"}}
            ),
            _sse_frame(
                {
                    "type": "response.failed",
                    # The runner names the message this turn carried.
                    **identity,
                    "response": {
                        "id": "resp_fail",
                        "model": "codex",
                        "error": {
                            "code": "databricks_sign_in_pending",
                            "message": "Codex is waiting for a sign-in in the terminal.",
                            # The harness says the message never reached it.
                            "undelivered": True,
                        },
                    },
                }
            ),
            _sse_frame(
                {
                    "type": "session.status",
                    "status": "failed",
                    "response_id": "resp_fail",
                    "error": {
                        "code": "databricks_sign_in_pending",
                        "message": "Codex is waiting for a sign-in in the terminal.",
                    },
                }
            ),
            "data: [DONE]\n\n",
        ]
    )

    try:
        if fail_first_append:
            await _settle_undelivered_native_input(
                store,  # type: ignore[arg-type]
                sid,
                "resp_fail",
                stable_id,
                pending_id=pending_id,
                delivery_attempt_id=str(original["delivery_attempt_id"]),
            )
            assert store.appended_items == []
            assert [e["pending_id"] for e in pending_inputs.snapshot_for(sid)] == [
                pending_id,
                queued_next,
            ]
            restored = pending_inputs.delivery_attributes_for(sid, pending_id)
            assert restored["delivery_attempt_id"] == original["delivery_attempt_id"]
            assert restored["input_enqueued_at_ms"] == original["input_enqueued_at_ms"]
            assert not any(
                getattr(record, "event_name", None) == "native_input_settled"
                for record in caplog.records
            )
            assert not any(e.get("type") == "session.input.consumed" for e in published)
        await _relay_runner_stream(sid, client, store)  # type: ignore[arg-type]

        if not with_client_id:
            await _settle_undelivered_native_input(
                store,  # type: ignore[arg-type]
                sid,
                "resp_fail",
                None,
                pending_id=pending_id,
                delivery_attempt_id=str(original["delivery_attempt_id"]),
            )

        types = [i.type for i in store.appended_items]
        assert types == ["message", "error"], types
        # The runner's failed edge names its turn; the relay keeps that id so the
        # web folds the edge into the response's own error card.
        failed_edges = [
            e
            for e in published
            if e.get("type") == "session.status" and e.get("status") == "failed"
        ]
        assert [e.get("response_id") for e in failed_edges] == ["resp_fail"]
        message, error = store.appended_items
        assert message.data.user_authored is True
        assert message.data.role == "user"
        assert "".join(b["text"] for b in message.data.content) == "set up the worktree"
        assert message.created_by == "alice@example.com"
        # Both items share the failed turn's id so they group in one bubble.
        assert message.response_id == "resp_fail"
        assert error.response_id == "resp_fail"
        assert error.data.code == "databricks_sign_in_pending"
        # Only the failed turn's own message settled; the next one stays queued.
        assert [e["pending_id"] for e in pending_inputs.snapshot_for(sid)] == [queued_next]
        consumed = [e for e in published if e.get("type") == "session.input.consumed"]
        assert len(consumed) == 1
        assert consumed[0]["data"]["cleared_pending_id"] == pending_id
        assert consumed[0]["data"]["created_by"] == "alice@example.com"
        [record] = [
            record
            for record in caplog.records
            if getattr(record, "event_name", None) == "native_input_settled"
        ]
        attrs = record.attributes
        assert attrs["outcome"] == "reported_undelivered"
        assert attrs["pending_id"] == pending_id
        assert attrs.get("input_stable_id") == stable_id
        assert attrs["delivery_attempt_id"] == original["delivery_attempt_id"]
        assert attrs["input_enqueued_at_ms"] == original["input_enqueued_at_ms"]
        assert attrs["item_id"] == consumed[0]["data"]["item_id"]
        assert attrs["response_id"] == message.response_id == "resp_fail"
        assert attrs["match_method"] == (
            "input_stable_id" if with_client_id else "pending_id_and_delivery_attempt_id"
        )
        assert attrs["cause_class"] == "rejected_before_handoff"
        assert attrs["reason_code"] == "databricks_sign_in_pending"
        assert attrs["lifecycle_response_id"] == "resp_fail"
    finally:
        pending_inputs.reset_for_tests()


@pytest.mark.asyncio
@pytest.mark.parametrize("server_copy_expired", [True, False])
@pytest.mark.parametrize("parked_response_id", [None, "resp_" + "c" * 32])
async def test_relay_records_queued_native_messages_reported_after_a_long_prompt_wait(
    monkeypatch: pytest.MonkeyPatch,
    parked_response_id: str | None,
    server_copy_expired: bool,
) -> None:
    """Messages the runner reports as not sent after a long prompt wait stay visible.

    Two web messages are queued behind an unanswered native prompt. When the
    runner's human-wait hold runs out, it reports each message as an
    input-only failure under its own response id, carrying its content, while
    the turn is still parked. Each must become the user message plus its
    not-sent error under that id and be published live. That holds both when
    the server's queued copies outlived their TTL and when they are still
    there. The parked turn, with or without a tracked response, keeps its
    status and response id.
    """
    from omnigent.runner.app import _prompt_wait_expired_failure
    from omnigent.runtime import pending_inputs
    from omnigent.server.routes import sessions as sessions_module
    from omnigent.server.routes.sessions import _relay_runner_stream

    pending_inputs.reset_for_tests()
    clock = {"t": 1000.0}
    monkeypatch.setattr(pending_inputs, "_now", lambda: clock["t"])
    session_id = "64a784c3aa907d1774f44313546947c6"
    texts = ["first follow-up", "second follow-up"]
    bodies = []
    for text, stable_id in zip(
        texts,
        ["7f3a9c1e5b2d4f6a8c0e1d2b3a4f5c6d", "8a4b0d2f6c3e5a7b9d1f2e3c4b5a6d7e"],
        strict=True,
    ):
        content = [{"type": "input_text", "text": text}]
        pending_id = pending_inputs.record(
            session_id, content, created_by="alice@example.com", stable_id=stable_id
        )
        identity = pending_inputs.delivery_attributes_for(session_id, pending_id)
        bodies.append({"type": "message", "content": content, **identity})
    if server_copy_expired:
        clock["t"] += pending_inputs._TTL_S + 1
        assert pending_inputs.snapshot_for(session_id) == []
    failures = [_prompt_wait_expired_failure(body) for body in bodies]
    failure_ids = [failure["response"]["id"] for failure in failures]  # type: ignore[index]

    published: list[dict[str, Any]] = []
    monkeypatch.setattr(
        session_stream, "publish", lambda _session_id, event: published.append(event)
    )
    store = _ConversationStore()
    # No saved startup inputs: the server's only copies were the expired ones.
    store.list_pending_inputs = lambda _conversation_id: []  # type: ignore[attr-defined]
    parked_turn = (
        [
            _sse_frame(
                {
                    "type": "response.in_progress",
                    "response": {"id": parked_response_id, "model": "claude"},
                }
            )
        ]
        if parked_response_id is not None
        else []
    )
    parked_turn_ends = (
        [
            _sse_frame({"type": "response.output_text.delta", "delta": "all done"}),
            _sse_frame(
                {
                    "type": "response.completed",
                    "response": {"id": parked_response_id, "status": "completed"},
                }
            ),
        ]
        if parked_response_id is not None
        else []
    )
    client = _ScriptedStreamingRunnerClient(
        [
            *parked_turn,
            _sse_frame(
                {"type": "session.status", "status": "running", "blocked_on": "permission prompt"}
            ),
            *[_sse_frame(failure) for failure in failures],
            *parked_turn_ends,
            "data: [DONE]\n\n",
        ]
    )

    try:
        await _relay_runner_stream(session_id, client, store)  # type: ignore[arg-type]

        recorded = [
            (item.type, item.response_id)
            for item in store.appended_items
            if item.response_id in failure_ids
        ]
        assert recorded == [
            ("message", failure_ids[0]),
            ("error", failure_ids[0]),
            ("message", failure_ids[1]),
            ("error", failure_ids[1]),
        ]
        messages = [
            item
            for item in store.appended_items
            if item.type == "message" and item.response_id in failure_ids
        ]
        assert ["".join(b["text"] for b in m.data.content) for m in messages] == texts
        assert all(m.data.role == "user" and m.data.user_authored for m in messages)
        assert [m.created_by for m in messages] == [
            None if server_copy_expired else "alice@example.com"
        ] * 2
        assert pending_inputs.snapshot_for(session_id) == []
        errors = [
            item
            for item in store.appended_items
            if item.type == "error" and item.response_id in failure_ids
        ]
        assert [e.data.code for e in errors] == ["native_prompt_wait_expired"] * 2
        # Live clients get both pairs as conversation items, like a skipped native
        # input, never as a response terminal they would apply to the active turn.
        consumed = [event for event in published if event.get("type") == "session.input.consumed"]
        assert [event["data"]["cleared_pending_id"] for event in consumed] == [
            body["pending_id"] for body in bodies
        ]
        assert [
            "".join(block["text"] for block in event["data"]["data"]["content"])
            for event in consumed
        ] == texts
        live_errors = [
            event["item"]
            for event in published
            if event.get("type") == "response.output_item.done"
            and event["item"].get("type") == "error"
        ]
        assert [(item["response_id"], item["code"]) for item in live_errors] == [
            (failure_id, "native_prompt_wait_expired") for failure_id in failure_ids
        ]
        # The parked turn is untouched: no response terminal or status edge from
        # the failures, so no client closes its turn or flips to idle.
        terminals = [
            event
            for event in published
            if event.get("type")
            in {
                "response.completed",
                "response.failed",
                "response.cancelled",
                "response.incomplete",
            }
        ]
        assert [event["response"]["id"] for event in terminals] == (
            [parked_response_id] if parked_response_id is not None else []
        )
        assert [
            event.get("status") for event in published if event.get("type") == "session.status"
        ] == ["running"]
        if parked_response_id is None:
            assert sessions_module._session_status_cache.get(session_id) == "running"
        else:
            # Its own reply still persists under its own response id.
            assert [
                item.response_id
                for item in store.appended_items
                if item.type == "message" and item.data.role == "assistant"
            ] == [parked_response_id]
    finally:
        pending_inputs.reset_for_tests()


def test_undelivered_input_content_is_bounded_and_well_formed(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Runner-sent content is used only as a list of blocks within the event size limit."""
    from omnigent.server.routes._sessions import orchestration

    block = {"type": "input_text", "text": "hi"}
    encoded_bytes = len(json.dumps([block], separators=(",", ":")).encode())
    monkeypatch.setattr(orchestration, "MAX_SESSION_EVENT_REQUEST_BYTES", encoded_bytes)
    assert orchestration._undelivered_input_content({"input_content": [block]}) == [block]
    monkeypatch.setattr(orchestration, "MAX_SESSION_EVENT_REQUEST_BYTES", encoded_bytes - 1)
    assert orchestration._undelivered_input_content({"input_content": [block]}) is None
    for malformed in (None, [], "hi", [block, "hi"], [{"type": "input_text", "text": object()}]):
        assert orchestration._undelivered_input_content({"input_content": malformed}) is None
    # Non-ASCII text counts as UTF-8 bytes, as the request limit does, not escaped.
    wide = [{"type": "input_text", "text": "\u6f22\u5b57" * 4}]
    wide_bytes = len(json.dumps(wide, separators=(",", ":"), ensure_ascii=False).encode())
    assert wide_bytes < len(json.dumps(wide, separators=(",", ":")).encode())
    monkeypatch.setattr(orchestration, "MAX_SESSION_EVENT_REQUEST_BYTES", wide_bytes)
    assert orchestration._undelivered_input_content({"input_content": wide}) == wide
    monkeypatch.setattr(orchestration, "MAX_SESSION_EVENT_REQUEST_BYTES", wide_bytes - 1)
    assert orchestration._undelivered_input_content({"input_content": wide}) is None


@pytest.mark.asyncio
async def test_relay_records_each_contentless_input_only_failure(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Two input-only failures with no recoverable message each keep their own error.

    Neither the server's queued copy nor the runner's content survives, so no
    user message separates them; the errors are keyed by their own response
    ids, not their text, so the second is still stored and shown.
    """
    from omnigent.runner.app import _prompt_wait_expired_failure
    from omnigent.runtime import pending_inputs
    from omnigent.server.routes.sessions import _relay_runner_stream

    pending_inputs.reset_for_tests()
    session_id = "64a784c3aa907d1774f44313546947c6"
    failures = []
    for stable_id in ("7f3a9c1e5b2d4f6a8c0e1d2b3a4f5c6d", "8a4b0d2f6c3e5a7b9d1f2e3c4b5a6d7e"):
        failure = _prompt_wait_expired_failure(
            {"type": "message", "content": [], "input_stable_id": stable_id}
        )
        assert "input_content" not in failure
        failures.append(failure)
    failure_ids = [failure["response"]["id"] for failure in failures]  # type: ignore[index]
    published: list[dict[str, Any]] = []
    monkeypatch.setattr(
        session_stream, "publish", lambda _session_id, event: published.append(event)
    )
    store = _ConversationStore()
    store.list_pending_inputs = lambda _conversation_id: []  # type: ignore[attr-defined]
    client = _ScriptedStreamingRunnerClient(
        [*[_sse_frame(failure) for failure in failures], "data: [DONE]\n\n"]
    )
    try:
        await _relay_runner_stream(session_id, client, store)  # type: ignore[arg-type]

        assert [(item.type, item.response_id) for item in store.appended_items] == [
            ("error", failure_id) for failure_id in failure_ids
        ]
        assert [
            event["item"]["response_id"]
            for event in published
            if event.get("type") == "response.output_item.done"
        ] == failure_ids
    finally:
        pending_inputs.reset_for_tests()


@pytest.mark.asyncio
async def test_turnless_setup_failure_settles_by_stable_id_without_a_second_card(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    from omnigent.runtime import pending_inputs
    from omnigent.server.routes.sessions import _relay_runner_stream

    pending_inputs.reset_for_tests()
    session_id = "64a784c3aa907d1774f44313546947c6"
    stable_id = "7f3a9c1e5b2d4f6a8c0e1d2b3a4f5c6d"
    pending_id = pending_inputs.record(
        session_id,
        [{"type": "input_text", "text": "set up the worktree"}],
        created_by="alice@example.com",
        stable_id=stable_id,
    )
    next_pending = pending_inputs.record(
        session_id,
        [{"type": "input_text", "text": "then run the tests"}],
        stable_id="8a4b0d2f6c3e5a7b9d1f2e3c4b5a6d7e",
    )
    published: list[dict[str, Any]] = []
    monkeypatch.setattr(
        session_stream, "publish", lambda _session_id, event: published.append(event)
    )
    store = _ConversationStore()
    client = _ScriptedStreamingRunnerClient(
        [
            _sse_frame(
                {
                    "type": "response.failed",
                    "input_stable_id": stable_id,
                    "response": {
                        "status": "failed",
                        "error": {
                            "code": "runner_error",
                            "message": "turn setup failed",
                            "undelivered": True,
                        },
                    },
                    "error": {
                        "code": "runner_error",
                        "message": "turn setup failed",
                        "undelivered": True,
                    },
                }
            ),
            _sse_frame(
                {
                    "type": "session.status",
                    "status": "failed",
                    "error": {"code": "runner_error", "message": "turn setup failed"},
                }
            ),
            "data: [DONE]\n\n",
        ]
    )

    try:
        await _relay_runner_stream(session_id, client, store)  # type: ignore[arg-type]

        assert [item.type for item in store.appended_items] == ["message"]
        assert [entry["pending_id"] for entry in pending_inputs.snapshot_for(session_id)] == [
            next_pending
        ]
        consumed = [event for event in published if event.get("type") == "session.input.consumed"]
        assert [event["data"]["cleared_pending_id"] for event in consumed] == [pending_id]
        assert not [event for event in published if event.get("type") == "response.failed"]
        failed = [
            event
            for event in published
            if event.get("type") == "session.status" and event.get("status") == "failed"
        ]
        assert [(event["error"]["code"], event.get("response_id")) for event in failed] == [
            ("runner_error", None)
        ]
    finally:
        pending_inputs.reset_for_tests()


@pytest.mark.asyncio
@pytest.mark.parametrize("undelivered", [True, False])
@pytest.mark.parametrize(
    "identity_kind",
    ["stable", "server", "missing_attempt", "wrong_attempt", "conflicting", "malformed"],
)
async def test_uncoded_executor_failure_settles_only_a_proven_undelivered_input(
    undelivered: bool,
    identity_kind: str,
) -> None:
    """Preserve one real error without a second missing-transcript error on the next turn."""
    from omnigent.inner.executor import ExecutorError, MockExecutor
    from omnigent.runtime import pending_inputs
    from omnigent.runtime.harnesses._executor_adapter import ExecutorAdapter
    from omnigent.runtime.harnesses._scaffold import TurnContext
    from omnigent.server.routes.sessions import (
        _persist_external_conversation_item,
        _relay_runner_stream,
    )
    from omnigent.server.schemas import CreateResponseRequest

    pending_inputs.reset_for_tests()
    sid = "64a784c3aa907d1774f44313546947c6"
    store = _ConversationStore()
    conv = store.get_conversation(sid)
    assert conv is not None
    first_stable_id = "7f3a9c1e5b2d4f6a8c0e1d2b3a4f5c6d" if identity_kind == "stable" else None
    first_content = [{"type": "input_text", "text": "set up the worktree"}]
    next_content = [{"type": "input_text", "text": "then run the tests"}]
    first_pending = pending_inputs.record(
        sid, first_content, created_by="alice@example.com", stable_id=first_stable_id
    )
    next_pending = pending_inputs.record(sid, next_content, created_by="alice@example.com")
    identity = {
        key: value
        for key, value in pending_inputs.delivery_attributes_for(sid, first_pending).items()
        if key in {"input_stable_id", "pending_id", "delivery_attempt_id"}
    }
    if identity_kind == "stable":
        identity = {"input_stable_id": first_stable_id}
    elif identity_kind == "missing_attempt":
        identity.pop("delivery_attempt_id")
    elif identity_kind == "wrong_attempt":
        identity["delivery_attempt_id"] = "f" * 32
    elif identity_kind == "conflicting":
        identity["pending_id"] = next_pending
    elif identity_kind == "malformed":
        identity["input_stable_id"] = "invalid identity"
    # Script only the executor boundary; the real adapter must transport its evidence.
    executor = MockExecutor()
    executor.enqueue_events(
        [ExecutorError(message="Terminal is not ready", undelivered=undelivered)]
    )
    adapter = ExecutorAdapter(executor_factory=lambda: executor)
    ctx = TurnContext(
        response_id="resp_not_ready", event_queue=asyncio.Queue(), cancelled=asyncio.Event()
    )
    try:
        with pytest.raises(RuntimeError) as raised:
            await adapter.run_turn(
                CreateResponseRequest(model="test-agent", input=first_content), ctx
            )
        error = adapter._build_error_detail(raised.value).model_dump(exclude_none=True)
        client = _ScriptedStreamingRunnerClient(
            [
                _sse_frame(
                    {
                        "type": "response.in_progress",
                        "response": {"id": "resp_not_ready", "model": "claude"},
                    }
                ),
                _sse_frame(
                    {
                        "type": "response.failed",
                        **identity,
                        "response": {
                            "id": "resp_not_ready",
                            "model": "claude",
                            "error": error,
                        },
                    }
                ),
                "data: [DONE]\n\n",
            ]
        )
        await _relay_runner_stream(sid, client, store)  # type: ignore[arg-type]
        if not undelivered or identity_kind not in {"stable", "server"}:
            assert [item.type for item in store.appended_items] == ["error"]
            assert [entry["pending_id"] for entry in pending_inputs.snapshot_for(sid)] == [
                first_pending,
                next_pending,
            ]
            return

        assert [item.type for item in store.appended_items] == ["message", "error"]
        first, failure = store.appended_items
        assert first.data.content == first_content
        assert first.created_by == "alice@example.com"
        assert first.response_id == failure.response_id == "resp_not_ready"
        assert failure.data.code == "RuntimeError"
        assert failure.data.message == "inner executor error: Terminal is not ready"
        assert [entry["pending_id"] for entry in pending_inputs.snapshot_for(sid)] == [
            next_pending
        ]

        await _persist_external_conversation_item(
            sid,
            conv,
            SessionEventInput(
                type="external_conversation_item",
                data={
                    "item_type": "message",
                    "item_data": {"role": "user", "content": next_content},
                    "response_id": "resp_next",
                    "source_id": "claude:next-input:0",
                },
            ),
            store,  # type: ignore[arg-type]
        )
        assert [item.type for item in store.appended_items] == ["message", "error", "message"]
        assert store.appended_items[-1].data.content == next_content
        assert pending_inputs.snapshot_for(sid) == []
    finally:
        await adapter.on_shutdown()
        pending_inputs.reset_for_tests()


@pytest.mark.asyncio
@pytest.mark.parametrize("harness", ["claude-native", "antigravity-native"])
async def test_native_refusal_before_delivery_is_not_reclassified_as_missing_by_later_mirror(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, harness: str
) -> None:
    """A pre-delivery refusal must not be reported again as a missing message.

    Claude refuses web ``/login`` before touching the terminal; agy's workspace
    trust menu stops delivery before anything is typed. If that failure is not
    marked undelivered, the input stays pending. The next successful message's
    transcript mirror skips it and persists a second error with code
    ``native_prompt_not_recorded``.
    """
    import omnigent.inner.antigravity_native_executor as antigravity_executor
    from omnigent.harnesses.antigravity_native.bridge import (
        ANTIGRAVITY_NATIVE_REQUEST_SESSION_ID_ENV_VAR,
        AgyMessageNotSentError,
        AntigravityNativeBridgeState,
        write_bridge_state,
    )
    from omnigent.inner.claude_native_executor import ClaudeNativeExecutor
    from omnigent.inner.executor import Executor
    from omnigent.runtime import pending_inputs
    from omnigent.runtime.harnesses._executor_adapter import ExecutorAdapter
    from omnigent.runtime.harnesses._scaffold import TurnContext
    from omnigent.server.routes.sessions import (
        _persist_external_conversation_item,
        _relay_runner_stream,
    )
    from omnigent.server.schemas import CreateResponseRequest

    pending_inputs.reset_for_tests()
    session_id = "64a784c3aa907d1774f44313546947c6"
    store = _ConversationStore()
    conversation = store.get_conversation(session_id)
    assert conversation is not None
    first_stable_id = "1a1a1a1a1a1a1a1a1a1a1a1a1a1a1a1a"
    later_stable_id = "2b2b2b2b2b2b2b2b2b2b2b2b2b2b2b2b"
    executor: Executor
    if harness == "claude-native":
        auth_content = [{"type": "input_text", "text": "/login"}]
        executor = ClaudeNativeExecutor(tmp_path)
    else:
        auth_content = [{"type": "input_text", "text": "set up the worktree"}]

        def _trust_menu_up(_bridge_dir: Path, *, content: str) -> None:
            raise AgyMessageNotSentError(f"agy is asking whether to trust /work/repo: {content}")

        write_bridge_state(
            tmp_path, AntigravityNativeBridgeState(session_id=session_id, conversation_id="c1")
        )
        monkeypatch.delenv(ANTIGRAVITY_NATIVE_REQUEST_SESSION_ID_ENV_VAR, raising=False)
        monkeypatch.setattr(antigravity_executor, "inject_user_message_via_tui", _trust_menu_up)
        executor = antigravity_executor.AntigravityNativeExecutor(bridge_dir=tmp_path)
    later_content = [{"type": "input_text", "text": "continue after login"}]
    first_pending = pending_inputs.record(
        session_id,
        auth_content,
        created_by="alice@example.com",
        stable_id=first_stable_id,
    )
    adapter = ExecutorAdapter(executor_factory=lambda: executor)
    context = TurnContext(
        response_id="resp_login_refused",
        event_queue=asyncio.Queue(),
        cancelled=asyncio.Event(),
    )
    try:
        with pytest.raises(RuntimeError) as raised:
            await adapter.run_turn(
                CreateResponseRequest(model="claude", input=auth_content),
                context,
            )
        refusal = adapter._build_error_detail(raised.value).model_dump(exclude_none=True)
        failed_turn = _ScriptedStreamingRunnerClient(
            [
                _sse_frame(
                    {
                        "type": "response.in_progress",
                        "response": {"id": "resp_login_refused", "model": "claude"},
                    }
                ),
                _sse_frame(
                    {
                        "type": "response.failed",
                        "input_stable_id": first_stable_id,
                        "response": {
                            "id": "resp_login_refused",
                            "model": "claude",
                            "error": refusal,
                        },
                    }
                ),
                "data: [DONE]\n\n",
            ]
        )
        await _relay_runner_stream(session_id, failed_turn, store)  # type: ignore[arg-type]

        later_pending = pending_inputs.record(
            session_id,
            later_content,
            created_by="alice@example.com",
            stable_id=later_stable_id,
        )
        await _persist_external_conversation_item(
            session_id,
            conversation,
            SessionEventInput(
                type="external_conversation_item",
                data={
                    "item_type": "message",
                    "item_data": {"role": "user", "content": later_content},
                    "response_id": "native_later_turn",
                    "source_id": "claude:later:0",
                },
            ),
            store,  # type: ignore[arg-type]
        )

        missing_errors = [
            (item.data.code, item.data.message)
            for item in store.appended_items
            if item.type == "error" and item.data.code == "native_prompt_not_recorded"
        ]
        assert missing_errors == [], (
            "generated 'Web message missing from native transcript': the refused input "
            f"{first_pending} stayed pending and was reported missing when the later mirror "
            f"settled {later_pending}; persisted={missing_errors}"
        )
        assert refusal.get("undelivered") is True
        assert [entry["pending_id"] for entry in pending_inputs.snapshot_for(session_id)] == []
        assert later_pending not in pending_inputs.pending_ids(session_id)
    finally:
        await adapter.on_shutdown()
        pending_inputs.reset_for_tests()


@pytest.mark.asyncio
async def test_relay_leaves_the_queue_alone_when_the_harness_may_have_the_message(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """
    A failure the harness does not mark undelivered settles nothing, even with the id.

    Codex can accept a turn and fail before its mirror arrives. The stamped id
    says which message the turn carried, not that it never got through; if the
    relay settled it, the late mirror would drain the next queued entry and
    give this message that entry's identity and attachments. So the message
    stays queued for its own mirror, and the entry behind it is untouched.
    """
    from omnigent.runtime import pending_inputs
    from omnigent.server.routes.sessions import _relay_runner_stream

    pending_inputs.reset_for_tests()
    sid = "86c9a6e5cc129f3996166535768169e8"
    store = _ConversationStore()
    a_stable = "4d4d4d4d4d4d4d4d4d4d4d4d4d4d4d4d"
    a_pending = pending_inputs.record(
        sid,
        [{"type": "input_text", "text": "A"}],
        created_by="alice@example.com",
        stable_id=a_stable,
    )
    b_pending = pending_inputs.record(
        sid,
        [{"type": "input_text", "text": "B"}],
        created_by="alice@example.com",
        stable_id="5e5e5e5e5e5e5e5e5e5e5e5e5e5e5e5e",
    )
    published: list[dict[str, Any]] = []
    real_publish = session_stream.publish

    def _capture(session_id: str, event: dict[str, Any]) -> None:
        published.append(event)
        real_publish(session_id, event)

    monkeypatch.setattr("omnigent.server.routes.sessions.session_stream.publish", _capture)
    client = _ScriptedStreamingRunnerClient(
        [
            _sse_frame(
                {"type": "response.in_progress", "response": {"id": "resp_a", "model": "codex"}}
            ),
            _sse_frame(
                {
                    "type": "response.failed",
                    "input_stable_id": a_stable,
                    "response": {
                        "id": "resp_a",
                        "model": "codex",
                        "error": {
                            "code": "codex_turn_error",
                            "message": "Codex native executor error: connection reset.",
                        },
                    },
                }
            ),
            "data: [DONE]\n\n",
        ]
    )
    try:
        await _relay_runner_stream(sid, client, store)  # type: ignore[arg-type]
        assert [i.type for i in store.appended_items] == ["error"]
        assert [e["pending_id"] for e in pending_inputs.snapshot_for(sid)] == [
            a_pending,
            b_pending,
        ]
        assert not any(e.get("type") == "session.input.consumed" for e in published)
    finally:
        pending_inputs.reset_for_tests()


@pytest.mark.asyncio
async def test_relay_leaves_later_queued_messages_when_a_delivered_turn_fails(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """
    A turn that fails after its message was mirrored settles nothing.

    Message A reached the harness and was mirrored back (its entry drained);
    B and C are still queued because the runner holds them for later turns.
    When A then fails mid-turn, settling by queue order would commit B under
    A's response and let B's own mirror consume C. Settlement is by the id
    the runner stamps on the failure, so B and C stay queued, in order.
    """
    from omnigent.runtime import pending_inputs
    from omnigent.server.routes.sessions import _relay_runner_stream

    pending_inputs.reset_for_tests()
    sid = "75b895d4bb018e2885055424657058d7"
    store = _ConversationStore()
    a_stable = "1a1a1a1a1a1a1a1a1a1a1a1a1a1a1a1a"
    a_pending = pending_inputs.record(
        sid,
        [{"type": "input_text", "text": "A"}],
        created_by="alice@example.com",
        stable_id=a_stable,
    )
    b_pending = pending_inputs.record(
        sid,
        [{"type": "input_text", "text": "B"}],
        created_by="alice@example.com",
        stable_id="2b2b2b2b2b2b2b2b2b2b2b2b2b2b2b2b",
    )
    c_pending = pending_inputs.record(
        sid,
        [{"type": "input_text", "text": "C"}],
        created_by="alice@example.com",
        stable_id="3c3c3c3c3c3c3c3c3c3c3c3c3c3c3c3c",
    )
    # A's mirror already drained its entry before the turn failed.
    assert pending_inputs.resolve(sid, a_pending) is not None
    published: list[dict[str, Any]] = []
    real_publish = session_stream.publish

    def _capture(session_id: str, event: dict[str, Any]) -> None:
        published.append(event)
        real_publish(session_id, event)

    monkeypatch.setattr("omnigent.server.routes.sessions.session_stream.publish", _capture)
    client = _ScriptedStreamingRunnerClient(
        [
            _sse_frame(
                {"type": "response.in_progress", "response": {"id": "resp_a", "model": "codex"}}
            ),
            _sse_frame(
                {
                    "type": "response.failed",
                    "input_stable_id": a_stable,
                    "response": {
                        "id": "resp_a",
                        "model": "codex",
                        "error": {"code": "codex_turn_error", "message": "Codex crashed."},
                    },
                }
            ),
            "data: [DONE]\n\n",
        ]
    )
    try:
        await _relay_runner_stream(sid, client, store)  # type: ignore[arg-type]
        assert [i.type for i in store.appended_items] == ["error"]
        assert [e["pending_id"] for e in pending_inputs.snapshot_for(sid)] == [
            b_pending,
            c_pending,
        ]
        assert not any(e.get("type") == "session.input.consumed" for e in published)
    finally:
        pending_inputs.reset_for_tests()


@pytest.mark.asyncio
async def test_relay_flushes_partial_text_on_failed_turn_before_error_item() -> None:
    """A failed turn persists its streamed narration, ordered before the error.

    Repro of the lost-narration bug: scaffold text only flushed at tool
    boundaries and on ``response.completed``, so a turn that FAILED dropped
    everything streamed since the last boundary — after reload only the error
    remained. The relay must flush the buffered text on ``response.failed``
    (before the durable error item, matching what the user watched stream),
    and the terminal's publish must clear the in-flight replay entry.
    """
    from omnigent.runtime import inflight_text
    from omnigent.server.routes.sessions import _relay_runner_stream

    inflight_text.reset_for_tests()
    sid = "79b22ebd2309e48fdeb450c65611d51b"
    store = _ConversationStore()
    # In-flight replay snapshots probed at deterministic points: after the
    # deltas (entry populated) and after the failed terminal (entry cleared).
    inflight_after_deltas: list[list[dict[str, Any]]] = []
    inflight_after_failed: list[list[dict[str, Any]]] = []

    client = _ScriptedStreamingRunnerClient(
        [
            _sse_frame(
                {
                    "type": "response.in_progress",
                    "response": {"id": "resp_fail", "model": "nessie"},
                }
            ),
            _sse_frame({"type": "response.output_text.delta", "delta": "Drafting the plan. "}),
            _sse_frame({"type": "response.output_text.delta", "delta": "Now running checks."}),
            lambda: inflight_after_deltas.append(inflight_text.snapshot_for(sid)),
            _sse_frame(
                {
                    "type": "response.failed",
                    "response": {
                        "id": "resp_fail",
                        "model": "nessie",
                        "error": {"code": "llm_error", "message": "LLM exploded"},
                    },
                }
            ),
            lambda: inflight_after_failed.append(inflight_text.snapshot_for(sid)),
            "data: [DONE]\n\n",
        ]
    )

    try:
        await _relay_runner_stream(sid, client, store)  # type: ignore[arg-type]

        # Store order: narration message FIRST, then the error item. Reversed
        # (or missing the message) means the failed-turn flush regressed and
        # reload shows the error without the text the user watched stream.
        types = [i.type for i in store.appended_items]
        assert types == ["message", "error"], types
        message, error = store.appended_items
        assert "".join(b["text"] for b in message.data.content) == (
            "Drafting the plan. Now running checks."
        )
        # Both items share the failed turn's id so they group in one bubble.
        assert message.response_id == "resp_fail"
        assert error.response_id == "resp_fail"
        assert error.data.code == "llm_error"
        assert error.data.message == "LLM exploded"
        # Populated before the terminal: proves the clear below is a real
        # transition, not "the index was never fed".
        assert inflight_after_deltas == [
            [
                {
                    "type": "response.created",
                    "response": {"id": "resp_fail", "model": "nessie"},
                },
                {
                    "type": "response.output_text.delta",
                    "delta": "Drafting the plan. Now running checks.",
                },
            ]
        ], inflight_after_deltas
        # Cleared by the terminal's publish AFTER the flush persisted the
        # text — a non-empty snapshot here would double-render on reconnect.
        assert inflight_after_failed == [[]], inflight_after_failed
    finally:
        inflight_text.reset_for_tests()


@pytest.mark.asyncio
async def test_relay_flushes_final_text_on_fenced_response_completed(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A ``response.completed`` consumed while fenced still persists the answer.

    Repro of the stop-vs-completion race: the user hits Stop just as a
    no-tool turn finishes naturally. The fence used to drop the fenced
    ``response.completed`` (skipping the final flush), losing the ENTIRE
    answer from history even though the live tab rendered it. A fenced
    completed proves the turn was NOT cancelled: it must flush + publish
    normally and lift the fence.
    """
    from omnigent.runtime import inflight_text, session_stream
    from omnigent.server.routes import sessions as sessions_module
    from omnigent.server.routes.sessions import _relay_runner_stream

    inflight_text.reset_for_tests()
    sid = "0324351dd7cff62baefd1172b4d99a31"
    store = _ConversationStore()
    published: list[dict[str, Any]] = []
    real_publish = session_stream.publish

    def _capture_publish(conversation_id: str, event: dict[str, Any]) -> None:
        """Record events for *sid* while keeping the real publish path."""
        if conversation_id == sid:
            published.append(event)
        real_publish(conversation_id, event)

    monkeypatch.setattr(session_stream, "publish", _capture_publish)

    def _install_fence() -> None:
        """Install the stop fence mid-turn, as POST /events does on Stop."""
        sessions_module._interrupt_fenced_sessions.add(sid)

    client = _ScriptedStreamingRunnerClient(
        [
            _sse_frame(
                {"type": "response.in_progress", "response": {"id": "resp_done", "model": "m"}}
            ),
            _sse_frame({"type": "response.output_text.delta", "delta": "The answer is 42."}),
            _install_fence,
            _sse_frame(
                {"type": "response.completed", "response": {"id": "resp_done", "model": "m"}}
            ),
            "data: [DONE]\n\n",
        ]
    )

    try:
        await _relay_runner_stream(sid, client, store)  # type: ignore[arg-type]

        # The full answer persisted despite the fence. Empty means the fenced
        # completed was dropped again and the turn vanishes from history.
        messages = [i for i in store.appended_items if i.type == "message"]
        assert len(messages) == 1, f"expected 1 assistant message, got {store.appended_items}"
        assert "".join(b["text"] for b in messages[0].data.content) == "The answer is 42."
        assert messages[0].response_id == "resp_done"
        # The terminal lifted the fence — without this, every later turn's
        # output would be dropped until the next "running" status.
        assert sid not in sessions_module._interrupt_fenced_sessions
        # The completed event reached the live stream so clients close the
        # turn; absence means the fence still swallows terminal events.
        assert any(e.get("type") == "response.completed" for e in published), published
    finally:
        sessions_module._interrupt_fenced_sessions.discard(sid)
        inflight_text.reset_for_tests()


@pytest.mark.asyncio
async def test_relay_persists_pre_stop_narration_on_fenced_incomplete(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """An interrupted turn keeps its pre-Stop narration; the trailing tail drops.

    The live tab keeps showing the text streamed before the Stop, so reload
    must too: the fenced ``response.incomplete`` (the runtime cancel
    handler's terminal) flushes the buffered pre-Stop text. Deltas that
    arrive AFTER the Stop are still suppressed — they never reach the live
    stream, so persisting them would make reload diverge from what was
    watched.
    """
    from omnigent.runtime import inflight_text, session_stream
    from omnigent.server.routes import sessions as sessions_module
    from omnigent.server.routes.sessions import _relay_runner_stream

    inflight_text.reset_for_tests()
    sid = "b47007d2de93605dd8229a49620b190a"
    store = _ConversationStore()
    published: list[dict[str, Any]] = []
    real_publish = session_stream.publish

    def _capture_publish(conversation_id: str, event: dict[str, Any]) -> None:
        """Record events for *sid* while keeping the real publish path."""
        if conversation_id == sid:
            published.append(event)
        real_publish(conversation_id, event)

    monkeypatch.setattr(session_stream, "publish", _capture_publish)

    def _install_fence() -> None:
        """Install the stop fence mid-turn, as POST /events does on Stop."""
        sessions_module._interrupt_fenced_sessions.add(sid)

    client = _ScriptedStreamingRunnerClient(
        [
            _sse_frame(
                {"type": "response.in_progress", "response": {"id": "resp_int", "model": "m"}}
            ),
            _sse_frame({"type": "response.output_text.delta", "delta": "Partial thought."}),
            _install_fence,
            _sse_frame({"type": "response.output_text.delta", "delta": " DOOMED TAIL"}),
            _sse_frame(
                {"type": "response.incomplete", "response": {"id": "resp_int", "model": "m"}}
            ),
            _sse_frame({"type": "session.status", "status": "idle"}),
            "data: [DONE]\n\n",
        ]
    )

    try:
        await _relay_runner_stream(sid, client, store)  # type: ignore[arg-type]

        # Only the pre-Stop narration persisted. A message containing the
        # tail means fenced deltas leaked into the buffer; no message means
        # the fenced terminal still drops the text the user watched.
        messages = [i for i in store.appended_items if i.type == "message"]
        assert len(messages) == 1, f"expected 1 assistant message, got {store.appended_items}"
        assert "".join(b["text"] for b in messages[0].data.content) == "Partial thought."
        assert messages[0].response_id == "resp_int"
        # The post-Stop delta never reached the live stream.
        published_deltas = [
            e.get("delta") for e in published if e.get("type") == "response.output_text.delta"
        ]
        assert " DOOMED TAIL" not in published_deltas, published_deltas
        # The terminal lifted the fence without waiting for the next turn.
        assert sid not in sessions_module._interrupt_fenced_sessions
    finally:
        sessions_module._interrupt_fenced_sessions.discard(sid)
        inflight_text.reset_for_tests()


@pytest.mark.asyncio
async def test_relay_lets_elicitation_resolved_pass_the_fence(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """``response.elicitation_resolved`` passes the fence and clears the index.

    Repro of the ghost-approval-card leak: on Stop, the runner's parked-ASK
    cleanup publishes ``response.elicitation_resolved`` exactly inside the
    fenced window. The pending-elicitations index decrements ONLY via that
    event, so swallowing it leaks the entry — every later snapshot replays a
    dead approval card and the "Needs input" badge never clears.
    """
    from omnigent.runtime import inflight_text, pending_elicitations, session_stream
    from omnigent.server.routes import sessions as sessions_module
    from omnigent.server.routes.sessions import _relay_runner_stream

    inflight_text.reset_for_tests()
    pending_elicitations.reset_for_tests()
    sid = "9a77e31b1f918849f16318b90d8759a3"
    store = _ConversationStore()
    published: list[dict[str, Any]] = []
    real_publish = session_stream.publish

    def _capture_publish(conversation_id: str, event: dict[str, Any]) -> None:
        """Record events for *sid* while keeping the real publish path."""
        if conversation_id == sid:
            published.append(event)
        real_publish(conversation_id, event)

    monkeypatch.setattr(session_stream, "publish", _capture_publish)

    # Pending count probed between frames: after the request (tracked) and
    # after the fenced resolved (must be drained).
    counts: list[int] = []

    def _record_count_and_install_fence() -> None:
        """Capture the tracked count, then fence the session (Stop pressed)."""
        counts.append(pending_elicitations.count_for(sid))
        sessions_module._interrupt_fenced_sessions.add(sid)

    client = _ScriptedStreamingRunnerClient(
        [
            _sse_frame(
                {
                    "type": "response.elicitation_request",
                    "elicitation_id": "elicit_1",
                    "params": {"message": "Approve push?", "mode": "question"},
                }
            ),
            _record_count_and_install_fence,
            _sse_frame({"type": "response.elicitation_resolved", "elicitation_id": "elicit_1"}),
            lambda: counts.append(pending_elicitations.count_for(sid)),
            "data: [DONE]\n\n",
        ]
    )

    try:
        await _relay_runner_stream(sid, client, store)  # type: ignore[arg-type]

        # [1, 0]: the request was tracked, and the FENCED resolved drained it.
        # A trailing 1 means the fence swallowed the resolved event — the
        # ghost-card leak this change fixes.
        assert counts == [1, 0], counts
        # The resolved event also reached live subscribers so open tabs
        # clear their approval card.
        assert any(e.get("type") == "response.elicitation_resolved" for e in published), published
        # Elicitation bookkeeping is exempt from the fence but must not
        # LIFT it — only a terminal or the next turn's running does.
        assert sid in sessions_module._interrupt_fenced_sessions
    finally:
        sessions_module._interrupt_fenced_sessions.discard(sid)
        pending_elicitations.reset_for_tests()
        inflight_text.reset_for_tests()


@pytest.mark.asyncio
async def test_relay_suppresses_fenced_deltas_until_running_when_no_terminal_arrives(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """With no terminal event, the fence holds until the next turn's running.

    The stop_session hard-kill path can end a turn with NO terminal
    ``response.*`` at all. The fence must keep suppressing the dead turn's
    trailing deltas and lift only on the next turn's ``running`` status, so
    the follow-up turn flows normally.
    """
    from omnigent.runtime import session_stream
    from omnigent.server.routes import sessions as sessions_module
    from omnigent.server.routes.sessions import _relay_runner_stream

    sid = "7e19212006f58af9e334464ad92d69d8"
    published: list[dict[str, Any]] = []

    def _capture(session_id: str, event: dict[str, Any]) -> None:
        """Record events the relay forwards to the live stream for *sid*."""
        if session_id == sid:
            published.append(event)

    monkeypatch.setattr(session_stream, "publish", _capture)

    store = _ConversationStore()
    client = _FakeStreamingRunnerClient(
        [
            # Dead turn's trailing delta — the session is already fenced.
            _sse_frame({"type": "response.output_text.delta", "delta": "GHOST"}),
            # Next turn: running lifts the fence, then a real reply.
            _sse_frame({"type": "session.status", "status": "running"}),
            _sse_frame(
                {"type": "response.in_progress", "response": {"id": "resp_next", "model": "m"}}
            ),
            _sse_frame({"type": "response.output_text.delta", "delta": "REAL"}),
            _sse_frame(
                {"type": "response.completed", "response": {"id": "resp_next", "model": "m"}}
            ),
            "data: [DONE]\n\n",
        ]
    )

    sessions_module._interrupt_fenced_sessions.add(sid)
    try:
        await _relay_runner_stream(sid, client, store)  # type: ignore[arg-type]
    finally:
        sessions_module._interrupt_fenced_sessions.discard(sid)

    # Only the follow-up turn's text persisted; "GHOST" persisting means the
    # kept-buffer change let a fenced delta leak into the transcript.
    messages = [i for i in store.appended_items if i.type == "message"]
    assert len(messages) == 1, f"expected 1 assistant message, got {store.appended_items}"
    assert "".join(b["text"] for b in messages[0].data.content) == "REAL"
    # The dead turn's delta was never forwarded live; the real one was.
    published_deltas = [
        e.get("delta") for e in published if e.get("type") == "response.output_text.delta"
    ]
    assert published_deltas == ["REAL"], published_deltas


@pytest.mark.asyncio
async def test_relay_interleaves_text_segments_with_tool_calls() -> None:
    """
    Scaffold narration persists interleaved with the tool calls it preceded.

    A scaffold turn streams text1 → tool1 → tool2 → text2 → tool3 → text3.
    The relay must persist three SEPARATE assistant messages, each BEFORE
    the tool call that followed it — not one concatenated message after all
    the tools (which renders tools-above-text + run-on text on reload).
    """
    from omnigent.runtime import inflight_text
    from omnigent.server.routes.sessions import _relay_runner_stream

    inflight_text.reset_for_tests()
    store = _ConversationStore()

    def _fc(call_id: str, name: str) -> str:
        return _sse_frame(
            {
                "type": "response.output_item.done",
                "item": {
                    "type": "function_call",
                    "id": f"item_{call_id}",
                    "call_id": call_id,
                    "name": name,
                    "arguments": "{}",
                    "status": "completed",
                    "agent": "nessie",
                },
            }
        )

    def _fco(call_id: str) -> str:
        return _sse_frame(
            {
                "type": "response.output_item.done",
                "item": {
                    "type": "function_call_output",
                    "id": f"out_{call_id}",
                    "call_id": call_id,
                    "output": "ok",
                },
            }
        )

    client = _FakeStreamingRunnerClient(
        [
            _sse_frame(
                {"type": "response.in_progress", "response": {"id": "resp_1", "model": "nessie"}}
            ),
            _sse_frame({"type": "response.output_text.delta", "delta": "I'll dispatch "}),
            _sse_frame({"type": "response.output_text.delta", "delta": "both agents."}),
            _fc("call_1", "sys_session_send"),
            _fco("call_1"),
            _fc("call_2", "sys_session_send"),
            _fco("call_2"),
            _sse_frame({"type": "response.output_text.delta", "delta": "Both are running. "}),
            _sse_frame({"type": "response.output_text.delta", "delta": "Checking inbox."}),
            _fc("call_3", "sys_read_inbox"),
            _fco("call_3"),
            _sse_frame({"type": "response.output_text.delta", "delta": "Here are the jokes."}),
            _sse_frame(
                {"type": "response.completed", "response": {"id": "resp_1", "model": "nessie"}}
            ),
            "data: [DONE]\n\n",
        ]
    )

    try:
        await _relay_runner_stream("79b22ebd2309e48fdeb450c65611d51b", client, store)  # type: ignore[arg-type]

        # Persisted order interleaves narration with its tool calls — the
        # first text lands BEFORE call_1, not pooled after every tool.
        types = [i.type for i in store.appended_items]
        assert types == [
            "message",
            "function_call",
            "function_call_output",
            "function_call",
            "function_call_output",
            "message",
            "function_call",
            "function_call_output",
            "message",
        ], types

        # Three SEPARATE messages, each its own segment — not one run-on.
        msgs = [i for i in store.appended_items if i.type == "message"]
        texts = ["".join(b["text"] for b in m.data.content) for m in msgs]
        assert texts == [
            "I'll dispatch both agents.",
            "Both are running. Checking inbox.",
            "Here are the jokes.",
        ], texts
    finally:
        inflight_text.reset_for_tests()


@pytest.mark.asyncio
async def test_relay_flush_drops_committed_text_from_inflight_replay(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """
    After a text→tool flush, a mid-turn reconnect must NOT replay the
    just-committed narration — it would double-render beside the persisted
    copy. Pins that the relay calls ``inflight_text.reset_text`` at the
    flush: feed a turn that ENDS right after the first flush (no terminal
    event), neutralize the relay's teardown ``discard``, and assert the
    text both committed AND no longer replays. Without the reset call this
    fails (the in-flight buffer would still replay the committed text).
    """
    from omnigent.runtime import inflight_text
    from omnigent.server.routes.sessions import _relay_runner_stream

    inflight_text.reset_for_tests()
    # The relay's finally discards the in-flight entry (the leak fix);
    # neutralize it so we observe the state the flush itself left behind.
    monkeypatch.setattr(inflight_text, "discard", lambda *_a, **_k: None)
    store = _ConversationStore()
    client = _FakeStreamingRunnerClient(
        [
            _sse_frame(
                {"type": "response.in_progress", "response": {"id": "resp_1", "model": "nessie"}}
            ),
            _sse_frame(
                {"type": "response.output_text.delta", "delta": "Narration before the tool."}
            ),
            _sse_frame(
                {
                    "type": "response.output_item.done",
                    "item": {
                        "type": "function_call",
                        "id": "item_c1",
                        "call_id": "c1",
                        "name": "sys_session_send",
                        "arguments": "{}",
                        "status": "completed",
                        "agent": "nessie",
                    },
                }
            ),
            # Ends mid-turn (no terminal response.* / session.status) — only
            # the flush's reset_text could have cleared the in-flight buffer.
            "data: [DONE]\n\n",
        ]
    )
    try:
        await _relay_runner_stream("79b22ebd2309e48fdeb450c65611d51b", client, store)  # type: ignore[arg-type]

        # The narration committed as its own message...
        msgs = [i for i in store.appended_items if i.type == "message"]
        assert [b["text"] for m in msgs for b in m.data.content] == [
            "Narration before the tool."
        ], [m.data.content for m in msgs]
        # ...and the flush dropped it from the replay, so a reconnect here
        # gets nothing. If reset_text were removed, snapshot_for would
        # replay the committed text and double-render it.
        assert inflight_text.snapshot_for("79b22ebd2309e48fdeb450c65611d51b") == [], (
            "flushed (committed) text must not replay on mid-turn reconnect"
        )
    finally:
        inflight_text.reset_for_tests()


class _StreamAndCaptureRunnerClient(_FakeStreamingRunnerClient):
    """``_FakeStreamingRunnerClient`` that also captures forwarded POSTs.

    The relay forwards the sub-agent terminal ``external_session_status`` back
    to the bound runner via ``post``; capturing those lets a test assert the
    wake-triggering delivery. ``post_failures`` makes the first N posts return
    503 so the retry path can be exercised.

    :param frames: SSE frame strings yielded from the runner stream.
    :param post_failures: Number of initial posts to fail with 503.
    """

    def __init__(self, frames: list[str], post_failures: int = 0) -> None:
        """Initialize the stream frames, post capture, and failure count."""
        super().__init__(frames)
        self.posts: list[dict[str, Any]] = []
        self._post_failures = post_failures

    async def post(
        self,
        url: str,
        *,
        json: dict[str, Any] | None = None,
        timeout: object = None,
    ) -> httpx.Response:
        """Capture a forwarded event; 503 for the first ``post_failures``, else 204."""
        del timeout
        self.posts.append({"url": url, "body": json})
        if len(self.posts) <= self._post_failures:
            return httpx.Response(503)
        return httpx.Response(204)


class _SubagentTerminalStore:
    """Conversation store stub for claude-native sub-agent delivery tests.

    Returns one configurable :class:`Conversation` from
    ``get_conversation`` and one assistant message from ``list_items``,
    using real entity types so the relay's enrichment
    (``_latest_assistant_text_from_store``) runs for real.

    :param conv: The conversation row the relay inspects to decide
        whether a terminal edge needs sub-agent delivery.
    :param assistant_text: Latest assistant text surfaced via
        ``list_items``, or ``None`` for no persisted assistant message.
    """

    def __init__(self, conv: Conversation, assistant_text: str | None) -> None:
        """Store the canned conversation and assistant text."""
        self._conv = conv
        self._assistant_text = assistant_text

    def get_conversation(self, conversation_id: str) -> Conversation | None:
        """Return the configured conversation when the id matches."""
        return self._conv if conversation_id == self._conv.id else None

    def list_items(
        self,
        conversation_id: str,
        *,
        limit: int,
        order: str,
        type: str,
    ) -> Any:
        """Return a one-item assistant page (or empty) as a real PagedList."""
        from omnigent.entities import ConversationItem, MessageData, PagedList

        del conversation_id, limit, order, type
        if self._assistant_text is None:
            return PagedList(data=[], first_id=None, last_id=None, has_more=False)
        item = ConversationItem(
            id="item_assistant",
            type="message",
            status="completed",
            response_id="resp_done",
            created_at=1,
            data=MessageData(
                role="assistant",
                agent="claude-native-ui",
                content=[{"type": "output_text", "text": self._assistant_text}],
            ),
        )
        return PagedList(data=[item], first_id=item.id, last_id=item.id, has_more=False)


def _make_subagent_conv(child_id: str, *, wrapper: str, kind: str = "sub_agent") -> Conversation:
    """Build a sub-agent conversation row for terminal-delivery relay tests.

    :param child_id: Child session id, e.g. ``"81c8ded726a170a0b623598bcc465efc"``.
    :param wrapper: ``omnigent.wrapper`` label, e.g.
        ``"claude-code-native-ui"`` or ``"codex-native-ui"``.
    :param kind: Conversation kind, ``"sub_agent"`` or ``"default"``.
    :returns: A real :class:`Conversation` carrying the wrapper label.
    """
    return Conversation(
        id=child_id,
        created_at=1,
        updated_at=1,
        root_conversation_id="ead6d59a6b650d19dbdf61ec32426f4e",
        parent_conversation_id="ead6d59a6b650d19dbdf61ec32426f4e",
        agent_id="087b7cb7ac30abf4debfaa578d052ec6",
        kind=kind,
        labels={"omnigent.ui": "terminal", "omnigent.wrapper": wrapper},
    )


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "wrapper, kind, status",
    [
        ("claude-code-native-ui", "sub_agent", "idle"),  # the reported bug
        ("claude-code-native-ui", "sub_agent", "failed"),
        ("codex-native-ui", "sub_agent", "idle"),
        ("claude-code-native-ui", "default", "idle"),  # top-level
    ],
)
async def test_relay_never_delivers_terminal_on_pty_status(
    wrapper: str,
    kind: str,
    status: str,
) -> None:
    """The PTY-activity ``session.status`` edge never triggers sub-agent delivery.

    Regression guard for the premature-completion bug. claude-native's PTY
    ``idle`` is a ~1s-quiescence heuristic that oscillates on every mid-turn
    lull (thinking, an API round-trip, a long Bash). Bridging it to terminal
    delivery (the old relay forward) reported ``finished (completed)`` to the
    orchestrator mid-turn and idempotently locked out the child's real
    completion. Terminal delivery now rides the ``Stop`` / ``StopFailure``
    hook (``external_session_status``, the codex-shared path), so the relay
    must forward nothing on a PTY status edge — it only republishes the UI
    status. Were the relay to deliver here, ``posts`` would be non-empty.
    """
    from omnigent.server.routes.sessions import _relay_runner_stream

    child_id = "d30d5c132923e646113e9a2bfb28f15a"
    store = _SubagentTerminalStore(
        _make_subagent_conv(child_id, wrapper=wrapper, kind=kind),
        assistant_text="work in progress",
    )
    client = _StreamAndCaptureRunnerClient(
        [_sse_frame({"type": "session.status", "status": status}), "data: [DONE]\n\n"]
    )

    await _relay_runner_stream(child_id, client, store)  # type: ignore[arg-type]

    assert client.posts == []


# ── Offline (agent asleep) environment synthesis ──────────────────────────────

_OFFLINE_SESSION = "b17c0a4f9d2e4c6a8f1b3d5e7a9c0b2d"
_OFFLINE_WORKSPACE = "/Users/dev/project"


class _OfflineRunnerClient:
    """Runner client whose tunnel is gone, as a sleeping agent's is."""

    async def get(self, url: str, *, params: Any = None, timeout: float | None = None) -> Any:
        del params, timeout
        raise OmnigentError(f"runner is not connected ({url})", code=ErrorCode.RUNNER_UNAVAILABLE)

    async def post(self, url: str, **_kwargs: Any) -> Any:
        raise OmnigentError(f"runner is not connected ({url})", code=ErrorCode.RUNNER_UNAVAILABLE)


@pytest.fixture
def offline_env_app(
    runner_globals_reset: None,
    monkeypatch: pytest.MonkeyPatch,
) -> FastAPI:
    """App whose session is host-bound but whose runner is offline."""
    del runner_globals_reset
    from types import SimpleNamespace

    from omnigent.inner.datamodel import OSEnvSandboxSpec, OSEnvSpec
    from omnigent.server.routes.sessions import routes_resources as _routes

    conv = Conversation(
        id=_OFFLINE_SESSION,
        created_at=1,
        updated_at=1,
        root_conversation_id=_OFFLINE_SESSION,
        agent_id="087b7cb7ac30abf4debfaa578d052ec6",
        host_id="host_offline",
        workspace=_OFFLINE_WORKSPACE,
    )
    # The seeded native-agent shape: no OS-level sandbox, so the reach the
    # runner would report is "unconfined, anchored on the workspace".
    monkeypatch.setattr(
        _routes,
        "_load_agent_spec_for_session",
        lambda _conv, _agent_store: SimpleNamespace(
            os_env=OSEnvSpec(
                type="caller_process",
                cwd=".",
                sandbox=OSEnvSandboxSpec(type="none"),
            )
        ),
    )
    set_runner_router(_FakeRunnerRouter(_OfflineRunnerClient()))  # type: ignore[arg-type]

    application = FastAPI()

    @application.exception_handler(OmnigentError)
    async def _handle(request: Request, exc: OmnigentError) -> JSONResponse:
        del request
        return JSONResponse(
            status_code=exc.http_status,
            content={"error": {"code": exc.code, "message": exc.message}},
        )

    application.include_router(
        create_sessions_router(
            SimpleNamespace(get_conversation=lambda _sid: conv),  # type: ignore[arg-type]
            object(),  # type: ignore[arg-type]  — stub agent store
            host_registry=SimpleNamespace(get=lambda _host_id: object()),  # type: ignore[arg-type]
        ),
        prefix="/v1",
    )
    return application


@pytest.fixture
async def offline_env_client(offline_env_app: FastAPI) -> AsyncIterator[httpx.AsyncClient]:
    transport = httpx.ASGITransport(app=offline_env_app)
    async with httpx.AsyncClient(transport=transport, base_url="http://server") as c:
        yield c


@pytest.mark.asyncio
async def test_workspace_scope_keeps_host_fallback_confined(
    offline_env_client: httpx.AsyncClient,
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
) -> None:
    from omnigent.server.routes import _host_filesystem
    from omnigent.workspace_fs import WorkspaceReader, WorkspaceReaderError

    workspace = tmp_path / "workspace"
    workspace.mkdir()
    (workspace / "sample.txt").write_text("workspace content")
    (tmp_path / "other.txt").write_text("outside content")
    (workspace / "linked.txt").symlink_to(tmp_path / "other.txt")
    reader = WorkspaceReader(workspace)

    async def read_from_host(**kwargs: Any) -> dict[str, Any]:
        assert kwargs["workspace"] == _OFFLINE_WORKSPACE
        assert kwargs["op"] == "list_or_read"
        try:
            return reader.list_or_read(**kwargs["params"])
        except WorkspaceReaderError as exc:
            raise _host_filesystem.HostFsError(exc.status, exc.code, exc.message) from exc

    monkeypatch.setattr(_host_filesystem, "read_workspace_from_host", read_from_host)
    prefix = f"/v1/sessions/{_OFFLINE_SESSION}/resources/environments/default/filesystem"
    response = await offline_env_client.get(f"{prefix}/sample.txt?scope=workspace")
    assert response.status_code == 200, response.text
    assert response.json()["content"] == "workspace content"
    assert response.headers["X-Omnigent-File-Scope"] == "workspace"

    denied = await offline_env_client.get(f"{prefix}/linked.txt?scope=workspace")
    assert denied.status_code == 400, denied.text
    assert "X-Omnigent-File-Scope" not in denied.headers


@pytest.mark.asyncio
async def test_offline_environment_advertises_the_same_reach_as_the_runner(
    offline_env_client: httpx.AsyncClient,
) -> None:
    """A sleeping agent's environment still reports what browsing can reach.

    The file panel gates its navigation affordance on ``metadata.reachable``.
    When the runner sleeps the server synthesizes this resource itself, and
    omitting the field there made the panel silently decide "nowhere else to
    go" and drop the control -- even though the host-served path authorizes
    and serves absolute browsing exactly as the live runner does.

    Asserted as the full payload, not just presence: a synthesis that
    advertised a *different* reach from the runner's would be its own bug.
    """
    resp = await offline_env_client.get(
        f"/v1/sessions/{_OFFLINE_SESSION}/resources/environments/default"
    )

    assert resp.status_code == 200, resp.text
    metadata = resp.json()["metadata"]
    assert metadata["root"] == _OFFLINE_WORKSPACE
    assert metadata["reachable"] == {
        "unconfined": True,
        "roots": [{"path": _OFFLINE_WORKSPACE, "access": "write", "origin": "cwd"}],
    }


@pytest.mark.parametrize("sandbox_type", [None, "linux_bwrap", "darwin_seatbelt", "none"])
@pytest.mark.asyncio
async def test_offline_environment_reach_does_not_require_server_sandbox(
    offline_env_client: httpx.AsyncClient,
    monkeypatch: pytest.MonkeyPatch,
    sandbox_type: str | None,
) -> None:
    """Remote file metadata uses declared grants without a server-side sandbox."""
    from types import SimpleNamespace

    from omnigent.inner.datamodel import OSEnvSandboxSpec, OSEnvSpec
    from omnigent.server.routes.sessions import routes_resources

    spec = OSEnvSpec(
        type="caller_process",
        cwd=".",
        sandbox=OSEnvSandboxSpec(
            type=sandbox_type,
            read_paths=["../reference"],
            write_paths=["../scratch"],
            write_files=["../notes.txt"],
        )
        if sandbox_type is not None
        else None,
    )
    monkeypatch.setattr(
        routes_resources,
        "_load_agent_spec_for_session",
        lambda _conv, _store: SimpleNamespace(os_env=spec),
    )
    monkeypatch.setattr("shutil.which", lambda _command: None)

    response = await offline_env_client.get(
        f"/v1/sessions/{_OFFLINE_SESSION}/resources/environments/default"
    )

    assert response.status_code == 200, response.text
    assert response.json()["metadata"]["reachable"] == {
        "unconfined": sandbox_type == "none",
        "roots": [{"path": _OFFLINE_WORKSPACE, "access": "write", "origin": "cwd"}]
        + (
            [
                {"path": "/Users/dev/scratch", "access": "write", "origin": "write_paths"},
                {"path": "/Users/dev/notes.txt", "access": "write", "origin": "write_files"},
                {"path": "/Users/dev/reference", "access": "read", "origin": "read_paths"},
            ]
            if sandbox_type is not None
            else []
        ),
    }


@pytest.mark.parametrize("sandbox_type", [None, "linux_bwrap"])
@pytest.mark.asyncio
async def test_offline_confined_browsing_preserves_declared_grants(
    offline_env_client: httpx.AsyncClient,
    monkeypatch: pytest.MonkeyPatch,
    sandbox_type: str | None,
) -> None:
    """Missing server sandbox tools cannot expand the remote browsing grants."""
    from types import SimpleNamespace

    from omnigent.inner.datamodel import OSEnvSandboxSpec, OSEnvSpec
    from omnigent.server.routes import _host_filesystem
    from omnigent.server.routes.sessions import routes_resources

    monkeypatch.setattr(
        routes_resources,
        "_load_agent_spec_for_session",
        lambda _conv, _store: SimpleNamespace(
            os_env=OSEnvSpec(
                type="caller_process",
                cwd=".",
                sandbox=OSEnvSandboxSpec(type=sandbox_type, read_paths=["../reference"])
                if sandbox_type is not None
                else None,
            )
        ),
    )
    monkeypatch.setattr("shutil.which", lambda _command: None)
    requests: list[str] = []

    async def read_from_host(**kwargs: Any) -> dict[str, Any]:
        requests.append(kwargs["workspace"])
        return {"object": "list", "data": []}

    monkeypatch.setattr(_host_filesystem, "read_workspace_from_host", read_from_host)
    prefix = f"/v1/sessions/{_OFFLINE_SESSION}/resources/environments/default/filesystem"
    allowed_path = "/Users/dev/reference" if sandbox_type is not None else _OFFLINE_WORKSPACE
    allowed = await offline_env_client.get(f"{prefix}{allowed_path}?base=host")
    denied = await offline_env_client.get(f"{prefix}/Users/dev/unrelated?base=host")

    assert allowed.status_code == 200, allowed.text
    assert denied.status_code == 403, denied.text
    assert requests == [allowed_path]


@pytest.mark.asyncio
async def test_github_info_falls_back_to_host_when_runner_offline(
    offline_env_client: httpx.AsyncClient,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """GitHub info is served over the host tunnel when the runner is offline."""
    from omnigent.server.routes import _host_filesystem

    captured: dict[str, Any] = {}

    async def _fake_read(
        *,
        host_registry: Any,
        host_conn: Any,
        op: str,
        workspace: str,
        session_id: str,
        params: Any,
    ) -> dict[str, Any]:
        del host_registry, host_conn, session_id, params
        captured["op"] = op
        captured["workspace"] = workspace
        return {
            "object": "session.github.info",
            "available": True,
            "gh_available": True,
            "authenticated": True,
            "branch": "feature",
            "base_ref": "main",
            "repo": {"name_with_owner": "acme/app"},
            "pr": None,
        }

    monkeypatch.setattr(_host_filesystem, "read_workspace_from_host", _fake_read)

    resp = await offline_env_client.get(f"/v1/sessions/{_OFFLINE_SESSION}/resources/github")

    assert resp.status_code == 200, resp.text
    assert resp.json()["branch"] == "feature"
    assert captured["op"] == "github_info"
    assert captured["workspace"] == _OFFLINE_WORKSPACE


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("previous_path", "status"),
    [
        (None, 200),
        ("old/%2F #?.py", 200),
        ("folder/../old.py", 400),
        ("folder//old.py", 400),
        ("", 400),
        ("/old.py", 400),
    ],
)
async def test_github_diff_falls_back_to_host_when_runner_offline(
    offline_env_client: httpx.AsyncClient,
    monkeypatch: pytest.MonkeyPatch,
    previous_path: str | None,
    status: int,
) -> None:
    """The GitHub diff (gzip route) also falls back to the host tunnel offline.

    Proves the file-read router's GitHub diff route is wired to the fallback,
    and that the ``base`` + ``path`` reach the host op.
    """
    from omnigent.server.routes import _host_filesystem

    captured: dict[str, Any] = {}

    async def _fake_read(
        *,
        host_registry: Any,
        host_conn: Any,
        op: str,
        workspace: str,
        session_id: str,
        params: Any,
    ) -> dict[str, Any]:
        del host_registry, host_conn, session_id, workspace
        captured["op"] = op
        captured["params"] = params
        return {
            "object": "session.github.file_diff",
            "path": "app.py",
            "before": "base",
            "after": "changed",
        }

    monkeypatch.setattr(_host_filesystem, "read_workspace_from_host", _fake_read)

    params = {"base": "main"}
    if previous_path is not None:
        params["previous_path"] = previous_path
    resp = await offline_env_client.get(
        f"/v1/sessions/{_OFFLINE_SESSION}/resources/github/diff/app.py", params=params
    )

    assert resp.status_code == status, resp.text
    if status == 400:
        assert captured == {}
        return
    assert resp.json()["after"] == "changed"
    assert captured["op"] == "github_diff"
    assert captured["params"] == {"path": "app.py", **params}


@pytest.mark.asyncio
async def test_github_set_preference_falls_back_to_host_when_runner_offline(
    offline_env_client: httpx.AsyncClient,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """The preference WRITE is served over the host tunnel when the runner is offline.

    Proves the POST endpoint's runner-offline branch routes to the host write op
    with the selection params, and returns the refreshed info.
    """
    from omnigent.server.routes import _host_filesystem

    captured: dict[str, Any] = {}

    async def _fake_write(
        *,
        host_registry: Any,
        host_conn: Any,
        op: str,
        workspace: str,
        session_id: str,
        params: Any,
    ) -> dict[str, Any]:
        del host_registry, host_conn, session_id
        captured["op"] = op
        captured["workspace"] = workspace
        captured["params"] = params
        return {"object": "session.github.info", "available": True, "selected_account": "octocat"}

    monkeypatch.setattr(_host_filesystem, "write_workspace_from_host", _fake_write)

    resp = await offline_env_client.post(
        f"/v1/sessions/{_OFFLINE_SESSION}/resources/github/preferences",
        json={"account": "octocat"},
    )

    assert resp.status_code == 200, resp.text
    assert resp.json()["selected_account"] == "octocat"
    assert captured["op"] == "github_set_preference"
    assert captured["workspace"] == _OFFLINE_WORKSPACE
    assert captured["params"] == {"account": "octocat", "remote": None}


# ── Workspace-file gzip (GZipFileContentRoute) ───────────────────
#
# These exercise the real routes through the real router, because the whole
# point of the route class is that eligibility follows the route table. A
# synthesized endpoint would not prove the production routes are wrapped.


def _fs_text_read_payload(lines: int = 2000) -> dict[str, object]:
    """Canned runner response for a text file read.

    Mirrors the runner's ``file_content`` shape and key order, including a
    ``content_type`` that is deliberately *not* a text type: ``.ts`` resolves
    to ``video/mp2t`` via ``mimetypes``, so a MIME-based eligibility check
    would wrongly skip real TypeScript source. Compression must be decided
    from ``encoding`` instead.

    :param lines: How many lines of source to synthesize, e.g. ``2000``.
    :returns: The payload dict.
    """
    content = "    const someVariableName = computeSomething(alpha, beta);\n" * lines
    return {
        "object": "session.environment.filesystem.file_content",
        "path": "src/main.ts",
        "content_type": "video/mp2t",
        "bytes": len(content.encode()),
        "truncated": False,
        "encoding": "utf-8",
        "content": content,
    }


def _fs_binary_read_payload(size: int = 256 * 1024) -> dict[str, object]:
    """Canned runner response for a binary (base64) file read.

    :param size: Decoded payload size in bytes, e.g. ``262144``.
    :returns: The payload dict, with ``content`` as base64.
    """
    import base64

    # Incompressible bytes: gzip would return ~1.0x for real CPU.
    raw = bytes((i * 7 + 11) % 256 for i in range(size))
    return {
        "object": "session.environment.filesystem.file_content",
        "path": "docs/logo.png",
        "content_type": "image/png",
        "bytes": size,
        "truncated": False,
        "encoding": "base64",
        "content": base64.b64encode(raw).decode(),
    }


_FS_BASE = "/v1/sessions/79b22ebd2309e48fdeb450c65611d51b/resources/environments/default"


@pytest.mark.asyncio
async def test_file_read_is_gzipped(client: httpx.AsyncClient) -> None:
    """A text file read is compressed, and the body survives the round-trip.

    The read inlines the whole file in ``content``, so without compression the
    response costs a full file transfer.

    :param client: Test HTTP client.
    :returns: None.
    """
    payload = _fs_text_read_payload()
    set_runner_router(_FakeRunnerRouter(_FakeRunnerClient(payload=payload)))  # type: ignore[arg-type]

    resp = await client.get(
        f"{_FS_BASE}/filesystem/src/main.ts",
        headers={"Accept-Encoding": "gzip"},
    )

    assert resp.status_code == 200
    assert resp.headers["content-encoding"] == "gzip"
    # A shared cache must not serve these bytes to an identity client.
    assert "accept-encoding" in resp.headers.get("vary", "").lower()
    # httpx inflates transparently, so an intact body proves the encoding
    # header and the bytes on the wire agree.
    assert resp.json() == payload
    # Compression actually happened, rather than the header being set on
    # unchanged bytes.
    assert int(resp.headers["content-length"]) < len(str(payload["content"]))


@pytest.mark.asyncio
async def test_binary_file_read_is_not_gzipped(client: httpx.AsyncClient) -> None:
    """A base64 (binary) read skips compression.

    Base64 of already-compressed media only carries base64's own redundancy, so
    gzip returns ~1.3x for real event-loop time — 385 ms at the 10 MiB binary
    cap. The decision comes from the payload's ``encoding``, because these
    routes always answer ``application/json`` and the file's own MIME type is
    merely a field inside that JSON.

    :param client: Test HTTP client.
    :returns: None.
    """
    payload = _fs_binary_read_payload()
    set_runner_router(_FakeRunnerRouter(_FakeRunnerClient(payload=payload)))  # type: ignore[arg-type]

    resp = await client.get(
        f"{_FS_BASE}/filesystem/docs/logo.png",
        headers={"Accept-Encoding": "gzip"},
    )

    assert resp.status_code == 200
    assert "content-encoding" not in resp.headers
    assert resp.json() == payload


@pytest.mark.asyncio
async def test_deeply_nested_binary_read_is_not_gzipped(client: httpx.AsyncClient) -> None:
    """A long ``path`` must not push the ``encoding`` field out of range.

    Eligibility is read from the serialized body. ``path`` precedes ``encoding``
    and is bounded only by ``PATH_MAX``, so a fixed-size prefix scan would miss
    the field on a deeply nested file and send a multi-megabyte binary through
    synchronous gzip — the exact case this guards.

    :param client: Test HTTP client.
    :returns: None.
    """
    payload = _fs_binary_read_payload()
    # ~680 chars, comfortably past any small window.
    payload["path"] = "/".join(["nested_directory"] * 40)
    set_runner_router(_FakeRunnerRouter(_FakeRunnerClient(payload=payload)))  # type: ignore[arg-type]

    resp = await client.get(
        f"{_FS_BASE}/filesystem/{payload['path']}",
        headers={"Accept-Encoding": "gzip"},
    )

    assert resp.status_code == 200
    assert "content-encoding" not in resp.headers
    assert resp.json() == payload


@pytest.mark.asyncio
async def test_text_whose_content_fakes_the_encoding_marker_is_gzipped(
    client: httpx.AsyncClient,
) -> None:
    """A text file containing ``"encoding":"base64"`` still compresses.

    Eligibility matches the complete serialized key/value pair, which cannot
    occur inside a JSON string — an embedded quote is backslash-escaped — so a
    file's own bytes cannot fake a binary payload and suppress compression.

    :param client: Test HTTP client.
    :returns: None.
    """
    payload = _fs_text_read_payload()
    payload["content"] = 'config = {"encoding":"base64"}\n' * 200
    payload["path"] = "settings.py"
    payload["bytes"] = len(str(payload["content"]).encode())
    set_runner_router(_FakeRunnerRouter(_FakeRunnerClient(payload=payload)))  # type: ignore[arg-type]

    resp = await client.get(
        f"{_FS_BASE}/filesystem/settings.py",
        headers={"Accept-Encoding": "gzip"},
    )

    assert resp.status_code == 200
    assert resp.headers["content-encoding"] == "gzip"
    assert resp.json() == payload


def _large_fs_text_read_payload() -> dict[str, object]:
    """A text file read big enough to be compressed off the loop."""
    payload = _fs_text_read_payload(lines=8000)
    assert len(str(payload["content"])) >= OFF_LOOP_MIN_BYTES
    return payload


async def _raw_file_read(
    client: httpx.AsyncClient, accept_encoding: str
) -> tuple[int, list, bytes]:
    """Read the large file, workspace-scoped, and return ``(status, headers, bytes as sent)``."""
    async with client.stream(
        "GET",
        f"{_FS_BASE}/filesystem/src/main.ts?scope=workspace",
        headers={"Accept-Encoding": accept_encoding},
    ) as resp:
        raw = b"".join([chunk async for chunk in resp.aiter_raw()])
        return resp.status_code, list(resp.headers.multi_items()), raw


@pytest.mark.asyncio
@pytest.mark.parametrize("accept_encoding", ["gzip", "identity"])
async def test_large_file_read_forwarded_sends_the_same_response(
    client: httpx.AsyncClient, monkeypatch: pytest.MonkeyPatch, accept_encoding: str
) -> None:
    """A large read forwarded and compressed in a worker sends what parsing would.

    The comparison runs the parse, render and on-loop gzip path, scope headers included.

    :param client: Test HTTP client.
    :param monkeypatch: Turns forwarding and the off-loop gzip off for the comparison.
    :param accept_encoding: The client's ``Accept-Encoding``.
    :returns: None.
    """
    payload = _large_fs_text_read_payload()

    class _EtagRunnerClient(_FakeRunnerClient):
        """A runner that sends the content ETag a real runner sends with a complete read."""

        def _make_response(self, method: str, url: str) -> httpx.Response:
            resp = super()._make_response(method, url)
            digest = hashlib.sha256(str(payload["content"]).encode("utf-8")).hexdigest()
            resp.headers["ETag"] = f'"{digest}"'
            return resp

    set_runner_router(_FakeRunnerRouter(_EtagRunnerClient(payload=payload)))  # type: ignore[arg-type]
    off_loop = await _raw_file_read(client, accept_encoding)
    monkeypatch.setattr(
        "omnigent.server.routes.sessions.routes_resources._forwardable_runner_json",
        lambda resp: None,
    )
    monkeypatch.setattr("omnigent.server.routes._gzip_route.OFF_LOOP_MIN_BYTES", 1 << 62)
    on_loop = await _raw_file_read(client, accept_encoding)

    def comparable(raw: bytes) -> bytes:
        # A gzip header carries the time it was written (bytes 4-7); nothing else may differ.
        return raw[:4] + raw[8:] if accept_encoding == "gzip" else raw

    assert off_loop[0] == on_loop[0] == 200
    assert off_loop[1] == on_loop[1]
    assert comparable(off_loop[2]) == comparable(on_loop[2])
    assert (dict(off_loop[1]).get("content-encoding") == "gzip") == (accept_encoding == "gzip")
    assert ("x-omnigent-file-scope", "workspace") in off_loop[1]


def _large_fs_diff_payload() -> dict[str, object]:
    """A per-file diff whose before and after are big enough to compress off the loop."""
    before = str(_fs_text_read_payload(lines=5000)["content"])
    after = before.replace("alpha", "gamma", 500)
    return {
        "object": "session.environment.filesystem.file_diff",
        "path": "src/main.ts",
        "before": before,
        "after": after,
    }


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("route", "payload_factory"),
    [
        ("filesystem/src/main.ts", _large_fs_text_read_payload),
        ("diff/src/main.ts", _large_fs_diff_payload),
    ],
)
async def test_large_file_responses_are_forwarded_and_compressed_off_the_loop(
    client: httpx.AsyncClient,
    monkeypatch: pytest.MonkeyPatch,
    route: str,
    payload_factory: Callable[[], dict[str, object]],
) -> None:
    """A large file read or diff is neither parsed nor rendered, and gzips in a worker.

    Moving the JSON steps to a worker would not be enough: C ``json`` holds the
    GIL for the whole call, starving the loop thread all the same.

    :param client: Test HTTP client.
    :param monkeypatch: Wraps the three steps to record their threads.
    :param route: The route under the environment, e.g. ``"diff/src/main.ts"``.
    :param payload_factory: Builds the runner's canned payload.
    :returns: None.
    """
    from starlette.middleware.gzip import GZipResponder
    from starlette.responses import JSONResponse as StarletteJSONResponse

    loop_thread = threading.get_ident()
    seen: dict[str, list[bool]] = {"parse": [], "render": [], "gzip": []}
    parse, render, compress = (
        httpx.Response.json,
        StarletteJSONResponse.render,
        GZipResponder.apply_compression,
    )

    def recorded_parse(self: httpx.Response, **kwargs: Any) -> Any:
        if len(self.content) >= OFF_LOOP_MIN_BYTES:
            seen["parse"].append(threading.get_ident() == loop_thread)
        return parse(self, **kwargs)

    def recorded_render(self: StarletteJSONResponse, content: Any) -> bytes:
        body = render(self, content)
        if len(body) >= OFF_LOOP_MIN_BYTES:
            seen["render"].append(threading.get_ident() == loop_thread)
        return body

    def recorded_compress(self: GZipResponder, body: bytes, *, more_body: bool) -> bytes:
        if len(body) >= OFF_LOOP_MIN_BYTES:
            seen["gzip"].append(threading.get_ident() == loop_thread)
        return compress(self, body, more_body=more_body)

    monkeypatch.setattr(httpx.Response, "json", recorded_parse)
    monkeypatch.setattr(StarletteJSONResponse, "render", recorded_render)
    monkeypatch.setattr(GZipResponder, "apply_compression", recorded_compress)
    payload = payload_factory()
    set_runner_router(_FakeRunnerRouter(_FakeRunnerClient(payload=payload)))  # type: ignore[arg-type]

    resp = await client.get(f"{_FS_BASE}/{route}", headers={"Accept-Encoding": "gzip"})
    # Snapshot before this test parses the body itself, on the loop.
    server_steps = {step: list(threads) for step, threads in seen.items()}

    assert resp.status_code == 200
    assert resp.headers["content-encoding"] == "gzip"
    assert resp.json() == payload
    # The runner's bytes went out as they came, compressed once, off the event loop.
    assert server_steps == {"parse": [], "render": [], "gzip": [False]}


@pytest.mark.asyncio
async def test_directory_listing_is_gzipped(client: httpx.AsyncClient) -> None:
    """A directory listing large enough to clear the minimum size compresses.

    :param client: Test HTTP client.
    :returns: None.
    """
    listing = _fs_list_payload()
    entries = listing["data"]
    assert isinstance(entries, list)
    # One entry is below minimum_size; a real directory of any depth is not.
    listing["data"] = [dict(entries[0], id=f"f{i}.py", name=f"f{i}.py") for i in range(200)]
    set_runner_router(_FakeRunnerRouter(_FakeRunnerClient(payload=listing)))  # type: ignore[arg-type]

    resp = await client.get(f"{_FS_BASE}/filesystem", headers={"Accept-Encoding": "gzip"})

    assert resp.status_code == 200
    assert resp.headers["content-encoding"] == "gzip"
    assert resp.json() == listing


@pytest.mark.asyncio
async def test_file_diff_is_gzipped(client: httpx.AsyncClient) -> None:
    """The diff read carries two file bodies, so it compresses too.

    :param client: Test HTTP client.
    :returns: None.
    """
    text = "    const value = compute(alpha, beta);\n" * 1000
    payload: dict[str, object] = {
        "object": "session.environment.filesystem.file_diff",
        "path": "src/main.ts",
        "before": text,
        "after": text + "// changed\n",
    }
    set_runner_router(_FakeRunnerRouter(_FakeRunnerClient(payload=payload)))  # type: ignore[arg-type]

    resp = await client.get(
        f"{_FS_BASE}/diff/src/main.ts",
        headers={"Accept-Encoding": "gzip"},
    )

    assert resp.status_code == 200
    assert resp.headers["content-encoding"] == "gzip"
    assert resp.json() == payload


@pytest.mark.asyncio
async def test_file_read_honors_identity_request(client: httpx.AsyncClient) -> None:
    """A client that declines gzip receives identity bytes.

    :param client: Test HTTP client.
    :returns: None.
    """
    payload = _fs_text_read_payload()
    set_runner_router(_FakeRunnerRouter(_FakeRunnerClient(payload=payload)))  # type: ignore[arg-type]

    resp = await client.get(
        f"{_FS_BASE}/filesystem/src/main.ts",
        headers={"Accept-Encoding": "identity"},
    )

    assert resp.status_code == 200
    assert "content-encoding" not in resp.headers
    assert resp.json() == payload


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("token", "expect_gzip"),
    [
        ("gzip", True),
        # Coding tokens are case-insensitive (RFC 9110 §12.5.3).
        ("GZip", True),
        ("GZIP", True),
        ("gzip, deflate, br", True),
        ("gzip;q=0.5", True),
        ("*;q=0, gzip", True),
        # q=0 means "do not use this coding" — a substring test would miss it.
        ("gzip;q=0", False),
        ("deflate, gzip;q=0", False),
        ("deflate", False),
        ("identity", False),
    ],
)
async def test_file_read_negotiates_accept_encoding(
    client: httpx.AsyncClient,
    token: str,
    expect_gzip: bool,
) -> None:
    """Compression follows ``Accept-Encoding``, including case and ``q`` values.

    :param client: Test HTTP client.
    :param token: The ``Accept-Encoding`` value to send.
    :param expect_gzip: Whether gzip is expected for that value.
    :returns: None.
    """
    payload = _fs_text_read_payload()
    set_runner_router(_FakeRunnerRouter(_FakeRunnerClient(payload=payload)))  # type: ignore[arg-type]

    resp = await client.get(
        f"{_FS_BASE}/filesystem/src/main.ts",
        headers={"Accept-Encoding": token},
    )

    assert resp.status_code == 200
    assert (resp.headers.get("content-encoding") == "gzip") is expect_gzip
    assert resp.json() == payload


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("method", "path"),
    [
        ("PUT", "filesystem/notes.txt"),
        ("PATCH", "filesystem/notes.txt"),
        ("DELETE", "filesystem/notes.txt"),
    ],
)
async def test_filesystem_mutations_are_not_gzipped(
    client: httpx.AsyncClient,
    method: str,
    path: str,
) -> None:
    """Mutating handlers on the read paths stay uncompressed.

    They share a URL with the read but return a small ack, so there is nothing
    to compress. This is the guarantee a path-matching middleware could not
    make: a path alone says nothing about the method. Because the reads live on
    their own router, Starlette rejects a mismatched method before the wrapper
    is ever reached.

    :param client: Test HTTP client.
    :param method: HTTP method under test.
    :param path: Environment-relative request path.
    :returns: None.
    """
    payload: dict[str, object] = {
        "object": "session.environment.filesystem.write_result",
        "path": "notes.txt",
        # Padded past minimum_size so only the method decides the outcome.
        "detail": "x" * 4096,
    }
    set_runner_router(_FakeRunnerRouter(_FakeRunnerClient(payload=payload)))  # type: ignore[arg-type]

    resp = await client.request(
        method,
        f"{_FS_BASE}/{path}",
        headers={"Accept-Encoding": "gzip"},
        json={"content": "hi", "old_text": "a", "new_text": "b"},
    )

    assert resp.status_code == 200
    assert "content-encoding" not in resp.headers


@pytest.mark.asyncio
@pytest.mark.parametrize("path", ["changes", "search?q=main", "shell"])
async def test_sibling_environment_routes_are_not_gzipped(
    client: httpx.AsyncClient,
    path: str,
) -> None:
    """Sibling environment routes return bounded metadata and stay uncompressed.

    Keeps the change's blast radius to the endpoints that inline file contents.

    :param client: Test HTTP client.
    :param path: Environment-relative request path.
    :returns: None.
    """
    payload: dict[str, object] = {
        "object": "list",
        "data": [{"path": f"f{i}.py", "status": "modified"} for i in range(200)],
        "has_more": False,
    }
    set_runner_router(_FakeRunnerRouter(_FakeRunnerClient(payload=payload)))  # type: ignore[arg-type]

    url = f"{_FS_BASE}/{path}"
    headers = {"Accept-Encoding": "gzip"}
    if path == "shell":
        resp = await client.post(url, headers=headers, json={"command": "ls"})
    else:
        resp = await client.get(url, headers=headers)

    assert resp.status_code == 200
    assert "content-encoding" not in resp.headers


@pytest.mark.asyncio
async def test_skip_gzip_responder_forwards_start_before_bodies() -> None:
    """An opted-out response is forwarded as soon as each message is sent.

    Holding the start message ties the opt-out to when a Starlette version
    flushes it; 1.8.0 drops it, so the server answers 500.

    :returns: None.
    """
    start: Message = {
        "type": "http.response.start",
        "status": 200,
        "headers": [(b"content-type", b"application/json")],
    }
    first_body: Message = {
        "type": "http.response.body",
        "body": b"x" * (GZIP_MINIMUM_SIZE * 2),
        "more_body": True,
    }
    final_body: Message = {"type": "http.response.body", "body": b"", "more_body": False}
    # Starlette's gzip path rewrites messages in place, so compare against copies.
    expected = copy.deepcopy([start, first_body, final_body])
    sent: list[Message] = []
    sent_when_start_returned: list[Message] = []

    async def handler(scope: Scope, receive: Receive, send: Send) -> None:
        scope["state"][SKIP_GZIP_STATE_KEY] = True
        await send(start)
        sent_when_start_returned.extend(sent)
        await send(first_body)
        await send(final_body)

    async def receive() -> Message:
        return {"type": "http.request", "body": b"", "more_body": False}

    async def record(message: Message) -> None:
        sent.append(message)

    scope: Scope = {"type": "http", "headers": [(b"accept-encoding", b"gzip")], "state": {}}
    responder = _StateAwareGZipResponder(
        handler, GZIP_MINIMUM_SIZE, GZIP_COMPRESSLEVEL, scope["state"]
    )
    await responder(scope, receive, record)

    assert sent == expected
    assert sent_when_start_returned == expected[:1]


@pytest.mark.parametrize(
    "resource,op",
    [
        ("", "github_info"),
        ("/changes", "github_changes"),
        ("/commits", "github_commits"),
        ("/commit-diff", "github_commit_diff"),
        ("/diff", "github_pr_diff"),
        ("/diff/new.py", "github_diff"),
        ("/labels", "github_labels"),
        ("/merge-options", "github_merge_options"),
        ("/reviewers", "github_reviewers"),
        ("/review-threads", "github_review_threads"),
        ("/review-threads/thread-1/comments", "github_review_thread_comments"),
    ],
)
async def test_selected_pr_reaches_offline_host(
    offline_env_client: httpx.AsyncClient,
    monkeypatch: pytest.MonkeyPatch,
    resource: str,
    op: str,
) -> None:
    from omnigent.server.routes import _host_filesystem

    captured: dict[str, Any] = {}

    async def read(**kwargs: Any) -> dict[str, Any]:
        captured.update(kwargs)
        return {"object": "session.github.info"}

    monkeypatch.setattr(_host_filesystem, "read_workspace_from_host", read)
    url = "https://github.com/example/second/pull/42"
    params = {"pr_url": url}
    if resource.startswith("/review-threads"):
        params.update(after="cursor", head_sha="a" * 40, base_sha="b" * 40)
    if resource == "/commits":
        params["head_sha"] = "a" * 40
    if resource == "/commit-diff":
        params["commit_sha"] = "c" * 40
    response = await offline_env_client.get(
        f"/v1/sessions/{_OFFLINE_SESSION}/resources/github{resource}", params=params
    )
    assert response.status_code == 200
    assert captured["op"] == op
    assert captured["session_id"] == _OFFLINE_SESSION
    assert captured["params"]["pr_url"] == url
    if resource == "/commits":
        assert captured["params"]["head_sha"] == "a" * 40
    if resource == "/commit-diff":
        assert captured["params"]["commit_sha"] == "c" * 40
    if resource.startswith("/review-threads"):
        assert captured["params"]["after"] == "cursor"
        if resource.endswith("/comments"):
            assert captured["params"]["thread_id"] == "thread-1"
        else:
            assert captured["params"]["head_sha"] == "a" * 40
            assert captured["params"]["base_sha"] == "b" * 40


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("resource", "params", "op", "host_error", "status"),
    [
        (
            "/commits",
            {"head_sha": "a" * 40},
            "github_commits",
            "unknown fs op: 'github_commits'",
            404,
        ),
        (
            "/commit-diff",
            {"commit_sha": "c" * 40},
            "github_commit_diff",
            "unknown fs op: 'github_commit_diff'",
            404,
        ),
        (
            "/compare-diff",
            {"head_sha": "a" * 40, "from_sha": "c" * 40},
            "github_compare_diff",
            "unknown fs op: 'github_compare_diff'",
            404,
        ),
        (
            "/commits",
            {"head_sha": "a" * 40},
            "github_commits",
            "Expected head_sha to be a full commit SHA",
            400,
        ),
    ],
)
async def test_offline_host_predating_commit_ops_reports_not_found(
    offline_env_client: httpx.AsyncClient,
    monkeypatch: pytest.MonkeyPatch,
    resource: str,
    params: dict[str, str],
    op: str,
    host_error: str,
    status: int,
) -> None:
    """An older host's 400 for an op it lacks reads as a missing route."""
    from omnigent.server.routes import _host_filesystem

    async def read(**kwargs: Any) -> dict[str, Any]:
        assert kwargs["op"] == op
        raise _host_filesystem.HostFsError(400, "invalid_request", host_error)

    monkeypatch.setattr(_host_filesystem, "read_workspace_from_host", read)
    response = await offline_env_client.get(
        f"/v1/sessions/{_OFFLINE_SESSION}/resources/github{resource}",
        params={"pr_url": "https://github.com/example/second/pull/42", **params},
    )
    assert response.status_code == status, response.text


async def test_pr_attachment_uses_bound_session_when_runner_offline(
    offline_env_client: httpx.AsyncClient,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    from omnigent.server.routes import _host_filesystem

    captured: dict[str, Any] = {}

    async def write(**kwargs: Any) -> dict[str, Any]:
        captured.update(kwargs)
        return {"object": "session.github.info", "prs": []}

    monkeypatch.setattr(_host_filesystem, "write_workspace_from_host", write)
    url = "https://github.com/example/second/pull/42"
    response = await offline_env_client.post(
        f"/v1/sessions/{_OFFLINE_SESSION}/resources/github/prs",
        json={"url": url, "action": "attach", "session_id": "untrusted"},
    )
    assert response.status_code == 200, response.text
    assert captured["op"] == "github_prs_update"
    assert captured["params"] == {"url": url, "action": "attach", "session_id": _OFFLINE_SESSION}


@pytest.mark.parametrize(
    "resource,body,op,params",
    [
        ("/comments", {"body": "Hello"}, "github_comment_create", {"body": "Hello"}),
        (
            "/review-threads",
            {"body": "Hello", "anchor": {"line": 2}},
            "github_review_thread_create",
            {"body": "Hello", "anchor": {"line": 2}},
        ),
        (
            "/review-threads/thread-1/replies",
            {"body": "Hello"},
            "github_review_thread_reply",
            {"body": "Hello", "thread_id": "thread-1"},
        ),
        ("/labels", {"remove": ["bug"]}, "github_labels_update", {"add": [], "remove": ["bug"]}),
        (
            "/reviewers",
            {"remove": [{"login": "octocat", "kind": "user"}]},
            "github_reviewers_update",
            {"add": [], "remove": [{"login": "octocat", "kind": "user"}]},
        ),
        (
            "/details",
            {"title": "Renamed"},
            "github_details_update",
            {"title": "Renamed", "body": None},
        ),
        (
            "/merge",
            {"merge_method": "squash", "expected_head": "a" * 40},
            "github_merge",
            {"merge_method": "squash", "expected_head": "a" * 40},
        ),
        (
            "/merge-as",
            {"merge_method": "squash", "expected_head": "a" * 40, "account": "personal"},
            "github_merge_as",
            {"merge_method": "squash", "expected_head": "a" * 40, "account": "personal"},
        ),
        ("/disable-auto-merge", {"extra": True}, "github_disable_auto_merge", {}),
    ],
)
async def test_pr_edit_reaches_offline_host(
    offline_env_client: httpx.AsyncClient,
    monkeypatch: pytest.MonkeyPatch,
    resource: str,
    body: dict[str, Any],
    op: str,
    params: dict[str, Any],
) -> None:
    from omnigent.server.routes import _host_filesystem

    captured: dict[str, Any] = {}
    result = {"object": "session.github.result"}

    async def write(**kwargs: Any) -> dict[str, Any]:
        captured.update(kwargs)
        return result

    monkeypatch.setattr(_host_filesystem, "write_workspace_from_host", write)
    url = "https://github.com/example/second/pull/42"
    response = await offline_env_client.post(
        f"/v1/sessions/{_OFFLINE_SESSION}/resources/github{resource}",
        json={"pr_url": url, **body},
    )
    assert response.status_code == 200, response.text
    assert response.json() == result
    assert captured["op"] == op
    assert captured["session_id"] == _OFFLINE_SESSION
    assert captured["params"] == {"pr_url": url, **params}


@pytest.mark.asyncio
async def test_pr_attachment_reaches_offline_host_base64_encoded(
    offline_env_client: httpx.AsyncClient, monkeypatch: pytest.MonkeyPatch
) -> None:
    """With the runner offline the file crosses the host tunnel, within the frame limit."""
    import base64

    from omnigent.server.routes import _host_filesystem
    from omnigent.server.routes.sessions import routes_resources

    captured: list[dict[str, Any]] = []
    asset = {
        "object": "session.github.pr_attachment",
        "url": "https://github.com/user-attachments/assets/1",
    }

    async def write(**kwargs: Any) -> dict[str, Any]:
        captured.append(kwargs)
        return asset

    monkeypatch.setattr(_host_filesystem, "write_workspace_from_host", write)
    path = f"/v1/sessions/{_OFFLINE_SESSION}/resources/github/attachments"
    url = "https://github.com/example/second/pull/42"
    upload = {"file": ("shot.png", b"\x89PNG-bytes", "image/png")}

    uploaded = await offline_env_client.post(path, data={"pr_url": url}, files=upload)

    assert (uploaded.status_code, uploaded.json()) == (200, asset), uploaded.text
    [call] = captured
    assert call["op"] == "github_attachment_upload"
    assert call["timeout"] == routes_resources._PR_ATTACHMENT_PROXY_TIMEOUT_S
    params = call["params"]
    assert (params["pr_url"], params["name"]) == (url, "shot.png")
    assert base64.b64decode(params["content_base64"]) == b"\x89PNG-bytes"


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("filename", "host_tier", "status"),
    [
        ("archive.zip", "none", 409),
        ("archive.zip", "attachments", 200),
        ("trace.gz", "attachments", 409),
        ("trace.gz", "current", 200),
    ],
    ids=[
        "default-type-needs-attachments",
        "default-type-on-attachments-host",
        "recorded-type-needs-delivery",
        "recorded-type-on-current-host",
    ],
)
async def test_copy_requires_the_hosts_attachment_support(
    file_client: httpx.AsyncClient,
    file_app: FastAPI,
    file_conv_store: _ConversationStore,
    file_store: Any,
    artifact_store: _InMemoryArtifactStore,
    filename: str,
    host_tier: str,
    status: int,
) -> None:
    """A copy into a capable harness still needs a host that can deliver the file."""
    from omnigent.harness_plugins import CLAUDE_NATIVE_CODING_AGENT
    from omnigent.inner.native_attachments import CAP_FILESYSTEM_ATTACHMENTS

    child = "405bfe154d5c0e795a2b87021bc897bf"
    parent = "b460374fc8e697b296708f52dc9d8179"
    file_conv_store._conversations[child].labels.update(
        CLAUDE_NATIVE_CODING_AGENT.presentation_labels
    )
    file_app.state.host_registry.get("host_files").hello.capabilities = {
        "none": [],
        "attachments": [CAP_FILESYSTEM_ATTACHMENTS],
        "current": HOST_CAPABILITIES,
    }[host_tier]
    if filename.endswith(".zip"):
        file_id = _seed_parent_zip(file_store, artifact_store, filename)
        source_metadata = None
    else:
        # Outside the default extensions, so only the record marks it for disk.
        source_metadata = {"delivery": "filesystem"}
        stored = file_store.create(
            session_id=parent,
            filename=filename,
            bytes=2,
            content_type="application/gzip",
            source_metadata=source_metadata,
        )
        artifact_store.put(stored.id, b"\x1f\x8b")
        file_id = stored.id

    response = await file_client.post(
        f"/v1/sessions/{child}/resources/files:copy",
        json={"source_session_id": parent, "file_ids": [file_id]},
    )

    assert response.status_code == status, response.text
    assert file_store.get(file_id, session_id=parent) is not None
    if status == 200:
        copied = file_store.get(response.json()["mapping"][file_id]["new_id"], session_id=child)
        assert copied is not None
        assert copied.source_metadata == source_metadata
    else:
        assert file_store.list(child).data == []


@pytest.mark.asyncio
@pytest.mark.parametrize("retained_history", [False, True])
async def test_native_send_rechecks_runtime_after_upload(
    file_client: httpx.AsyncClient,
    file_app: FastAPI,
    file_conv_store: _ConversationStore,
    retained_history: bool,
) -> None:
    """A downgrade/fork binding rejects incoming and retained files before dispatch."""
    from omnigent.entities import MessageData

    session_id = "64a784c3aa907d1774f44313546947c6"
    runner = _FakeRunnerClient(payload={})
    set_runner_router(_FakeRunnerRouter(runner))  # type: ignore[arg-type]
    set_runner_client(runner)  # type: ignore[arg-type]
    upload = await file_client.post(
        f"/v1/sessions/{session_id}/resources/files",
        files={"file": ("archive.zip", b"data", "application/zip")},
    )
    assert upload.status_code == 201, upload.text
    block = {"type": "input_file", "file_id": upload.json()["id"], "filename": "renamed.txt"}
    content = [block]
    if retained_history:
        file_conv_store.appended_items.append(
            ConversationItem(
                id="f" * 32,
                type="message",
                status="completed",
                response_id="e" * 32,
                created_at=1,
                data=MessageData(role="user", content=content),
            )
        )
        content = [{"type": "input_text", "text": "Read the attached archive again"}]
    file_app.state.host_registry.get("host_files").hello.capabilities = []
    response = await file_client.post(
        f"/v1/sessions/{session_id}/events",
        json={"type": "message", "data": {"role": "user", "content": content}},
    )
    assert response.status_code == 409, response.text
    assert "Update Omnigent" in response.text
    assert runner.post_json_calls == []
    assert len(file_conv_store.appended_items) == 1 + int(retained_history)


@pytest.mark.asyncio
@pytest.mark.parametrize("filename", ["trace.gz", "clip.mp4", "Screen Recording.mov"])
@pytest.mark.parametrize(
    ("retained_history", "host_has_attachments", "status"),
    [(False, True, 409), (True, True, 202), (True, False, 409)],
)
async def test_native_send_requires_delivery_support_for_new_types(
    file_client: httpx.AsyncClient,
    file_app: FastAPI,
    file_conv_store: _ConversationStore,
    filename: str,
    retained_history: bool,
    host_has_attachments: bool,
    status: int,
) -> None:
    """Only a file sent now needs the runtime to deliver types beyond the legacy extensions.

    A recorded file in retained history still needs filesystem attachment support.
    """
    from omnigent.entities import MessageData
    from omnigent.inner.native_attachments import (
        CAP_FILESYSTEM_ATTACHMENTS,
        FilesystemAttachmentPolicy,
    )

    session_id = "64a784c3aa907d1774f44313546947c6"
    runner = _FakeRunnerClient(payload={})
    set_runner_router(_FakeRunnerRouter(runner))  # type: ignore[arg-type]
    set_runner_client(runner)  # type: ignore[arg-type]
    if filename.endswith(".gz"):
        file_app.state.filesystem_attachment_policy = lambda: FilesystemAttachmentPolicy(
            all_types=True
        )
    upload = await file_client.post(
        f"/v1/sessions/{session_id}/resources/files",
        files={"file": (filename, b"data", "application/octet-stream")},
    )
    assert upload.status_code == 201, upload.text
    content = [{"type": "input_file", "file_id": upload.json()["id"]}]
    if retained_history:
        file_conv_store.appended_items.append(
            ConversationItem(
                id="f" * 32,
                type="message",
                status="completed",
                response_id="e" * 32,
                created_at=1,
                data=MessageData(role="user", content=content),
            )
        )
        content = [{"type": "input_text", "text": "Read the attached trace again"}]
    file_app.state.host_registry.get("host_files").hello.capabilities = (
        [CAP_FILESYSTEM_ATTACHMENTS] if host_has_attachments else []
    )
    response = await file_client.post(
        f"/v1/sessions/{session_id}/events",
        json={"type": "message", "data": {"role": "user", "content": content}},
    )
    assert response.status_code == status, response.text
    if status == 202:
        assert runner.post_json_calls
    else:
        assert runner.post_json_calls == []
        if not retained_history:
            assert "this file type" in response.text


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("typed", "kind", "recorded_name", "arguments"),
    [
        # A skill typed /simplify is recorded under its plugin-qualified name.
        ("/simplify the parser", "skill", "dev-productivity:simplify", "the parser"),
        (
            "/dev-productivity:simplify the parser",
            "skill",
            "dev-productivity:simplify",
            "the parser",
        ),
        ("/compact", "command", "compact", ""),
    ],
    ids=["plugin-short-name", "plugin-qualified-name", "builtin"],
)
async def test_claude_native_slash_command_drains_its_queued_entry_under_either_name(
    typed: str,
    kind: str,
    recorded_name: str,
    arguments: str,
) -> None:
    """A web-typed command drains its entry whether Claude records it plugin-qualified or bare.

    The command keeps its web author, and the older entry still waits for its own mirror.
    """
    from omnigent.runtime import pending_inputs
    from omnigent.server.routes.sessions import _persist_external_conversation_item

    pending_inputs.reset_for_tests()
    store = _ConversationStore()
    sid = "64a784c3aa907d1774f44313546947c6"
    conv = store.get_conversation(sid)
    assert conv is not None
    older = pending_inputs.record(sid, [{"type": "input_text", "text": "still on its way"}])
    pending_inputs.record(
        sid, [{"type": "input_text", "text": typed}], created_by="bob@example.com"
    )
    body = SessionEventInput(
        type="external_conversation_item",
        data={
            "item_type": "slash_command",
            "item_data": {
                "agent": "claude-native-ui",
                "kind": kind,
                "name": recorded_name,
                "arguments": arguments,
            },
            "response_id": "resp_command",
            "source_id": "claude:command:0",
        },
    )

    try:
        await _persist_external_conversation_item(
            sid,
            conv,
            body,
            store,  # type: ignore[arg-type]
            created_by="owner@example.com",
        )

        assert [item.type for item in store.appended_items] == ["slash_command"]
        assert store.appended_items[0].created_by == "bob@example.com"
        assert [entry["pending_id"] for entry in pending_inputs.snapshot_for(sid)] == [older]
    finally:
        pending_inputs.reset_for_tests()


@pytest.mark.asyncio
async def test_claude_native_top_level_local_command_echo_drains_its_queued_entry(
    tmp_path: Path,
) -> None:
    """A ``/model`` Claude records as a top-level ``local_command`` settles its web entry.

    Only the matching entry drains: an older message and a different queued
    command keep waiting for their own mirrors.
    """
    from omnigent.harnesses.claude_native.bridge import read_transcript_items_since
    from omnigent.runtime import pending_inputs
    from omnigent.server.routes.sessions import _persist_external_conversation_item

    transcript_path = tmp_path / "session.jsonl"
    transcript_path.write_text(
        json.dumps(
            {
                "type": "system",
                "subtype": "local_command",
                "uuid": "model-echo",
                "content": (
                    "<command-name>/model</command-name>"
                    "<command-message>model</command-message>"
                    "<command-args>example-model</command-args>"
                ),
            }
        )
        + "\n",
        encoding="utf-8",
    )
    _cursor, _response_id, items = read_transcript_items_since(
        transcript_path, 0, agent_name="claude-native-ui"
    )
    assert len(items) == 1

    pending_inputs.reset_for_tests()
    store = _ConversationStore()
    sid = "64a784c3aa907d1774f44313546947c6"
    conv = store.get_conversation(sid)
    assert conv is not None
    older = pending_inputs.record(sid, [{"type": "input_text", "text": "still on its way"}])
    pending_inputs.record(sid, [{"type": "input_text", "text": "/model example-model"}])
    later = pending_inputs.record(sid, [{"type": "input_text", "text": "/effort high"}])
    body = SessionEventInput(
        type="external_conversation_item",
        data={
            "item_type": items[0].item_type,
            "item_data": items[0].data,
            "response_id": items[0].response_id,
            "source_id": items[0].source_id,
        },
    )

    try:
        await _persist_external_conversation_item(
            sid,
            conv,
            body,
            store,  # type: ignore[arg-type]
        )

        assert [item.type for item in store.appended_items] == ["slash_command"]
        assert [entry["pending_id"] for entry in pending_inputs.snapshot_for(sid)] == [
            older,
            later,
        ]
    finally:
        pending_inputs.reset_for_tests()


@pytest.mark.asyncio
@pytest.mark.parametrize("typed", ["/simplify the lexer", "/review the parser"])
async def test_claude_native_plugin_slash_command_leaves_a_different_queued_command(
    typed: str,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Trying the bare name never settles an entry with other arguments or another command.

    The receipt says so: it names no entry, so clients leave their bubbles alone.
    A command typed in the terminal takes the forwarding user as its author.
    """
    from omnigent.runtime import pending_inputs
    from omnigent.server.routes.sessions import _persist_external_conversation_item

    published: list[dict[str, Any]] = []
    monkeypatch.setattr(session_stream, "publish", lambda _sid, event: published.append(event))
    pending_inputs.reset_for_tests()
    store = _ConversationStore()
    sid = "64a784c3aa907d1774f44313546947c6"
    conv = store.get_conversation(sid)
    assert conv is not None
    other = pending_inputs.record(
        sid, [{"type": "input_text", "text": typed}], created_by="alice@example.com"
    )
    body = SessionEventInput(
        type="external_conversation_item",
        data={
            "item_type": "slash_command",
            "item_data": {
                "agent": "claude-native-ui",
                "kind": "skill",
                "name": "dev-productivity:simplify",
                "arguments": "the parser",
            },
            "response_id": "resp_simplify",
            "source_id": "claude:simplify:0",
        },
    )

    try:
        await _persist_external_conversation_item(
            sid,
            conv,
            body,
            store,  # type: ignore[arg-type]
            created_by="bob@example.com",
        )

        assert [item.type for item in store.appended_items] == ["slash_command"]
        assert store.appended_items[0].created_by == "bob@example.com"
        assert [event["cleared_pending_id"] for event in published] == [None]
        assert [event["item"].get("created_by") for event in published] == ["bob@example.com"]
        assert [entry["pending_id"] for entry in pending_inputs.snapshot_for(sid)] == [other]
    finally:
        pending_inputs.reset_for_tests()


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("harness_override", "text"),
    [
        (None, "/btw what is a monad"),
        (None, "/btw"),
        # A forced-auto pane has not routed yet, but its terminal is already Claude.
        ("auto", "/btw what is a monad"),
    ],
    ids=["question", "bare", "forced-auto-pane"],
)
async def test_claude_native_btw_message_is_forwarded_without_a_queued_entry(
    harness_override: str | None,
    text: str,
) -> None:
    """A /btw never reaches the transcript, so it must not leave a skippable entry."""
    from omnigent.runtime import pending_inputs
    from omnigent.server.routes.sessions import _dispatch_session_event_to_runner

    pending_inputs.reset_for_tests()
    store = _ConversationStore()
    sid = "64a784c3aa907d1774f44313546947c6"
    conv = store.get_conversation(sid)
    assert conv is not None
    conv.harness_override = harness_override
    client = _FakeRunnerClient()
    content = [{"type": "input_text", "text": text}]
    body = SessionEventInput(type="message", data={"role": "user", "content": content})

    try:
        result = await _dispatch_session_event_to_runner(
            sid,
            conv,
            body,
            store,  # type: ignore[arg-type]
            client,  # type: ignore[arg-type]
            agent_name="claude-native-ui",
            file_store=None,
            artifact_store=None,
            created_by="alice@example.com",
            factory=None,
        )

        assert result.pending_id is None
        assert pending_inputs.snapshot_for(sid) == []
        # The text still reaches Claude's terminal, which answers it in its own overlay.
        url, forwarded = client.post_json_calls[-1]
        assert url == f"/v1/sessions/{sid}/events"
        assert forwarded["content"] == content
    finally:
        pending_inputs.reset_for_tests()


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("wrapper", "agent_name", "text", "attachments"),
    [
        ("claude-code-native-ui", "claude-native-ui", "/btwx foo", []),
        ("claude-code-native-ui", "claude-native-ui", "does /btw answer in an overlay?", []),
        ("codex-native-ui", "codex-native-ui", "/btw what is a monad", []),
        # An attachment is pasted ahead of the text, so Claude sees an ordinary prompt.
        (
            "claude-code-native-ui",
            "claude-native-ui",
            "/btw what is this?",
            [{"type": "input_image", "file_id": "file_x", "filename": "a.png"}],
        ),
    ],
    ids=["longer-command-name", "mentioned-mid-sentence", "codex-pane", "with-attachment"],
)
async def test_native_message_that_is_not_a_claude_btw_is_still_queued(
    wrapper: str,
    agent_name: str,
    text: str,
    attachments: list[dict[str, str]],
) -> None:
    """Only a text-only /btw on a Claude pane skips the queue; anything else keeps its entry."""
    from omnigent.runtime import pending_inputs
    from omnigent.server.routes.sessions import _dispatch_session_event_to_runner

    pending_inputs.reset_for_tests()
    store = _ConversationStore()
    sid = "64a784c3aa907d1774f44313546947c6"
    conv = Conversation(
        id=sid,
        created_at=1,
        updated_at=1,
        root_conversation_id=sid,
        agent_id="087b7cb7ac30abf4debfaa578d052ec6",
        labels={"omnigent.ui": "terminal", "omnigent.wrapper": wrapper},
    )
    client = _FakeRunnerClient()
    content = [*attachments, {"type": "input_text", "text": text}]
    body = SessionEventInput(type="message", data={"role": "user", "content": content})

    try:
        result = await _dispatch_session_event_to_runner(
            sid,
            conv,
            body,
            store,  # type: ignore[arg-type]
            client,  # type: ignore[arg-type]
            agent_name=agent_name,
            file_store=None,
            artifact_store=None,
            created_by="alice@example.com",
            factory=None,
        )

        assert result.pending_id is not None
        assert [entry["content"] for entry in pending_inputs.snapshot_for(sid)] == [content]
        assert client.post_json_calls[-1][0] == f"/v1/sessions/{sid}/events"
    finally:
        pending_inputs.reset_for_tests()


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "suffix",
    [
        "",
        "/filesystem",
        "/filesystem/file.txt",
        "/changes",
        "/diff/file.txt",
        "/search",
        "/search/folder",
    ],
)
@pytest.mark.parametrize("environment_id", ["default", "env?draft#one%two", ".", ".."])
async def test_environment_id_is_one_runner_url_segment(
    client: httpx.AsyncClient, suffix: str, environment_id: str
) -> None:
    from urllib.parse import quote

    fake_runner = _FakeRunnerClient(payload={"data": []})
    set_runner_router(_FakeRunnerRouter(fake_runner))  # type: ignore[arg-type]
    encoded = quote(environment_id, safe="").replace(".", "%2E")
    base = "/v1/sessions/79b22ebd2309e48fdeb450c65611d51b/resources/environments/"
    response = await client.get(base + encoded + suffix, params={"q": "file"})
    if environment_id in {".", ".."}:
        assert response.status_code == 400, response.text
        assert fake_runner.calls == []
    else:
        assert response.status_code == 200, response.text
        assert fake_runner.calls
        forwarded = httpx.URL(fake_runner.calls[-1][1])
        assert (
            forwarded.raw_path.split(b"?", 1)[0]
            == (base + quote(environment_id, safe="") + suffix).encode()
        )
        assert forwarded.fragment == ""


def _changes_listing_payload(count: int) -> dict[str, object]:
    """A runner's changes listing, with non-ASCII paths and null line counts."""
    return {
        "object": "list",
        "data": [
            {
                "object": "session.environment.filesystem.entry",
                "path": f"build/générés/module_{i // 100:03d}/artifact_{i:05d}.json",
                "name": f"artifact_{i:05d}.json",
                "status": "untracked",
                "bytes": 18,
                "modified_at": 1765432100.25 + i,
                "lines_added": None,
                "lines_removed": None,
                "untracked_lines": 1,
            }
            for i in range(count)
        ],
        "has_more": False,
    }


@pytest.mark.asyncio
async def test_changes_listing_is_forwarded_unparsed_as_the_same_response(
    client: httpx.AsyncClient, monkeypatch: pytest.MonkeyPatch
) -> None:
    """The changes listing reaches the client unparsed, as the server's own JSON response.

    Guards against parsing and re-rendering changes listings on the event loop.

    :param client: Test HTTP client.
    :param monkeypatch: Refuses to parse the runner's reply.
    :returns: None.
    """
    payload = _changes_listing_payload(2000)
    set_runner_router(_FakeRunnerRouter(_FakeRunnerClient(payload=payload)))  # type: ignore[arg-type]

    def refuse_to_parse(self: httpx.Response, **kwargs: object) -> object:
        raise AssertionError("the runner's listing was parsed")

    with monkeypatch.context() as parsing_refused:
        parsing_refused.setattr(httpx.Response, "json", refuse_to_parse)
        forwarded = await client.get(f"{_FS_BASE}/changes")
    expected = JSONResponse(payload)

    assert forwarded.status_code == 200
    assert forwarded.content == expected.body
    assert forwarded.headers["content-type"] == expected.headers["content-type"]
    assert forwarded.headers["content-length"] == expected.headers["content-length"]
    assert "content-encoding" not in forwarded.headers


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "resource", ["comments", "review-threads", "review-threads/thread-1/replies"]
)
async def test_comment_transport_timeout_does_not_retry_on_host(
    client: httpx.AsyncClient,
    monkeypatch: pytest.MonkeyPatch,
    resource: str,
) -> None:
    from omnigent.server.routes import _host_filesystem

    runner = _FakeRunnerClient()
    set_runner_router(_FakeRunnerRouter(runner))  # type: ignore[arg-type]
    posts = []

    async def timeout(path: str, **kwargs: Any) -> httpx.Response:
        posts.append(path)
        raise httpx.ReadTimeout("Response lost after dispatch")

    async def unexpected_fallback(**kwargs: Any) -> None:
        pytest.fail("An uncertain POST must not be repeated on the host")

    monkeypatch.setattr(runner, "post", timeout)
    monkeypatch.setattr(_host_filesystem, "write_workspace_from_host", unexpected_fallback)
    path = f"/v1/sessions/79b22ebd2309e48fdeb450c65611d51b/resources/github/{resource}"
    response = await client.post(
        path, json={"pr_url": "https://github.com/acme/widgets/pull/17", "body": "Hello"}
    )
    assert response.status_code == 502
    assert posts == [path]


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "resource,expected",
    [
        ("comments", 502),
        ("review-threads", 502),
        ("review-threads/thread-1/replies", 502),
        ("details", 503),
    ],
)
async def test_host_write_timeout_preserves_comment_uncertainty(
    offline_env_client: httpx.AsyncClient,
    monkeypatch: pytest.MonkeyPatch,
    resource: str,
    expected: int,
) -> None:
    from types import SimpleNamespace

    from omnigent.server.routes import _host_filesystem

    sent: list[str] = []
    connection = SimpleNamespace(host_id="test-host", pending_fs_requests={})
    registry = SimpleNamespace(send_text=lambda _connection, frame: sent.append(frame))
    real_write = _host_filesystem.write_workspace_from_host

    async def write_without_reply(**kwargs: Any) -> dict[str, Any]:
        return await real_write(
            **{
                **kwargs,
                "host_registry": registry,
                "host_conn": connection,
                "timeout": 0.001,
            }
        )

    monkeypatch.setattr(_host_filesystem, "write_workspace_from_host", write_without_reply)
    response = await offline_env_client.post(
        f"/v1/sessions/{_OFFLINE_SESSION}/resources/github/{resource}",
        json={"pr_url": "https://github.com/acme/widgets/pull/17", "body": "Hello"},
    )
    assert response.status_code == expected, response.text
    assert len(sent) == 1
    assert connection.pending_fs_requests == {}
    if resource != "details":
        assert (
            response.json()["detail"]
            == "Could not confirm comment posting. Check GitHub before retrying."
        )
    else:
        assert response.json()["error"]["code"] == "runner_unavailable"


# ── Terminal shell inspection ────────────────────────────────────

_SHELL_SESSION = "79b22ebd2309e48fdeb450c65611d51b"
_SHELL_PATH = f"/v1/sessions/{_SHELL_SESSION}/resources/terminals/terminal_bash_s1/shell"
_TERMINAL_NOT_FOUND = {"error": {"code": "not_found", "message": "Terminal not found"}}


@pytest.fixture
def _generous_shell_proxy_timeout(monkeypatch: pytest.MonkeyPatch) -> None:
    """Keep a CI pause from turning a non-timeout shell test into a timeout 502."""
    from omnigent.server.routes.sessions import routes_resources

    monkeypatch.setattr(routes_resources, "_SHELL_PROXY_TIMEOUT_S", 30.0)


@pytest.mark.asyncio
async def test_terminal_shell_rebuilds_the_runners_answer_from_expected_fields(
    client: httpx.AsyncClient,
    _generous_shell_proxy_timeout: None,
) -> None:
    """Extra fields are dropped and the name is cleaned again before it reaches the client."""
    fake_runner = _FakeRunnerClient(
        payload={
            "state": "busy",
            "foreground": "\x1b[31m/usr/bin/vim",
            "background_jobs": 2,
            "pids": [123],
            "rows": "900 1 900 900 S+ secret-tool",
        }
    )
    set_runner_router(_FakeRunnerRouter(fake_runner))  # type: ignore[arg-type]

    resp = await client.get(_SHELL_PATH)

    assert resp.status_code == 200
    assert resp.json() == {"state": "busy", "foreground": "vim", "background_jobs": 2}
    assert fake_runner.calls == [("GET", _SHELL_PATH)]


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "terminal_id",
    [
        "terminal_bash_s1%3Fpid%3D1",
        "bash_s1",
        "terminal_",
        "terminal_a%20b",
        "terminal_%E2%80%AEx",
        "terminal_" + "a" * 201,
    ],
    ids=["query", "no prefix", "empty name", "space", "bidi", "too long"],
)
async def test_terminal_shell_validates_the_terminal_id_before_calling_the_runner(
    client: httpx.AsyncClient, terminal_id: str
) -> None:
    fake_runner = _FakeRunnerClient(payload={"state": "idle"})
    set_runner_router(_FakeRunnerRouter(fake_runner))  # type: ignore[arg-type]

    resp = await client.get(
        f"/v1/sessions/{_SHELL_SESSION}/resources/terminals/{terminal_id}/shell"
    )

    assert resp.status_code == 404
    assert resp.json() == _TERMINAL_NOT_FOUND
    assert not fake_runner.calls


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("path", "runner_body"),
    [
        (_SHELL_PATH, {"error": {"code": "not_found", "message": "Terminal 'x' of conv_y gone"}}),
        (_SHELL_PATH, {"error": {"code": "not_found", "message": "Terminal not found"}}),
        (
            "/v1/sessions/5eca720dc2bc6cdc3a99028d7bd0f917/resources/terminals/terminal_bash_s1/shell",
            None,
        ),
    ],
    ids=["runner miss with detail", "runner miss", "unknown session"],
)
async def test_terminal_shell_answers_every_miss_with_the_same_404(
    client: httpx.AsyncClient,
    path: str,
    runner_body: dict[str, Any] | None,
    _generous_shell_proxy_timeout: None,
) -> None:
    responses = {path: (404, runner_body)} if runner_body is not None else None
    fake_runner = _FakeRunnerClient(responses=responses)
    set_runner_router(_FakeRunnerRouter(fake_runner))  # type: ignore[arg-type]

    resp = await client.get(path)

    assert resp.status_code == 404
    assert resp.json() == _TERMINAL_NOT_FOUND


_INSPECT_FAILED = '{"detail":"Couldn\'t inspect the terminal."}'
_CANT_INSPECT = (
    '{"error":{"code":"runner_unavailable",'
    '"message":"This session\'s runner can\'t inspect terminals."}}'
)


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("runner", "status", "body"),
    [
        (
            _FakeRunnerClient(status_code=500, payload={"error": {"message": "ps: 900 secret"}}),
            502,
            _INSPECT_FAILED,
        ),
        (
            _FakeRunnerClient(responses={_SHELL_PATH: (404, {"detail": "Not Found"})}),
            503,
            _CANT_INSPECT,
        ),
        (
            _FakeRunnerClient(exc=httpx.ConnectError("runner at 10.0.0.9 refused")),
            502,
            _INSPECT_FAILED,
        ),
    ],
    ids=["runner error", "older runner", "unreachable"],
)
async def test_terminal_shell_turns_runner_failures_into_fixed_messages(
    client: httpx.AsyncClient,
    runner: _FakeRunnerClient,
    status: int,
    body: str,
    _generous_shell_proxy_timeout: None,
) -> None:
    set_runner_router(_FakeRunnerRouter(runner))  # type: ignore[arg-type]

    resp = await client.get(_SHELL_PATH)

    assert (resp.status_code, resp.text) == (status, body)


class _SilentRunnerClient(_FakeRunnerClient):
    """A runner whose GET never answers and ignores its timeout, as over the runner tunnel."""

    async def get(
        self,
        url: str,
        *,
        params: dict[str, str] | None = None,
        timeout: float | None = None,
    ) -> httpx.Response:
        del params, timeout
        self.calls.append(("GET", url))
        await asyncio.Event().wait()
        raise AssertionError("unreachable")


@pytest.mark.asyncio
async def test_terminal_shell_answers_the_fixed_502_when_the_runner_never_answers(
    client: httpx.AsyncClient, monkeypatch: pytest.MonkeyPatch
) -> None:
    from omnigent.server.routes.sessions import routes_resources

    monkeypatch.setattr(routes_resources, "_SHELL_PROXY_TIMEOUT_S", 0.05)
    runner = _SilentRunnerClient()
    set_runner_router(_FakeRunnerRouter(runner))  # type: ignore[arg-type]

    resp = await asyncio.wait_for(client.get(_SHELL_PATH), timeout=5)

    assert (resp.status_code, resp.text) == (502, _INSPECT_FAILED)
    assert runner.calls == [("GET", _SHELL_PATH)]


class _UnroutableRunnerRouter(_FakeRunnerRouter):
    """A control route that fails before any runner is called, with ``error``."""

    def __init__(self, error: Exception) -> None:
        super().__init__(_FakeRunnerClient(exc=AssertionError("runner called")))
        self.error = error

    def client_for_session_control(
        self, conversation_id: str, *, conversation: Conversation | None = None
    ) -> _RoutedRunner:
        raise self.error


@pytest.mark.asyncio
async def test_terminal_shell_keeps_the_wrong_replica_signal_for_the_client_to_resend(
    app: FastAPI,
    client: httpx.AsyncClient,
    _generous_shell_proxy_timeout: None,
) -> None:
    from omnigent.errors import WrongReplicaError

    host_id = uuid.uuid4().hex
    wrong_replica = WrongReplicaError("host is on another replica", host_id=host_id)
    reached: list[WrongReplicaError] = []

    async def _handle_wrong_replica(request: Request, exc: Exception) -> JSONResponse:
        del request
        assert isinstance(exc, WrongReplicaError)
        reached.append(exc)
        return JSONResponse(status_code=exc.http_status, content={"host_id": exc.host_id})

    app.add_exception_handler(WrongReplicaError, _handle_wrong_replica)
    set_runner_router(_UnroutableRunnerRouter(wrong_replica))  # type: ignore[arg-type]

    resp = await client.get(_SHELL_PATH)

    # The very error, with its host, reaches the handler that tells the client where to resend.
    assert reached == [wrong_replica]
    assert resp.status_code == wrong_replica.http_status != 502
    assert resp.json() == {"host_id": wrong_replica.host_id}


@pytest.mark.asyncio
async def test_terminal_shell_tells_an_offline_runner_from_an_older_one(
    client: httpx.AsyncClient,
    _generous_shell_proxy_timeout: None,
) -> None:
    offline = OmnigentError("runner 'laptop' is offline", code=ErrorCode.RUNNER_UNAVAILABLE)
    set_runner_router(_UnroutableRunnerRouter(offline))  # type: ignore[arg-type]

    resp = await client.get(_SHELL_PATH)

    assert resp.status_code == 503
    assert resp.json() == {
        "error": {
            "code": "runner_unavailable",
            "message": "This session's runner isn't available right now.",
        }
    }


@pytest.mark.asyncio
async def test_terminal_shell_answers_a_malformed_runner_error_with_the_fixed_502(
    client: httpx.AsyncClient,
    _generous_shell_proxy_timeout: None,
) -> None:
    runner = _FakeRunnerClient(status_code=500, payload={"error": "ps failed at pid 900"})
    set_runner_router(_FakeRunnerRouter(runner))  # type: ignore[arg-type]

    resp = await client.get(_SHELL_PATH)

    assert resp.status_code == 502
    assert resp.json() == {"detail": "Couldn't inspect the terminal."}


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("level", "status"),
    [(None, 404), (LEVEL_READ, 403), (LEVEL_EDIT, 200), (LEVEL_OWNER, 200)],
    ids=["no access", "read only", "edit", "owner"],
)
async def test_terminal_shell_needs_the_access_that_closing_the_terminal_needs(
    runner_globals_reset: None,
    level: int | None,
    status: int,
    _generous_shell_proxy_timeout: None,
) -> None:
    del runner_globals_reset
    permissions = _StubPermissionStore()
    if level is not None:
        permissions.add_grant("alice@example.com", _SHELL_SESSION, level)
    application = _sessions_app(
        _ConversationStore(),
        auth_provider=UnifiedAuthProvider(source="header", local_single_user=False),
        permission_store=permissions,
    )
    runner = _FakeRunnerClient(payload={"state": "idle"})
    set_runner_router(_FakeRunnerRouter(runner))  # type: ignore[arg-type]
    async with httpx.AsyncClient(
        transport=httpx.ASGITransport(app=application), base_url="http://server"
    ) as client:
        resp = await client.get(_SHELL_PATH, headers={"X-Forwarded-Email": "alice@example.com"})

    assert resp.status_code == status, resp.text
    # A caller who can't close the terminal never reaches the runner.
    assert bool(runner.calls) == (status == 200)


_RUNNER_REFUSAL = "Path '/srv/cache/execroot' is outside this session's reach"


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("runner_status", "runner_code", "level", "status", "detail"),
    [
        # The owner sees the runner's own reason, naming the owner's paths.
        (403, "path_unreachable", LEVEL_OWNER, 403, _RUNNER_REFUSAL),
        # Anyone else sees the refusal, not where the folder leads.
        (
            403,
            "path_unreachable",
            LEVEL_EDIT,
            403,
            "This folder is outside what this session can open.",
        ),
        (400, "invalid_path", LEVEL_EDIT, 400, "This path leads outside the session's workspace."),
        (403, "permission_denied", LEVEL_EDIT, 403, "This path can't be opened in this session."),
        # Only the exact status and code pair is relayed; anything else is still a gateway failure.
        (403, "unrecognized_refusal", LEVEL_OWNER, 502, _RUNNER_REFUSAL),
        (500, "path_unreachable", LEVEL_OWNER, 502, _RUNNER_REFUSAL),
    ],
)
async def test_folder_listing_relays_the_runners_filesystem_refusals(
    runner_globals_reset: None,
    caplog: pytest.LogCaptureFixture,
    runner_status: int,
    runner_code: str,
    level: int,
    status: int,
    detail: str,
) -> None:
    del runner_globals_reset
    session_id = "79b22ebd2309e48fdeb450c65611d51b"
    permissions = _StubPermissionStore()
    permissions.add_grant("alice@example.com", session_id, level)
    listing = f"/v1/sessions/{session_id}/resources/environments/default/filesystem/bazel-out"
    refusal = (runner_status, {"error": {"code": runner_code, "message": _RUNNER_REFUSAL}})
    # The owner's listing may follow outward links; the runner answers either form the same way.
    fake_runner = _FakeRunnerClient(
        responses={
            f"{listing}?limit=1000&order=asc": refusal,
            f"{listing}?limit=1000&order=asc&scope=reach": refusal,
        }
    )
    set_runner_router(_FakeRunnerRouter(fake_runner))  # type: ignore[arg-type]
    app = _sessions_app(
        _ConversationStore(),
        auth_provider=UnifiedAuthProvider(source="header", local_single_user=False),
        permission_store=permissions,
    )
    with caplog.at_level(logging.WARNING):
        async with httpx.AsyncClient(
            transport=httpx.ASGITransport(app=app), base_url="http://server"
        ) as client:
            resp = await client.get(
                listing,
                params={"limit": "1000", "order": "asc"},
                headers={"X-Forwarded-Email": "alice@example.com"},
            )

    assert resp.status_code == status, resp.text
    assert resp.json() == {"detail": detail}
    # Only an answer reported as 502 is recorded; a relayed refusal isn't a failure.
    logged = [
        record
        for record in caplog.records
        if getattr(record, "event_name", None) == "runner_resource_read_failed"
    ]
    assert len(logged) == (1 if status == 502 else 0)


@pytest.mark.asyncio
async def test_routes_that_do_not_opt_in_still_report_a_runner_refusal_as_502(
    runner_globals_reset: None,
) -> None:
    """Only the folder listing relays the runner's refusals; other proxied reads keep their 502."""
    del runner_globals_reset
    session_id = "79b22ebd2309e48fdeb450c65611d51b"
    permissions = _StubPermissionStore()
    permissions.add_grant("alice@example.com", session_id, LEVEL_OWNER)
    refusal = {"error": {"code": "path_unreachable", "message": _RUNNER_REFUSAL}}
    set_runner_router(_FakeRunnerRouter(_FakeRunnerClient(payload=refusal, status_code=403)))  # type: ignore[arg-type]
    app = _sessions_app(
        _ConversationStore(),
        auth_provider=UnifiedAuthProvider(source="header", local_single_user=False),
        permission_store=permissions,
    )
    async with httpx.AsyncClient(
        transport=httpx.ASGITransport(app=app), base_url="http://server"
    ) as client:
        resp = await client.get(
            f"/v1/sessions/{session_id}/resources/environments/default/changes",
            headers={"X-Forwarded-Email": "alice@example.com"},
        )

    assert resp.status_code == 502, resp.text
    assert resp.json() == {"detail": _RUNNER_REFUSAL}


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("runner_status", "runner_body", "logged_code"),
    [
        (
            500,
            {"error": {"code": "git_status_failed", "message": _RUNNER_REFUSAL}},
            "git_status_failed",
        ),
        (500, "Internal Server Error", "non-JSON"),
        (422, {"detail": [{"loc": ["query", "limit"], "msg": _RUNNER_REFUSAL}]}, "untyped"),
        (500, {"error": {"code": "Path /srv/cache", "message": _RUNNER_REFUSAL}}, "unrecognized"),
        # No runner answered: none was found, or the request to it failed.
        (0, None, "no_runner"),
        (0, httpx.ConnectError(f"runner at {_RUNNER_REFUSAL} is offline"), "transport"),
    ],
)
async def test_folder_listing_logs_each_runner_answer_it_turns_into_502(
    runner_globals_reset: None,
    caplog: pytest.LogCaptureFixture,
    runner_status: int,
    runner_body: dict[str, Any] | str | Exception | None,
    logged_code: str,
) -> None:
    """Each 502 records the runner's status and error code, and nothing naming the path."""
    del runner_globals_reset
    session_id = "79b22ebd2309e48fdeb450c65611d51b"
    permissions = _StubPermissionStore()
    permissions.add_grant("alice@example.com", session_id, LEVEL_OWNER)
    listing = f"/v1/sessions/{session_id}/resources/environments/default/filesystem/bazel-out"
    runner_url = f"{listing}?limit=1000&order=asc&scope=reach"
    fake_runner: _FakeRunnerClient | None
    if isinstance(runner_body, str):
        fake_runner = _FakeRunnerClient(
            text_responses={
                runner_url: (runner_status, runner_body, {"content-type": "text/plain"})
            }
        )
    elif isinstance(runner_body, Exception):
        fake_runner = _FakeRunnerClient(exc=runner_body)
    elif runner_body is None:
        fake_runner = None  # the router finds no runner client
    else:
        fake_runner = _FakeRunnerClient(responses={runner_url: (runner_status, runner_body)})
    set_runner_router(_FakeRunnerRouter(fake_runner))  # type: ignore[arg-type]
    app = _sessions_app(
        _ConversationStore(),
        auth_provider=UnifiedAuthProvider(source="header", local_single_user=False),
        permission_store=permissions,
    )
    with caplog.at_level(logging.WARNING):
        async with httpx.AsyncClient(
            transport=httpx.ASGITransport(app=app), base_url="http://server"
        ) as client:
            resp = await client.get(
                listing,
                params={"limit": "1000", "order": "asc"},
                headers={"X-Forwarded-Email": "alice@example.com"},
            )

    assert resp.status_code == 502, resp.text
    if fake_runner is not None:
        assert fake_runner.calls, "the listing must reach the runner"
    logged = [
        record
        for record in caplog.records
        if getattr(record, "event_name", None) == "runner_resource_read_failed"
    ]
    assert len(logged) == 1
    record = logged[0]
    expected: dict[str, object] = {"http_status": runner_status, "runner_error_code": logged_code}
    if logged_code == "transport":
        expected["transport_error"] = "ConnectError"
    assert record.attributes == expected
    assert getattr(record, "session_id", None) == session_id
    for private in ("bazel-out", "/srv/cache", _RUNNER_REFUSAL):
        assert private not in record.getMessage()
        assert private not in str(record.attributes)
