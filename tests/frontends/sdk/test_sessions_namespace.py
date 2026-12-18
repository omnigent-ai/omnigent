"""Unit tests for :class:`omnigent_client._sessions.SessionsNamespace`.

Mocks at the HTTP transport boundary via :class:`httpx.MockTransport`,
using real types (``Session``, ``SessionEventInput``, the typed
``ServerStreamEvent`` union) throughout — per the project testing
guide, MagicMock is reserved for cases where a real type cannot be
constructed, and the SDK boundary types are all easy to construct.

What each test claims to prove (and what failure indicates):

* ``test_create_*``: that ``create()`` issues the right multipart
  request shape and round-trips the typed :class:`Session`. Failure
  means the request body is wrong (server rejects the upload) or the
  response decoder drops a field (e.g. ``runner_id``).
* ``test_get_*``: same for ``get()``.
* ``test_set_reasoning_effort_*``: that mutable reasoning-effort
  metadata is PATCHed through the sessions API rather than staying
  as a client-only cache.
* ``test_post_event_*`` / ``test_interrupt_*``: that ``post_event()``
  posts to the correct URL with the correct body, and that
  ``interrupt()`` sends the wire literal that the server's
  ``_INTERRUPT_TYPE`` matches. Failure means the cancel path is
  silently broken.
* ``test_stream_*``: that the SSE parser yields typed
  :data:`ServerStreamEvent` instances and that malformed/unknown
  payloads are skipped without aborting iteration. Failure means a
  schema drift between server and SDK silently drops events.
* ``test_*_404``: that the namespace propagates :class:`OmnigentError`
  for non-2xx responses; failure means errors are silently swallowed.
"""

from __future__ import annotations

import asyncio
import json
from collections.abc import AsyncIterator, Awaitable, Callable, Iterable
from typing import Any, Literal

import httpx
import pytest
from omnigent_client import OmnigentClient
from omnigent_client._errors import OmnigentError
from omnigent_client._sessions import (
    Session,
    SessionsNamespace,
)
from omnigent_client._timeouts import _HELD_INPUT_READ_TIMEOUT_S

from omnigent.server.routes._host_launch import _MAX_LAUNCH_TIMEOUT_S
from omnigent.server.schemas import (
    CompletedEvent,
    OutputTextDeltaEvent,
    SessionInputConsumedEvent,
    SessionStatusEvent,
)

# ── Helpers ───────────────────────────────────────────────────────────


def _make_namespace(
    handler: Callable[[httpx.Request], httpx.Response],
) -> tuple[SessionsNamespace, httpx.AsyncClient]:
    """
    Build a :class:`SessionsNamespace` wired to a mock HTTP transport.

    :param handler: Callable invoked for every request. Receives the
        :class:`httpx.Request` and returns an :class:`httpx.Response`.
    :returns: The namespace and the underlying client (caller closes
        the client in a teardown).
    """
    transport = httpx.MockTransport(handler)
    client = httpx.AsyncClient(transport=transport, base_url="http://srv")
    return SessionsNamespace(client, "http://srv"), client


def _format_sse_lines(events: Iterable[tuple[str, dict[str, Any] | str]]) -> bytes:
    """
    Render a sequence of (event_type, payload) into SSE wire bytes.

    Mirrors the server's ``_format_sse`` helper. The payload is JSON-
    encoded unless it's a string sentinel like ``"[DONE]"``, in which
    case it's emitted verbatim.

    :param events: Pairs of ``(event_type, payload)``. Payload is a
        dict for normal events or a string for the ``[DONE]``
        sentinel (in which case ``event_type`` is ignored — the
        server emits ``data: [DONE]`` without an ``event:`` line).
    :returns: SSE-framed bytes ready to feed into a mocked response.
    """
    parts: list[str] = []
    for event_type, payload in events:
        if isinstance(payload, str):
            # Terminal/[DONE] sentinel — no event: line.
            parts.append(f"data: {payload}\n\n")
        else:
            parts.append(f"event: {event_type}\ndata: {json.dumps(payload)}\n\n")
    return "".join(parts).encode("utf-8")


def _session_response_body(
    session_id: str = "conv_abc",
    agent_id: str = "ag_abc",
    status: str = "running",
    items: list[dict[str, Any]] | None = None,
) -> dict[str, Any]:
    """
    Build a minimal :class:`SessionResponse` JSON dict.

    :param session_id: Session id, e.g. ``"conv_abc"``.
    :param agent_id: Bound agent id, e.g. ``"ag_abc"``.
    :param status: Session status, e.g. ``"running"``.
    :param items: Committed items list, defaulting to empty.
    :returns: A dict matching the server's ``SessionResponse`` shape.
    """
    return {
        "id": session_id,
        "agent_id": agent_id,
        "status": status,
        "created_at": 1700000000,
        "updated_at": 1700000042,
        "items": items if items is not None else [],
    }


# ── create() ──────────────────────────────────────────────────────────


@pytest.mark.asyncio
async def test_create_posts_bundle_and_returns_typed_session() -> None:
    captured: dict[str, Any] = {}
    calls: list[str] = []

    def handler(request: httpx.Request) -> httpx.Response:
        calls.append(f"{request.method} {request.url.path}")
        if request.method == "POST":
            captured["url"] = str(request.url)
            captured["method"] = request.method
            captured["content_type"] = request.headers["content-type"]
            captured["body"] = request.content
            return httpx.Response(201, json={"session_id": "conv_abc"})
        if request.method == "GET":
            assert str(request.url) == "http://srv/v1/sessions/conv_abc"
            return httpx.Response(
                200,
                json=_session_response_body(status="idle") | {"runner_id": "runner_local_test"},
            )
        raise AssertionError(f"unexpected request: {request.method} {request.url}")

    ns, client = _make_namespace(handler)
    try:
        session = await ns.create(
            b"bundle-bytes",
            filename="agent.tar.gz",
            title="debug title",
            labels={"env": "test"},
            reasoning_effort="high",
        )
    finally:
        await client.aclose()

    # Wire shape: POST /v1/sessions with metadata + bundle parts,
    # then GET /v1/sessions/{id} because create returns only
    # {"session_id": ...}.
    assert calls == ["POST /v1/sessions", "GET /v1/sessions/conv_abc"]
    assert captured["method"] == "POST"
    assert captured["url"] == "http://srv/v1/sessions"
    assert str(captured["content_type"]).startswith("multipart/form-data; boundary=")
    body = bytes(captured["body"])
    assert b'name="metadata"' in body
    assert (
        b'{"title": "debug title", "labels": {"env": "test"}, "reasoning_effort": "high"}' in body
    )
    assert b'name="bundle"; filename="agent.tar.gz"' in body
    assert b"bundle-bytes" in body

    # Response is a real Session (not a dict), proving from_dict ran.
    assert isinstance(session, Session)
    assert session.id == "conv_abc"
    assert session.agent_id == "ag_abc"
    assert session.status == "idle"
    assert session.runner_id == "runner_local_test"


@pytest.mark.asyncio
async def test_create_with_empty_metadata_sends_json_object() -> None:
    captured: dict[str, Any] = {}

    def handler(request: httpx.Request) -> httpx.Response:
        if request.method == "POST":
            captured["body"] = request.content
            return httpx.Response(201, json={"session_id": "conv_abc"})
        return httpx.Response(200, json=_session_response_body(items=[]))

    ns, client = _make_namespace(handler)
    try:
        session = await ns.create(b"bundle-bytes")
    finally:
        await client.aclose()

    body = bytes(captured["body"])
    assert b'name="metadata"' in body
    assert b"{}" in body
    assert session.items == []


@pytest.mark.asyncio
async def test_create_404_raises_omnigent_error() -> None:
    def handler(request: httpx.Request) -> httpx.Response:
        return httpx.Response(
            404,
            json={"error": {"code": "not_found", "message": "no such agent"}},
        )

    ns, client = _make_namespace(handler)
    try:
        with pytest.raises(OmnigentError) as exc_info:
            await ns.create(b"bundle-bytes")
    finally:
        await client.aclose()

    # Server-supplied message must propagate verbatim — proves the
    # SDK isn't swallowing the body or substituting a generic string.
    assert "no such agent" in str(exc_info.value)


# ── get() ─────────────────────────────────────────────────────────────


@pytest.mark.asyncio
async def test_get_returns_typed_session() -> None:
    def handler(request: httpx.Request) -> httpx.Response:
        assert str(request.url) == "http://srv/v1/sessions/conv_abc"
        return httpx.Response(
            200,
            json=_session_response_body(items=[{"id": "msg_1", "type": "message"}])
            | {"sandbox_status": {"stage": "failed", "error": "Launch failed"}},
        )

    ns, client = _make_namespace(handler)
    try:
        session = await ns.get("conv_abc")
    finally:
        await client.aclose()

    assert isinstance(session, Session)
    # items round-trip as raw dicts (heterogeneous, intentionally
    # un-modeled per the namespace docstring).
    assert session.items == [{"id": "msg_1", "type": "message"}]
    assert session.updated_at == 1700000042
    assert session.sandbox_status == {"stage": "failed", "error": "Launch failed"}


@pytest.mark.asyncio
async def test_get_sends_only_the_parts_turned_off() -> None:
    """Each disabled part becomes ``include_<part>=false``; enabled parts send nothing,
    so a default call is unchanged and older servers, which ignore the flags, still work."""
    seen: list[dict[str, str]] = []

    def handler(request: httpx.Request) -> httpx.Response:
        seen.append(dict(request.url.params))
        return httpx.Response(200, json=_session_response_body(items=[]))

    ns, client = _make_namespace(handler)
    try:
        await ns.get("conv_abc")
        await ns.get("conv_abc", include_items=False)
        await ns.get("conv_abc", include_items=False, include_usage=False)
        await ns.get(
            "conv_abc",
            include_items=False,
            include_liveness=False,
            include_live_status=False,
            include_usage=False,
        )
    finally:
        await client.aclose()

    assert seen == [
        {},
        {"include_items": "false"},
        {"include_items": "false", "include_usage": "false"},
        {
            "include_items": "false",
            "include_liveness": "false",
            "include_live_status": "false",
            "include_usage": "false",
        },
    ]


@pytest.mark.asyncio
async def test_get_updated_at_defaults_to_none_when_omitted() -> None:
    """Older session responses without ``updated_at`` remain parseable."""

    def handler(request: httpx.Request) -> httpx.Response:
        del request
        payload = _session_response_body()
        payload.pop("updated_at")
        return httpx.Response(200, json=payload)

    ns, client = _make_namespace(handler)
    try:
        session = await ns.get("conv_abc")
    finally:
        await client.aclose()

    assert session.updated_at is None
    assert session.sandbox_status is None


@pytest.mark.asyncio
async def test_get_parses_agent_name() -> None:
    def handler(request: httpx.Request) -> httpx.Response:
        return httpx.Response(
            200,
            json=_session_response_body() | {"agent_name": "claude-native-ui"},
        )

    ns, client = _make_namespace(handler)
    try:
        session = await ns.get("conv_abc")
    finally:
        await client.aclose()

    # Proves Session.from_dict parses `agent_name` through — the REPL
    # uses it to refresh the displayed agent after an in-place switch.
    # A silent drop here would leave it at the None default and the
    # toolbar stuck on the launch-time agent.
    assert session.agent_name == "claude-native-ui"


@pytest.mark.asyncio
async def test_get_agent_name_defaults_to_none_when_omitted() -> None:
    def handler(request: httpx.Request) -> httpx.Response:
        # Old servers omit agent_name from the payload entirely.
        return httpx.Response(200, json=_session_response_body())

    ns, client = _make_namespace(handler)
    try:
        session = await ns.get("conv_abc")
    finally:
        await client.aclose()

    # None (not "" or a KeyError) is the contract for old servers —
    # the REPL's hydrate keeps its launch-time name on None.
    assert session.agent_name is None


@pytest.mark.asyncio
async def test_get_sends_no_snapshot_params_by_default() -> None:
    """A default fetch keeps the request it has always sent.

    The server's own defaults are the full snapshot, so sending the flags
    explicitly would be noise, and an older server that predates one of
    them would see an unknown query parameter.
    """
    captured: dict[str, Any] = {}

    def handler(request: httpx.Request) -> httpx.Response:
        captured["url"] = str(request.url)
        return httpx.Response(200, json=_session_response_body())

    ns, client = _make_namespace(handler)
    try:
        session = await ns.get("conv_abc")
    finally:
        await client.aclose()

    assert captured["url"] == "http://srv/v1/sessions/conv_abc"
    assert session.items_included is True
    assert session.usage_included is True


@pytest.mark.asyncio
async def test_get_serializes_lightweight_snapshot_flags() -> None:
    """Each non-default flag reaches the server as its query parameter."""
    captured: dict[str, Any] = {}

    def handler(request: httpx.Request) -> httpx.Response:
        captured["params"] = dict(request.url.params)
        return httpx.Response(200, json=_session_response_body())

    ns, client = _make_namespace(handler)
    try:
        await ns.get(
            "conv_abc",
            include_items=False,
            include_liveness=False,
            include_usage=False,
            refresh_state=True,
        )
    finally:
        await client.aclose()

    assert captured["params"] == {
        "include_items": "false",
        "include_liveness": "false",
        "include_usage": "false",
        "refresh_state": "true",
    }


@pytest.mark.asyncio
async def test_get_reduced_snapshot_reports_excluded_data_as_unknown() -> None:
    """Excluded usage is not zero spend, and excluded liveness is not offline.

    A poller that read the reduced snapshot's blanks as measurements would
    report a session as costing nothing and its runner as down, which is
    the failure this distinction exists to prevent.
    """

    def handler(request: httpx.Request) -> httpx.Response:
        del request
        payload = _session_response_body()
        # What the server sends back for include_usage=false,
        # include_liveness=false: null fields plus the usage indicator.
        # host_resumable is read from the host store, not the liveness
        # lookup, so the server still sends a bool for it here.
        payload.update(
            {
                "runner_online": None,
                "host_online": None,
                "host_resumable": False,
                "total_cost_usd": None,
                "usage_by_model": None,
                "usage_included": False,
            }
        )
        return httpx.Response(200, json=payload)

    ns, client = _make_namespace(handler)
    try:
        session = await ns.get(
            "conv_abc",
            include_items=False,
            include_liveness=False,
            include_usage=False,
        )
    finally:
        await client.aclose()

    assert session.usage_included is False
    assert session.total_cost_usd is None
    assert session.usage_by_model is None
    assert session.runner_online is None
    assert session.host_online is None
    assert session.host_resumable is False
    # The server returns [] for an excluded transcript too, so the flag is
    # the only thing separating "not asked for" from "none committed".
    assert session.items == []
    assert session.items_included is False


@pytest.mark.asyncio
async def test_get_full_snapshot_keeps_measured_zero_and_offline() -> None:
    """The counterpart: a measured 0.0 and a real ``False`` survive parsing."""

    def handler(request: httpx.Request) -> httpx.Response:
        del request
        payload = _session_response_body()
        payload.update(
            {
                "runner_online": False,
                "host_online": True,
                "host_resumable": False,
                "total_cost_usd": 0.0,
                "usage_by_model": {"claude-sonnet-4-6": {"input_tokens": 12000}},
                "usage_included": True,
            }
        )
        return httpx.Response(200, json=payload)

    ns, client = _make_namespace(handler)
    try:
        session = await ns.get("conv_abc")
    finally:
        await client.aclose()

    assert session.usage_included is True
    assert session.total_cost_usd == 0.0
    assert session.usage_by_model == {"claude-sonnet-4-6": {"input_tokens": 12000}}
    assert session.runner_online is False
    assert session.host_online is True
    assert session.host_resumable is False


@pytest.mark.asyncio
async def test_get_usage_included_defaults_to_true_on_older_servers() -> None:
    """A server predating the indicator always aggregated usage."""

    def handler(request: httpx.Request) -> httpx.Response:
        del request
        payload = _session_response_body()
        payload["total_cost_usd"] = 1.25
        return httpx.Response(200, json=payload)

    ns, client = _make_namespace(handler)
    try:
        session = await ns.get("conv_abc")
    finally:
        await client.aclose()

    assert session.usage_included is True
    assert session.total_cost_usd == 1.25


@pytest.mark.asyncio
async def test_patch_snapshot_reports_items_as_excluded() -> None:
    """A PATCH response's empty ``items`` is not evidence of an empty transcript.

    ``PATCH /v1/sessions/{id}`` always builds its snapshot without the
    items read, so a caller that trusted the empty list would conclude a
    session with committed history has none.
    """

    def handler(request: httpx.Request) -> httpx.Response:
        del request
        return httpx.Response(200, json=_session_response_body())

    ns, client = _make_namespace(handler)
    try:
        session = await ns.set_archived("conv_abc", archived=True)
    finally:
        await client.aclose()

    assert session.items == []
    assert session.items_included is False


# ── bind_runner() ────────────────────────────────────────────────────


@pytest.mark.asyncio
async def test_bind_runner_patches_runner_id_and_returns_snapshot() -> None:
    captured: dict[str, Any] = {}

    def handler(request: httpx.Request) -> httpx.Response:
        captured["url"] = str(request.url)
        captured["method"] = request.method
        captured["body"] = json.loads(request.content.decode())
        return httpx.Response(
            200,
            json=_session_response_body(status="idle") | {"runner_id": "runner_local_test"},
        )

    ns, client = _make_namespace(handler)
    try:
        session = await ns.bind_runner(
            "conv_abc",
            runner_id="runner_local_test",
        )
    finally:
        await client.aclose()

    assert captured == {
        "url": "http://srv/v1/sessions/conv_abc",
        "method": "PATCH",
        "body": {"runner_id": "runner_local_test"},
    }
    assert session.runner_id == "runner_local_test"


@pytest.mark.asyncio
async def test_bind_runner_400_raises_omnigent_error() -> None:
    def handler(request: httpx.Request) -> httpx.Response:
        return httpx.Response(
            400,
            json={"error": {"code": "invalid_input", "message": "runner is offline"}},
        )

    ns, client = _make_namespace(handler)
    try:
        with pytest.raises(OmnigentError) as exc_info:
            await ns.bind_runner("conv_abc", runner_id="runner_offline")
    finally:
        await client.aclose()

    assert "runner is offline" in str(exc_info.value)


# ── set_reasoning_effort() ───────────────────────────────────────────


@pytest.mark.asyncio
async def test_set_reasoning_effort_patches_metadata_and_returns_snapshot() -> None:
    captured: dict[str, Any] = {}

    def handler(request: httpx.Request) -> httpx.Response:
        captured["url"] = str(request.url)
        captured["method"] = request.method
        captured["body"] = json.loads(request.content.decode())
        return httpx.Response(
            200,
            json=_session_response_body(status="idle") | {"reasoning_effort": "high"},
        )

    ns, client = _make_namespace(handler)
    try:
        session = await ns.set_reasoning_effort(
            "conv_abc",
            reasoning_effort="high",
        )
    finally:
        await client.aclose()

    assert captured == {
        "url": "http://srv/v1/sessions/conv_abc",
        "method": "PATCH",
        "body": {"reasoning_effort": "high"},
    }
    assert session.reasoning_effort == "high"


@pytest.mark.asyncio
async def test_set_reasoning_effort_none_sends_clear_alias() -> None:
    captured: dict[str, Any] = {}

    def handler(request: httpx.Request) -> httpx.Response:
        captured["body"] = json.loads(request.content.decode())
        return httpx.Response(200, json=_session_response_body(status="idle"))

    ns, client = _make_namespace(handler)
    try:
        session = await ns.set_reasoning_effort(
            "conv_abc",
            reasoning_effort=None,
        )
    finally:
        await client.aclose()

    assert captured["body"] == {"reasoning_effort": "default"}
    assert session.reasoning_effort is None


# ── set_archived() ───────────────────────────────────────────────────


@pytest.mark.asyncio
async def test_set_archived_patches_and_returns_snapshot() -> None:
    captured: dict[str, Any] = {}

    def handler(request: httpx.Request) -> httpx.Response:
        captured["url"] = str(request.url)
        captured["method"] = request.method
        captured["body"] = json.loads(request.content.decode())
        return httpx.Response(
            200,
            json=_session_response_body(status="idle") | {"archived": True},
        )

    ns, client = _make_namespace(handler)
    try:
        session = await ns.set_archived("conv_abc", archived=True)
    finally:
        await client.aclose()

    # The wire call must be a PATCH carrying exactly {"archived": true};
    # a wrong path/method/body would fail to archive server-side.
    assert captured == {
        "url": "http://srv/v1/sessions/conv_abc",
        "method": "PATCH",
        "body": {"archived": True},
    }
    # Proves Session.from_dict parses the new `archived` field through —
    # if it didn't, this would be the False default and pass silently.
    assert session.archived is True


@pytest.mark.asyncio
async def test_set_archived_unarchive_sends_false() -> None:
    captured: dict[str, Any] = {}

    def handler(request: httpx.Request) -> httpx.Response:
        captured["body"] = json.loads(request.content.decode())
        return httpx.Response(
            200,
            json=_session_response_body(status="idle") | {"archived": False},
        )

    ns, client = _make_namespace(handler)
    try:
        session = await ns.set_archived("conv_abc", archived=False)
    finally:
        await client.aclose()

    # Unarchive sends the explicit false (not an omitted/clear alias) so
    # the server flips the flag back rather than leaving it unchanged.
    assert captured["body"] == {"archived": False}
    assert session.archived is False


# ── post_event / interrupt ────────────────────────────────────────────


@pytest.mark.asyncio
async def test_post_event_posts_body_to_events_url() -> None:
    captured: dict[str, Any] = {}

    def handler(request: httpx.Request) -> httpx.Response:
        captured["url"] = str(request.url)
        captured["body"] = json.loads(request.content.decode())
        return httpx.Response(202, json={"queued": True, "item_id": "ci_123"})

    ns, client = _make_namespace(handler)
    event = {"type": "message", "data": {"role": "user", "content": []}}
    try:
        ack = await ns.post_event("conv_abc", event)
    finally:
        await client.aclose()

    assert captured["url"] == "http://srv/v1/sessions/conv_abc/events"
    assert captured["body"] == event
    assert ack == {"queued": True, "item_id": "ci_123"}


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("client_timeout", "expected_read"),
    [(None, _HELD_INPUT_READ_TIMEOUT_S), (5.0, 5.0)],
    ids=["default-waits-out-a-held-input", "caller-timeout-wins"],
)
async def test_post_event_waits_out_a_held_input_unless_the_caller_set_a_timeout(
    client_timeout: float | None, expected_read: float
) -> None:
    """The server holds an input while the session's runner reconnects or is relaunched."""
    captured: dict[str, Any] = {}

    def handler(request: httpx.Request) -> httpx.Response:
        captured["timeout"] = request.extensions["timeout"]
        return httpx.Response(202, json={"queued": True, "item_id": "ci_123"})

    options = {} if client_timeout is None else {"timeout": client_timeout}
    event = {"type": "message", "data": {"role": "user", "content": []}}
    async with OmnigentClient(
        "http://srv", transport=httpx.MockTransport(handler), **options
    ) as client:
        await client.sessions.post_event("conv_abc", event)
        ordinary = client._http.timeout

    ordinary_s = 30.0 if client_timeout is None else client_timeout
    assert captured["timeout"] == {
        "connect": ordinary_s,
        "read": expected_read,
        "write": ordinary_s,
        "pool": ordinary_s,
    }
    assert ordinary.read == ordinary_s


def test_the_held_input_wait_outlasts_the_servers_holds() -> None:
    """The SDK's bound stays above each way the server holds a posted input."""
    from omnigent.server.managed_hosts import MANAGED_LAUNCH_RENDEZVOUS_TIMEOUT_S
    from omnigent.server.routes._sessions.common import (
        _HOST_LAUNCH_RESULT_TIMEOUT_S,
        _HOST_RECONNECT_GRACE_S,
    )
    from omnigent.server.routes.sessions.routes_events import _relaunch_connect_timeout_s

    runner_wait = max(_relaunch_connect_timeout_s(acknowledged=True), _HOST_RECONNECT_GRACE_S)
    relaunch = _HOST_LAUNCH_RESULT_TIMEOUT_S + _relaunch_connect_timeout_s(acknowledged=True)
    assert runner_wait + relaunch < _HELD_INPUT_READ_TIMEOUT_S
    assert _HELD_INPUT_READ_TIMEOUT_S > MANAGED_LAUNCH_RENDEZVOUS_TIMEOUT_S
    # Minutes, not an hour: a hung server still surfaces.
    assert _HELD_INPUT_READ_TIMEOUT_S < 600


@pytest.mark.asyncio
async def test_resolve_elicitation_posts_result_to_resolve_url() -> None:
    """
    ``resolve_elicitation`` POSTs the bare MCP ``ElicitationResult``
    body to the elicitation's dedicated resolve URL — the
    elicitation id rides in the URL path, not the body (URL-based
    elicitation). Asserting the exact URL guards against the verdict
    regressing back to a generic ``approval`` event on ``/events``.
    """
    captured: dict[str, Any] = {}

    def handler(request: httpx.Request) -> httpx.Response:
        captured["url"] = str(request.url)
        captured["body"] = json.loads(request.content.decode())
        return httpx.Response(202, json={"queued": False})

    ns, client = _make_namespace(handler)
    try:
        ack = await ns.resolve_elicitation("conv_abc", "elicit_xyz", {"action": "accept"})
    finally:
        await client.aclose()

    assert captured["url"] == ("http://srv/v1/sessions/conv_abc/elicitations/elicit_xyz/resolve")
    assert captured["body"] == {"action": "accept"}
    assert ack == {"queued": False}


@pytest.mark.asyncio
async def test_interrupt_posts_interrupt_event_literal() -> None:
    captured: dict[str, Any] = {}

    def handler(request: httpx.Request) -> httpx.Response:
        captured["body"] = json.loads(request.content.decode())
        return httpx.Response(202, json={"queued": False})

    ns, client = _make_namespace(handler)
    try:
        await ns.interrupt("conv_abc")
    finally:
        await client.aclose()

    # The literal "interrupt" must match the server's _INTERRUPT_TYPE
    # constant. If this drifts the server treats it as an unknown
    # event type and returns 400 — the test catches the drift here.
    assert captured["body"] == {"type": "interrupt", "data": {}}


@pytest.mark.asyncio
async def test_post_event_404_raises() -> None:
    def handler(request: httpx.Request) -> httpx.Response:
        return httpx.Response(
            404,
            json={"error": {"code": "not_found", "message": "no session"}},
        )

    ns, client = _make_namespace(handler)
    try:
        with pytest.raises(OmnigentError):
            await ns.post_event("conv_x", {"type": "message", "data": {}})
    finally:
        await client.aclose()


# ── stream() ──────────────────────────────────────────────────────────


def _completed_response_dict(
    response_id: str = "resp_1",
    status: str = "completed",
) -> dict[str, Any]:
    """
    Build a minimal :class:`ResponseObject` JSON dict for use in the
    typed terminal event payload.

    :param response_id: Response id, e.g. ``"resp_1"``.
    :param status: Status string, e.g. ``"completed"``.
    :returns: Dict matching the server's ``ResponseObject`` shape's
        required fields.
    """
    return {
        "id": response_id,
        "status": status,
        "model": "test-model",
        "created_at": 1700000000,
    }


@pytest.mark.asyncio
async def test_stream_yields_typed_events_in_order() -> None:
    payloads: list[tuple[str, dict[str, Any] | str]] = [
        (
            "session.status",
            {
                "type": "session.status",
                "conversation_id": "conv_abc",
                "status": "running",
            },
        ),
        (
            "response.output_text.delta",
            {"type": "response.output_text.delta", "delta": "Hello "},
        ),
        (
            "response.output_text.delta",
            {"type": "response.output_text.delta", "delta": "world"},
        ),
        (
            "response.completed",
            {
                "type": "response.completed",
                "response": _completed_response_dict(),
            },
        ),
        ("done", "[DONE]"),
    ]

    def handler(request: httpx.Request) -> httpx.Response:
        assert str(request.url) == "http://srv/v1/sessions/conv_abc/stream"
        return httpx.Response(
            200,
            content=_format_sse_lines(payloads),
            headers={"content-type": "text/event-stream"},
        )

    ns, client = _make_namespace(handler)
    try:
        events = [event async for event in ns.stream("conv_abc")]
    finally:
        await client.aclose()

    # 4 well-formed events; [DONE] terminates without yielding.
    # If 3, the terminal event was lost — likely the [DONE] handling
    # regressed and short-circuited the previous event.
    # If 5, [DONE] was yielded as an event — adapter would have raised
    # but the caller would still see a count mismatch.
    assert len(events) == 4

    # Real types — proves the TypeAdapter dispatched on the
    # discriminator field. If isinstance fails here, the typed-union
    # validation regressed and downstream consumers would break.
    assert isinstance(events[0], SessionStatusEvent)
    assert events[0].status == "running"
    assert isinstance(events[1], OutputTextDeltaEvent)
    assert events[1].delta == "Hello "
    assert isinstance(events[3], CompletedEvent)
    assert events[3].response.id == "resp_1"


@pytest.mark.asyncio
async def test_stream_skips_malformed_and_unknown_events() -> None:
    payloads: list[tuple[str, dict[str, Any] | str]] = [
        # Unknown discriminator — should be logged and skipped.
        (
            "made.up.event",
            {"type": "made.up.event", "data": "ignored"},
        ),
        # Well-formed event after the bad one — must still be yielded.
        (
            "response.output_text.delta",
            {"type": "response.output_text.delta", "delta": "ok"},
        ),
        ("done", "[DONE]"),
    ]
    # Inject a raw malformed line directly between the two real
    # events to also cover the JSON-decode failure path.
    raw = b"event: made.up.event\ndata: not-json{{{\n\n" + _format_sse_lines(payloads)

    def handler(request: httpx.Request) -> httpx.Response:
        return httpx.Response(
            200,
            content=raw,
            headers={"content-type": "text/event-stream"},
        )

    ns, client = _make_namespace(handler)
    try:
        events = [event async for event in ns.stream("conv_abc")]
    finally:
        await client.aclose()

    # Exactly one event survives — the well-formed
    # OutputTextDeltaEvent. If 0, the adapter is too strict and a
    # malformed event is killing the iteration. If 2+, an unknown
    # event leaked through, indicating the discriminator validation
    # was bypassed.
    assert len(events) == 1
    assert isinstance(events[0], OutputTextDeltaEvent)
    assert events[0].delta == "ok"


@pytest.mark.asyncio
async def test_stream_404_raises_before_first_yield() -> None:
    def handler(request: httpx.Request) -> httpx.Response:
        return httpx.Response(
            404,
            json={"error": {"code": "not_found", "message": "no session"}},
        )

    ns, client = _make_namespace(handler)
    try:
        with pytest.raises(OmnigentError):
            async for _ in ns.stream("conv_missing"):
                pytest.fail("Should have raised before yielding any event")
    finally:
        await client.aclose()


# ── full session lifecycle ────────────────────────────────────────────


@pytest.mark.asyncio
async def test_sdk_full_session_lifecycle_with_reconnect() -> None:
    """
    Drive the SDK through the 4-step lifecycle a real client follows.

    1. Create a new session.
    2. Subscribe to the live stream.
    3. Send a message; the stream emits
       :class:`SessionInputConsumedEvent` echoing the user input and
       an :class:`OutputTextDeltaEvent` + :class:`CompletedEvent`
       with the assistant's reply.
    4. Disconnect from the stream. GET the session snapshot to
       confirm the assistant text persisted. Subscribe again, send a
       follow-up, see the new response. After the second turn the
       snapshot must include BOTH assistant messages in order
       (history persistence invariant).

    Asserts the SDK / server contract surfaces the live stream and
    the durable snapshot as the same data viewed differently:
    everything observed live during turn 1 is still visible after
    turn 2 via GET, plus turn 2's response on top.

    Production breakage that causes this test to fail:

    * ``SessionsNamespace.create`` drops the returned session id, so
      subsequent calls target the wrong path. Caught by the
      MockTransport's URL assertions.
    * ``SessionsNamespace.stream`` short-circuits before terminal
      event or fails to dispatch on the discriminator (events arrive
      as raw dicts, not typed). Caught by the ``isinstance`` checks
      on observed events.
    * ``SessionsNamespace.get`` returns a session whose ``items``
      don't preserve turn-1 history after turn 2 completes. Caught
      by the final cross-stream / snapshot equality assertion.
    """
    # State the mock server holds across the test. The handler
    # mutates these to simulate server-side persistence.
    session_id = "conv_lifecycle"
    agent_id = "ag_lifecycle"
    # Items committed to history (in the server's view). turn 1 sets
    # the user message + assistant reply; turn 2 appends another pair.
    history: list[dict[str, Any]] = []
    # Pop-one queue of canned SSE payload sequences, one per stream
    # subscribe. After step 3 the SDK disconnects and resubscribes,
    # so we need two SSE scripts.
    sse_scripts: list[list[tuple[str, dict[str, Any] | str]]] = []
    # The sequence of POSTs the SDK issued, for assertion.
    posted_events: list[dict[str, Any]] = []

    def handler(request: httpx.Request) -> httpx.Response:
        """
        Stand in for the full ``/v1/sessions`` surface.

        Dispatches on method + path:

        * POST /v1/sessions → create the session, seed history.
        * GET  /v1/sessions/{id} → return snapshot of ``history``.
        * GET  /v1/sessions/{id}/stream → consume one sse_scripts entry.
        * POST /v1/sessions/{id}/events → record the event, mutate
          history with the user message immediately so the GET in
          step 4 matches what the live stream's ``session.input.
          consumed`` echo reported.

        :param request: The incoming :class:`httpx.Request`.
        :returns: A typed :class:`httpx.Response`.
        """
        url = str(request.url)
        method = request.method
        if method == "POST" and url == "http://srv/v1/sessions":
            return httpx.Response(201, json={"session_id": session_id})
        if method == "GET" and url == f"http://srv/v1/sessions/{session_id}":
            return httpx.Response(
                200,
                json=_session_response_body(
                    session_id=session_id,
                    agent_id=agent_id,
                    status="idle",
                    items=list(history),
                ),
            )
        if method == "GET" and url == f"http://srv/v1/sessions/{session_id}/stream":
            assert sse_scripts, (
                "stream subscription opened but no scripted SSE "
                "sequence remains — SDK opened more streams than the "
                "test prepared. The test specifies exactly two "
                "subscribe calls (one per turn)."
            )
            return httpx.Response(
                200,
                content=_format_sse_lines(sse_scripts.pop(0)),
                headers={"content-type": "text/event-stream"},
            )
        if method == "POST" and url == f"http://srv/v1/sessions/{session_id}/events":
            body = json.loads(request.content.decode())
            posted_events.append(body)
            # Persist the user input synchronously so the subsequent
            # GET sees it — matches the real server, which writes the
            # queued item before responding 202.
            if body.get("type") == "message":
                history.append({"type": "message", "data": body["data"]})
            return httpx.Response(202, json={"queued": True})
        raise AssertionError(
            f"Unexpected request: {method} {url} (body={request.content!r})",
        )

    # ── Script the SSE bodies for both turns ──────────────────────
    #
    # Turn 1: session.input.consumed (the server echoes the user
    # input as it materializes into history), then a single delta,
    # then the terminal response.completed.
    turn1_consumed_payload: dict[str, Any] = {
        "type": "session.input.consumed",
        "data": {
            "item_id": "ci_t1",
            "type": "message",
            "data": {
                "role": "user",
                "content": [{"type": "input_text", "text": "Hello 1"}],
            },
        },
    }
    turn1_assistant_text = "Hi there from turn 1"
    sse_scripts.append(
        [
            (
                "session.input.consumed",
                turn1_consumed_payload,
            ),
            (
                "response.output_text.delta",
                {
                    "type": "response.output_text.delta",
                    "delta": turn1_assistant_text,
                },
            ),
            (
                "response.completed",
                {
                    "type": "response.completed",
                    "response": _completed_response_dict(response_id="resp_t1"),
                },
            ),
            ("done", "[DONE]"),
        ],
    )
    turn2_assistant_text = "Reply to turn 2"
    sse_scripts.append(
        [
            (
                "session.input.consumed",
                {
                    "type": "session.input.consumed",
                    "data": {
                        "item_id": "ci_t2",
                        "type": "message",
                        "data": {
                            "role": "user",
                            "content": [{"type": "input_text", "text": "Hello 2"}],
                        },
                    },
                },
            ),
            (
                "response.output_text.delta",
                {
                    "type": "response.output_text.delta",
                    "delta": turn2_assistant_text,
                },
            ),
            (
                "response.completed",
                {
                    "type": "response.completed",
                    "response": _completed_response_dict(response_id="resp_t2"),
                },
            ),
            ("done", "[DONE]"),
        ],
    )

    ns, client = _make_namespace(handler)
    try:
        # ── Step 1: Create ────────────────────────────────────────
        session = await ns.create(b"bundle-bytes")
        # The SDK retains the durable id used by every subsequent
        # call; if create() dropped it, the URL assertions in the
        # handler would fire on the next request.
        assert session.id == session_id

        # ── Steps 2 + 3: Subscribe, send, observe turn 1 ─────────
        #
        # Open the stream FIRST (the new pub-sub model drops events
        # published before any subscriber connects, so subscribe
        # must precede post_event for the test to be valid).
        stream_iter_1 = ns.stream(session_id).__aiter__()

        # Issue the user message after the subscriber is connected.
        # In production this is racy, but with MockTransport the
        # entire stream body is prebuffered so ordering of the
        # handler dispatch doesn't matter — what matters for this
        # test is asserting the SDK's behavior end-to-end.
        await ns.post_event(
            session_id,
            {
                "type": "message",
                "data": {
                    "role": "user",
                    "content": [{"type": "input_text", "text": "Hello 1"}],
                },
            },
        )

        turn1_events = []
        async for event in stream_iter_1:
            turn1_events.append(event)

        # Append the assistant reply to the server's history at the
        # point the turn terminates. The real server persists it via
        # ``conv_store.append`` after the workflow's
        # response.completed fires — same observable result.
        history.append(
            {
                "type": "message",
                "data": {
                    "role": "assistant",
                    "content": [
                        {"type": "output_text", "text": turn1_assistant_text},
                    ],
                },
            },
        )

        # Turn 1 stream invariants. If any of these fail, the SDK
        # isn't surfacing the live shape the spec advertises.
        consumed_events_1 = [e for e in turn1_events if isinstance(e, SessionInputConsumedEvent)]
        assert len(consumed_events_1) == 1, (
            f"Turn 1 emitted {len(consumed_events_1)} "
            f"session.input.consumed events, expected 1. The event "
            f"is the SDK's signal that the user input was accepted "
            f"into history; missing it means callers can't tell "
            f"when their input is live."
        )
        assert consumed_events_1[0].data.data["content"][0]["text"] == "Hello 1", (
            "The consumed event must echo the exact user text the "
            "SDK posted. Mismatch indicates the SessionInputConsumed "
            "decoder dropped fields from the nested data payload."
        )
        # Concatenated delta text equals the assistant's full reply.
        turn1_text = "".join(e.delta for e in turn1_events if isinstance(e, OutputTextDeltaEvent))
        assert turn1_text == turn1_assistant_text, (
            f"Turn 1 delta-text concat = {turn1_text!r}; expected "
            f"{turn1_assistant_text!r}. A mismatch indicates either "
            f"a missed delta or duplicate yielding."
        )
        # Stream observed exactly one terminal event in turn 1.
        completed_1 = [e for e in turn1_events if isinstance(e, CompletedEvent)]
        assert len(completed_1) == 1
        assert completed_1[0].response.id == "resp_t1"

        # ── Step 4a: Disconnect (implicit — the async-for exited) ──
        #
        # The SDK's stream() generator's finally would have closed
        # the underlying httpx response; we've left the loop, so
        # there's no further reading.

        # ── Step 4b: GET snapshot mid-flight ──────────────────────
        snapshot_after_turn_1 = await ns.get(session_id)
        # History contains the user message + the assistant reply
        # from turn 1. The exact two-item set is what step 4's final
        # equality check will compare against post-turn-2.
        post_turn_1_items = list(snapshot_after_turn_1.items)
        assert len(post_turn_1_items) == 2, (
            f"Snapshot after turn 1 has {len(post_turn_1_items)} "
            f"items, expected 2 (user + assistant). If 0/1, the "
            f"SDK is dropping history fields from the snapshot "
            f"decode; if 3+, server-side dedup regressed."
        )
        # The assistant text recorded in history matches the live
        # stream's delta concat — proves the live + durable views
        # are the same data.
        assistant_item = post_turn_1_items[1]
        assert assistant_item["data"]["content"][0]["text"] == turn1_assistant_text, (
            "The assistant text returned by GET must match the live "
            "stream's delta concat. If they diverge, the SDK's view "
            "of history is inconsistent with what it just observed."
        )

        # ── Step 4c: Resubscribe + second turn ────────────────────
        stream_iter_2 = ns.stream(session_id).__aiter__()
        await ns.post_event(
            session_id,
            {
                "type": "message",
                "data": {
                    "role": "user",
                    "content": [{"type": "input_text", "text": "Hello 2"}],
                },
            },
        )
        turn2_events = []
        async for event in stream_iter_2:
            turn2_events.append(event)

        history.append(
            {
                "type": "message",
                "data": {
                    "role": "assistant",
                    "content": [
                        {"type": "output_text", "text": turn2_assistant_text},
                    ],
                },
            },
        )

        turn2_text = "".join(e.delta for e in turn2_events if isinstance(e, OutputTextDeltaEvent))
        assert turn2_text == turn2_assistant_text, (
            f"Turn 2 delta-text concat = {turn2_text!r}; expected "
            f"{turn2_assistant_text!r}. A mismatch indicates the "
            f"second subscribe didn't get a fresh stream cleanly."
        )

        # ── Step 4d: Final GET — both turns persist in order ──────
        final_snapshot = await ns.get(session_id)
        final_items = list(final_snapshot.items)
        # 4 items: user1, assistant1, user2, assistant2.
        assert len(final_items) == 4, (
            f"Final snapshot has {len(final_items)} items, "
            f"expected 4. If <4, an item from one of the turns "
            f"vanished; if >4, the SDK is duplicating items "
            f"across the reconnect."
        )
        # Order check — the assistant message from turn 1 must
        # appear BEFORE turn 2's items. This is the history-
        # persistence invariant the spec promises: clients can
        # always reconstruct full session state via GET, even
        # across stream disconnects.
        assert final_items[1]["data"]["content"][0]["text"] == turn1_assistant_text
        assert final_items[3]["data"]["content"][0]["text"] == turn2_assistant_text

        # ── Cross-check: stream-1 view ⊆ final history ────────────
        # The user-facing invariant for step 4's final assertion:
        # everything the client saw live during turn 1 still appears
        # in the post-turn-2 snapshot. The assistant text from
        # turn 1 is the strongest evidence — its presence proves
        # durable replay is consistent with what was streamed live.
        live_turn_1_text = "".join(
            e.delta for e in turn1_events if isinstance(e, OutputTextDeltaEvent)
        )
        snapshot_texts = [
            item["data"]["content"][0]["text"]
            for item in final_items
            if item.get("type") == "message" and item["data"].get("role") == "assistant"
        ]
        assert live_turn_1_text in snapshot_texts, (
            f"Turn 1 assistant text {live_turn_1_text!r} (observed "
            f"live) is missing from final snapshot's assistant "
            f"messages {snapshot_texts!r}. History persistence "
            f"across reconnect is broken — the SDK or server is "
            f"losing turn-1 state when turn 2 runs."
        )

        # ── Final assertions on the post-record ───────────────────
        assert len(posted_events) == 2, (
            f"Expected exactly 2 user posts (one per turn); "
            f"got {len(posted_events)}. The SDK should not be "
            f"retrying or duplicating user messages."
        )
    finally:
        await client.aclose()


# ── Fork ────────────────────────────────────────────────────────────────


@pytest.mark.asyncio
async def test_fork_posts_correct_url_and_parses_response() -> None:
    """``fork()`` POSTs to ``/v1/sessions/{id}/fork`` and returns the raw dict.

    Verifies the URL path, request body, and that the response dict
    is returned verbatim. A wrong URL means the server never receives
    the request; a wrong body means the server rejects it.
    """
    captured_request: httpx.Request | None = None

    def _handler(request: httpx.Request) -> httpx.Response:
        nonlocal captured_request
        captured_request = request
        return httpx.Response(
            status_code=201,
            json={
                "id": "conv_fork",
                "agent_id": "ag_cloned",
                "status": "idle",
                "created_at": 1234,
                "title": "Fork of original",
                "items": [],
            },
        )

    ns, client = _make_namespace(_handler)
    try:
        result = await ns.fork("conv_src", title="Fork of original")
    finally:
        await client.aclose()

    # Verify the request was sent to the correct URL.
    assert captured_request is not None
    assert captured_request.url.path == "/v1/sessions/conv_src/fork"
    assert captured_request.method == "POST"

    # Verify the body included the title.
    body = json.loads(captured_request.content)
    assert body == {"title": "Fork of original"}, f"Expected body with title, got {body}"

    # Verify the response is parsed correctly.
    assert result["id"] == "conv_fork"
    assert result["agent_id"] == "ag_cloned"
    assert result["status"] == "idle"
    assert result["title"] == "Fork of original"


@pytest.mark.asyncio
async def test_fork_omits_title_when_none() -> None:
    """``fork()`` sends an empty body when no title is provided.

    The server should derive a default title. If the SDK sends
    ``{"title": null}`` instead of ``{}``, the server might reject
    it or override the default-title logic incorrectly.
    """
    captured_request: httpx.Request | None = None

    def _handler(request: httpx.Request) -> httpx.Response:
        nonlocal captured_request
        captured_request = request
        return httpx.Response(
            status_code=201,
            json={
                "id": "conv_fork",
                "agent_id": "ag_cloned",
                "status": "idle",
                "created_at": 1234,
                "title": None,
                "items": [],
            },
        )

    ns, client = _make_namespace(_handler)
    try:
        await ns.fork("conv_src")
    finally:
        await client.aclose()

    assert captured_request is not None
    body = json.loads(captured_request.content)
    # No title key in the body when None is passed.
    assert "title" not in body, f"Expected empty body (no title key), got {body}"


@pytest.mark.asyncio
async def test_fork_404_raises() -> None:
    """``fork()`` raises ``OmnigentError`` when the source session is missing.

    Failure to raise means the SDK is swallowing server errors.
    """

    def _handler(request: httpx.Request) -> httpx.Response:
        return httpx.Response(
            status_code=404,
            json={"error": {"message": "Session not found", "code": "not_found"}},
        )

    ns, client = _make_namespace(_handler)
    try:
        with pytest.raises(OmnigentError):
            await ns.fork("conv_nonexistent")
    finally:
        await client.aclose()


# ── child_sessions_tree() / subtree_busy() ───────────────────────────


def _tree_handler(
    tree: dict[str, list[dict[str, Any]]],
) -> Callable[[httpx.Request], httpx.Response]:
    """Serve ``GET …/{id}/child_sessions`` from an in-memory parent→children map.

    The recursion helper queries each node's children with a fresh request, so
    the map keys are parent ids and the values are the ``ChildSessionSummary``
    rows that parent returns. Unknown parents return an empty page.
    """

    def handler(request: httpx.Request) -> httpx.Response:
        parts = request.url.path.split("/")
        # …/v1/sessions/<id>/child_sessions
        assert parts[-1] == "child_sessions"
        parent_id = parts[-2]
        limit = int(request.url.params.get("limit", "100"))
        return httpx.Response(200, json={"data": tree.get(parent_id, [])[:limit]})

    return handler


def _child(sid: str, **fields: Any) -> dict[str, Any]:
    return {"id": sid, **fields}


@pytest.mark.asyncio
async def test_child_sessions_tree_recurses_and_tags_parent() -> None:
    """The tree helper walks every level and stamps each row with its parent.

    Failure means the SDK rollup (and the CLI tree it now feeds) loses
    grandchildren or mis-attaches the hierarchy.
    """
    tree = {
        "root": [_child("a"), _child("b")],
        "a": [_child("a1")],
        "a1": [_child("a1x")],
        "b": [],
    }
    ns, client = _make_namespace(_tree_handler(tree))
    try:
        nodes = await ns.child_sessions_tree("root")
    finally:
        await client.aclose()

    by_id = {n["id"]: n for n in nodes}
    assert set(by_id) == {"a", "b", "a1", "a1x"}  # root itself excluded
    assert by_id["a"]["parent_id"] == "root"
    assert by_id["a1"]["parent_id"] == "a"
    assert by_id["a1x"]["parent_id"] == "a1"


@pytest.mark.asyncio
async def test_child_sessions_tree_respects_max_depth() -> None:
    """``max_depth`` caps descent — depth 1 returns direct children only."""
    tree = {
        "root": [_child("a")],
        "a": [_child("a1")],
    }
    ns, client = _make_namespace(_tree_handler(tree))
    try:
        nodes = await ns.child_sessions_tree("root", max_depth=1)
    finally:
        await client.aclose()

    assert [n["id"] for n in nodes] == ["a"]  # a1 is one level too deep


@pytest.mark.asyncio
async def test_child_sessions_tree_cycle_guard() -> None:
    """A child pointing back at an ancestor is visited once, not forever."""
    tree = {
        "root": [_child("a")],
        "a": [_child("root"), _child("a1")],  # 'root' is a back-edge
    }
    ns, client = _make_namespace(_tree_handler(tree))
    try:
        nodes = await ns.child_sessions_tree("root")
    finally:
        await client.aclose()

    # 'root' is the seed (already seen) so the back-edge is dropped; 'a1' stays.
    assert [n["id"] for n in nodes] == ["a", "a1"]


def _counting_tree_handler(
    tree: dict[str, list[dict[str, Any]]],
    requests: list[httpx.Request],
    *,
    descendants: Callable[[str, httpx.QueryParams], dict[str, Any]] | None = None,
) -> Callable[[httpx.Request], httpx.Response]:
    """Like :func:`_tree_handler`, recording requests and optionally serving
    ``descendants=true`` the way a server that supports it does.

    :param tree: Parent id → its direct children.
    :param requests: Receives every request, in order.
    :param descendants: Builds the ``descendants=true`` body from the parent
        id and query; ``None`` ignores the flag like an older server.
    """
    per_level = _tree_handler(tree)

    def handler(request: httpx.Request) -> httpx.Response:
        requests.append(request)
        if descendants is not None and request.url.params.get("descendants") == "true":
            parent_id = request.url.path.split("/")[-2]
            return httpx.Response(200, json=descendants(parent_id, request.url.params))
        return per_level(request)

    return handler


def _descendants_body(
    tree: dict[str, list[dict[str, Any]]],
    parent_id: str,
    params: httpx.QueryParams,
    *,
    page_size: int = 1000,
) -> dict[str, Any]:
    """One page of the breadth-first ``descendants=true`` body for *tree*,
    honouring ``max_depth``, ``limit`` and ``after`` like the server."""
    max_depth = int(params.get("max_depth", "3"))
    rows: list[dict[str, Any]] = []
    frontier, depth = [parent_id], 0
    while frontier and depth < max_depth:
        depth += 1
        nxt: list[str] = []
        for node in frontier:
            for row in tree.get(node, []):
                rows.append({**row, "parent_session_id": node, "depth": depth})
                nxt.append(row["id"])
        frontier = nxt
    start = 0
    if "after" in params:
        start = [r["id"] for r in rows].index(params["after"]) + 1
    size = min(int(params["limit"]), page_size)
    page = rows[start : start + size]
    return {
        "data": page,
        "last_id": page[-1]["id"] if page else None,
        "has_more": start + size < len(rows),
    }


_DEEP_TREE = {
    "root": [_child("a"), _child("b")],
    "a": [_child("a1")],
    "a1": [_child("a1x")],
}


@pytest.mark.asyncio
async def test_child_sessions_tree_uses_one_request_when_the_server_returns_descendants() -> None:
    """A server that honours ``descendants=true`` answers the whole tree at once.

    Failure means the CLI tree poll still costs one request per sub-agent.
    """
    requests: list[httpx.Request] = []
    handler = _counting_tree_handler(
        _DEEP_TREE,
        requests,
        descendants=lambda parent, params: _descendants_body(_DEEP_TREE, parent, params),
    )
    ns, client = _make_namespace(handler)
    try:
        nodes = await ns.child_sessions_tree("root")
    finally:
        await client.aclose()

    assert len(requests) == 1
    assert requests[0].url.params["descendants"] == "true"
    assert requests[0].url.params["max_depth"] == "3"
    assert [(n["id"], n["parent_id"]) for n in nodes] == [
        ("a", "root"),
        ("b", "root"),
        ("a1", "a"),
        ("a1x", "a1"),
    ]


@pytest.mark.asyncio
@pytest.mark.parametrize("depth_field", ["omitted", "null"])
async def test_child_sessions_tree_reuses_a_one_level_answer(depth_field: str) -> None:
    """A one-level answer, whether from an older server (no ``depth`` key) or
    from a server declining a tree too big for one read (``depth: null``),
    becomes the walk's first level, so it costs no more requests than before."""

    def one_level(parent: str, params: httpx.QueryParams) -> dict[str, Any]:
        rows = _DEEP_TREE.get(parent, [])
        return {"data": rows if depth_field == "omitted" else [{**r, "depth": None} for r in rows]}

    requests: list[httpx.Request] = []
    ns, client = _make_namespace(
        _counting_tree_handler(_DEEP_TREE, requests, descendants=one_level)
    )
    try:
        nodes = await ns.child_sessions_tree("root")
    finally:
        await client.aclose()

    # root (the descendants attempt, reused), a, b, a1: one per node, as before.
    assert [r.url.path.split("/")[-2] for r in requests] == ["root", "a", "b", "a1"]
    assert [(n["id"], n["parent_id"]) for n in nodes] == [
        ("a", "root"),
        ("b", "root"),
        ("a1", "a"),
        ("a1x", "a1"),
    ]


@pytest.mark.asyncio
async def test_child_sessions_tree_follows_descendant_pages() -> None:
    """A subtree longer than one server page is read by following ``after``."""
    requests: list[httpx.Request] = []
    handler = _counting_tree_handler(
        _DEEP_TREE,
        requests,
        descendants=lambda parent, params: _descendants_body(
            _DEEP_TREE, parent, params, page_size=2
        ),
    )
    ns, client = _make_namespace(handler)
    try:
        nodes = await ns.child_sessions_tree("root")
    finally:
        await client.aclose()

    assert [n["id"] for n in nodes] == ["a", "b", "a1", "a1x"]
    assert [r.url.params.get("after") for r in requests] == [None, "b"]
    assert all(r.url.params["descendants"] == "true" for r in requests)


@pytest.mark.asyncio
@pytest.mark.parametrize("later_page", ["stale_cursor", "one_level", "empty_one_level"])
async def test_child_sessions_tree_restarts_the_walk_when_a_later_page_cannot_continue(
    later_page: str,
) -> None:
    """If the tree outgrows one read between pages, the pages already read are
    dropped and the tree is walked from scratch, never stitched together."""
    requests: list[httpx.Request] = []
    per_level = _tree_handler(_DEEP_TREE)
    # The first page saw a sub-agent that the walk no longer finds; keeping
    # any already-read page would leak it into the result.
    before_restart = {**_DEEP_TREE, "root": [_child("gone"), *_DEEP_TREE["root"]]}

    def handler(request: httpx.Request) -> httpx.Response:
        requests.append(request)
        params = request.url.params
        if params.get("descendants") != "true":
            return per_level(request)
        if "after" not in params:
            return httpx.Response(
                200, json=_descendants_body(before_restart, "root", params, page_size=2)
            )
        if later_page == "stale_cursor":
            return httpx.Response(
                400, json={"error": {"message": "stale", "code": "stale_cursor"}}
            )
        rows = [] if later_page == "empty_one_level" else _DEEP_TREE["root"]
        return httpx.Response(200, json={"data": rows})

    ns, client = _make_namespace(handler)
    try:
        nodes = await ns.child_sessions_tree("root")
    finally:
        await client.aclose()

    assert [(n["id"], n["parent_id"]) for n in nodes] == [
        ("a", "root"),
        ("b", "root"),
        ("a1", "a"),
        ("a1x", "a1"),
    ]
    assert "gone" not in {n["id"] for n in nodes}
    walk = [r for r in requests if "descendants" not in r.url.params]
    assert [r.url.path.split("/")[-2] for r in walk] == ["root", "a", "b", "a1"]


_WIDE_TREE = {
    "root": [_child("a"), _child("b")],
    "a": [_child("a1"), _child("a2")],
    "b": [_child("b1")],
}


@pytest.mark.asyncio
@pytest.mark.parametrize("server_has_descendants", [True, False])
async def test_child_sessions_tree_keeps_limit_children_per_parent(
    server_has_descendants: bool,
) -> None:
    """``limit`` still caps each parent's children, and nothing below a child
    it cut is returned, whichever way the server answers."""
    descendants = (
        (lambda parent, params: _descendants_body(_WIDE_TREE, parent, params))
        if server_has_descendants
        else None
    )
    ns, client = _make_namespace(_counting_tree_handler(_WIDE_TREE, [], descendants=descendants))
    try:
        one_level = await ns.child_sessions_tree("root", limit=1, max_depth=1)
        nested = await ns.child_sessions_tree("root", limit=1)
    finally:
        await client.aclose()

    assert [n["id"] for n in one_level] == ["a"]
    assert [(n["id"], n["parent_id"]) for n in nested] == [("a", "root"), ("a1", "a")]


@pytest.mark.asyncio
async def test_child_sessions_tree_depth_bounds() -> None:
    """Depth 0 sends nothing; a depth past the server's batch limit walks levels."""
    requests: list[httpx.Request] = []
    handler = _counting_tree_handler(
        _DEEP_TREE,
        requests,
        descendants=lambda parent, params: _descendants_body(_DEEP_TREE, parent, params),
    )
    ns, client = _make_namespace(handler)
    try:
        assert await ns.child_sessions_tree("root", max_depth=0) == []
        assert requests == []
        deep = await ns.child_sessions_tree("root", max_depth=11)
    finally:
        await client.aclose()

    assert [n["id"] for n in deep] == ["a", "b", "a1", "a1x"]
    assert all("descendants" not in r.url.params for r in requests)


@pytest.mark.asyncio
async def test_subtree_busy_true_when_deep_descendant_busy() -> None:
    """A busy grandchild makes the whole subtree read busy.

    This is the rollup #444 asks for: the parent's own status is idle but a
    descendant is still working.
    """
    tree = {
        "root": [_child("a", busy=False, current_task_status="completed")],
        "a": [_child("a1", busy=True, current_task_status=None)],
    }
    ns, client = _make_namespace(_tree_handler(tree))
    try:
        assert await ns.subtree_busy("root") is True
    finally:
        await client.aclose()


@pytest.mark.asyncio
async def test_subtree_busy_false_when_all_terminal() -> None:
    """All descendants settled → subtree not busy (safe to inject 'your turn')."""
    tree = {
        "root": [
            _child("a", busy=False, current_task_status="completed"),
            _child("b", busy=False, current_task_status="failed"),
        ],
        "a": [_child("a1", busy=False, current_task_status="cancelled")],
    }
    ns, client = _make_namespace(_tree_handler(tree))
    try:
        assert await ns.subtree_busy("root") is False
    finally:
        await client.aclose()


@pytest.mark.asyncio
async def test_subtree_busy_false_when_no_children() -> None:
    ns, client = _make_namespace(_tree_handler({"root": []}))
    try:
        assert await ns.subtree_busy("root") is False
    finally:
        await client.aclose()


@pytest.mark.asyncio
async def test_subtree_busy_counts_awaiting_input_as_busy() -> None:
    """A descendant parked on an elicitation keeps the subtree busy (web parity)."""
    tree = {
        "root": [
            _child("a", busy=False, current_task_status="completed", pending_elicitations_count=1)
        ],
    }
    ns, client = _make_namespace(_tree_handler(tree))
    try:
        assert await ns.subtree_busy("root") is True
    finally:
        await client.aclose()


# ── list() ───────────────────────────────────────────────────────────


@pytest.mark.parametrize("kind", ["default", "sub_agent", "any"])
async def test_list_kind_preserves_owner_filter(
    kind: Literal["default", "sub_agent", "any"],
) -> None:
    """Including children must retain the caller's ownership filter."""

    def handler(request: httpx.Request) -> httpx.Response:
        assert request.url.path == "/v1/sessions"
        assert request.url.params["kind"] == kind
        assert request.url.params["visibility"] == "mine"
        return httpx.Response(200, json={"data": []})

    ns, client = _make_namespace(handler)
    try:
        assert await ns.list(kind=kind, visibility="mine") == []
    finally:
        await client.aclose()


@pytest.mark.asyncio
@pytest.mark.parametrize("include_archived", [False, True])
async def test_list_defaults_to_all_visibility(include_archived: bool) -> None:
    """Default requests preserve access to shared sessions and archive opt-in."""

    def handler(request: httpx.Request) -> httpx.Response:
        assert request.method == "GET"
        assert request.url.path == "/v1/sessions"
        expected = {
            "limit": "20",
            "order": "desc",
            "sort_by": "created_at",
            "visibility": "all",
        }
        if include_archived:
            expected["include_archived"] = "true"
        assert dict(request.url.params) == expected
        return httpx.Response(200, json={"data": []})

    ns, client = _make_namespace(handler)
    try:
        assert await ns.list(include_archived=include_archived) == []
    finally:
        await client.aclose()


@pytest.mark.asyncio
@pytest.mark.parametrize("visibility", ["all", "mine", "shared", "archived"])
@pytest.mark.parametrize("cursor", ["after", "before"])
async def test_list_visibility_preserves_pagination_and_filters(
    visibility: Literal["all", "mine", "shared", "archived"], cursor: str
) -> None:
    """Visibility travels with the existing filters on either pagination direction."""

    def handler(request: httpx.Request) -> httpx.Response:
        assert request.method == "GET"
        assert request.url.path == "/v1/sessions"
        assert dict(request.url.params) == {
            "limit": "50",
            "order": "asc",
            "sort_by": "updated_at",
            "visibility": visibility,
            cursor: "conv_cursor",
            "agent_id": "ag_abc",
            "agent_name": "my agent",
        }
        return httpx.Response(200, json={"data": []})

    ns, client = _make_namespace(handler)
    try:
        rows = await ns.list(
            visibility=visibility,
            limit=50,
            after="conv_cursor" if cursor == "after" else None,
            before="conv_cursor" if cursor == "before" else None,
            agent_id="ag_abc",
            agent_name="my agent",
            order="asc",
            sort_by="updated_at",
        )
    finally:
        await client.aclose()

    assert rows == []


@pytest.mark.asyncio
async def test_list_preserves_host_id_on_rows() -> None:
    """``list()`` rows keep the server's ``host_id`` (and default to None).

    ``GET /v1/sessions`` reports which host each session's runner was
    launched on. The native resume picker filters on it — native
    transcript/workspace state is host-local — so a decoder that drops
    the field silently re-opens the cross-host picker bug.
    """

    def handler(request: httpx.Request) -> httpx.Response:
        assert request.url.path == "/v1/sessions"
        return httpx.Response(
            200,
            json={
                "data": [
                    {
                        "id": "conv_host_bound",
                        "agent_id": "ag_abc",
                        "status": "idle",
                        "created_at": 1700000000,
                        "updated_at": 1700000042,
                        "host_id": "a1b2c3d4e5f67890abcdef1234567890",
                    },
                    {
                        "id": "conv_unbound",
                        "agent_id": "ag_abc",
                        "status": "idle",
                        "created_at": 1700000001,
                        "updated_at": 1700000043,
                    },
                    {
                        "id": "conv_child",
                        "agent_id": "ag_abc",
                        "status": "running",
                        "created_at": 1700000002,
                        "updated_at": 1700000044,
                        "host_id": None,
                        "parent_session_id": "conv_host_bound",
                    },
                ]
            },
        )

    ns, client = _make_namespace(handler)
    try:
        rows = await ns.list(limit=50)
    finally:
        await client.aclose()

    by_id = {row.id: row for row in rows}
    assert by_id["conv_host_bound"].host_id == "a1b2c3d4e5f67890abcdef1234567890"
    assert by_id["conv_unbound"].host_id is None
    assert by_id["conv_unbound"].parent_session_id is None
    assert by_id["conv_child"].host_id is None
    assert by_id["conv_child"].parent_session_id == "conv_host_bound"


# ── session metadata: cost / usage / lineage / kind ──────────────────


@pytest.mark.asyncio
async def test_get_parses_cost_usage_and_lineage_metadata() -> None:
    usage_by_model = {
        "claude-sonnet-4-6": {
            "input_tokens": 12000,
            "output_tokens": 800,
            "total_tokens": 12800,
        }
    }

    def handler(request: httpx.Request) -> httpx.Response:
        del request
        return httpx.Response(
            200,
            json=_session_response_body()
            | {
                "total_cost_usd": 0.42,
                "usage_included": True,
                "usage_by_model": usage_by_model,
                "parent_session_id": "conv_parent",
                "root_conversation_id": "conv_root",
                "kind": "sub_agent",
                "sub_agent_name": "summarizer",
            },
        )

    ns, client = _make_namespace(handler)
    try:
        session = await ns.get("conv_abc")
    finally:
        await client.aclose()

    assert session.total_cost_usd == 0.42
    assert session.usage_included is True
    assert session.usage_by_model == usage_by_model
    assert session.parent_session_id == "conv_parent"
    assert session.root_conversation_id == "conv_root"
    assert session.kind == "sub_agent"
    assert session.sub_agent_name == "summarizer"


@pytest.mark.parametrize(
    ("extra", "expected_usage_included"),
    [
        # An older server omits the metadata keys entirely.
        pytest.param({}, True, id="keys-omitted"),
        # include_usage=false: usage is unknown rather than zero.
        pytest.param(
            {"usage_included": False, "total_cost_usd": None, "usage_by_model": None},
            False,
            id="usage-not-included",
        ),
    ],
)
def test_session_from_dict_metadata_compatibility(
    extra: dict[str, Any], expected_usage_included: bool
) -> None:
    session = Session.from_dict(_session_response_body() | extra)

    assert session.total_cost_usd is None
    assert session.usage_included is expected_usage_included
    assert session.usage_by_model is None
    assert session.parent_session_id is None
    assert session.root_conversation_id is None
    assert session.kind == "default"
    assert session.sub_agent_name is None


# ── set_labels() ─────────────────────────────────────────────────────


@pytest.mark.asyncio
async def test_set_labels_patches_labels_and_returns_snapshot() -> None:
    captured: dict[str, Any] = {}

    def handler(request: httpx.Request) -> httpx.Response:
        captured["url"] = str(request.url)
        captured["method"] = request.method
        captured["body"] = json.loads(request.content.decode())
        # The server upserts: a key the patch omits survives and an
        # empty value is stored rather than deleting its key.
        return httpx.Response(
            200,
            json=_session_response_body(status="idle")
            | {"labels": {"env": "test", "team": "platform", "note": ""}},
        )

    ns, client = _make_namespace(handler)
    try:
        session = await ns.set_labels("conv_abc", {"team": "platform", "note": ""})
    finally:
        await client.aclose()

    assert captured == {
        "url": "http://srv/v1/sessions/conv_abc",
        "method": "PATCH",
        "body": {"labels": {"team": "platform", "note": ""}},
    }
    assert session.labels == {"env": "test", "team": "platform", "note": ""}


# ── delete() ─────────────────────────────────────────────────────────


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("delete_branch", "expected_url"),
    [
        (False, "http://srv/v1/sessions/conv_abc"),
        (True, "http://srv/v1/sessions/conv_abc?delete_branch=true"),
    ],
)
async def test_delete_sends_delete_request(delete_branch: bool, expected_url: str) -> None:
    calls: list[str] = []

    def handler(request: httpx.Request) -> httpx.Response:
        calls.append(f"{request.method} {request.url}")
        return httpx.Response(
            200,
            json={"id": "conv_abc", "object": "conversation.deleted", "deleted": True},
        )

    ns, client = _make_namespace(handler)
    try:
        await ns.delete("conv_abc", delete_branch=delete_branch)
    finally:
        await client.aclose()

    assert calls == [f"DELETE {expected_url}"]


@pytest.mark.asyncio
async def test_delete_omits_branch_cleanup_by_default() -> None:
    calls: list[str] = []

    def handler(request: httpx.Request) -> httpx.Response:
        calls.append(f"{request.method} {request.url}")
        return httpx.Response(
            200,
            json={"id": "conv_abc", "object": "conversation.deleted", "deleted": True},
        )

    ns, client = _make_namespace(handler)
    try:
        await ns.delete("conv_abc")
    finally:
        await client.aclose()

    assert calls == ["DELETE http://srv/v1/sessions/conv_abc"]


@pytest.mark.asyncio
async def test_delete_404_raises_omnigent_error() -> None:
    def handler(request: httpx.Request) -> httpx.Response:
        del request
        return httpx.Response(
            404,
            json={"error": {"code": "not_found", "message": "Session not found"}},
        )

    ns, client = _make_namespace(handler)
    try:
        with pytest.raises(OmnigentError) as exc_info:
            await ns.delete("conv_missing")
    finally:
        await client.aclose()

    assert "Session not found" in str(exc_info.value)


@pytest.mark.asyncio
async def test_set_labels_forbidden_raises_omnigent_error() -> None:
    def handler(request: httpx.Request) -> httpx.Response:
        del request
        return httpx.Response(
            403,
            json={
                "error": {"code": "forbidden", "message": "cost_control labels are runner-owned"}
            },
        )

    ns, client = _make_namespace(handler)
    try:
        with pytest.raises(OmnigentError) as exc_info:
            await ns.set_labels("conv_abc", {"cost_control.mode": "on"})
    finally:
        await client.aclose()

    assert exc_info.value.status_code == 403
    assert "runner-owned" in str(exc_info.value)


# ── caller-supplied ids stay inside the session path ─────────────────


async def _drain(events: AsyncIterator[Any]) -> None:
    async for _ in events:
        pass


@pytest.mark.asyncio
async def test_delete_keeps_reserved_characters_inside_the_session_id() -> None:
    captured: dict[str, Any] = {}

    def handler(request: httpx.Request) -> httpx.Response:
        # raw_path keeps the wire encoding and would carry any query string.
        captured["raw_path"] = request.url.raw_path
        return httpx.Response(
            200,
            json={"id": "conv_x", "object": "conversation.deleted", "deleted": True},
        )

    ns, client = _make_namespace(handler)
    try:
        await ns.delete("conv_x?delete_branch=true")
    finally:
        await client.aclose()

    assert captured == {"raw_path": b"/v1/sessions/conv_x%3Fdelete_branch%3Dtrue"}


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "call",
    [
        pytest.param(lambda ns, sid: ns.get(sid), id="get"),
        pytest.param(lambda ns, sid: ns.set_labels(sid, {"team": "platform"}), id="set_labels"),
        pytest.param(lambda ns, sid: ns.delete(sid), id="delete"),
        pytest.param(lambda ns, sid: ns.set_archived(sid, archived=True), id="set_archived"),
        pytest.param(
            lambda ns, sid: ns.post_event(sid, {"type": "interrupt", "data": {}}),
            id="post_event",
        ),
        pytest.param(
            lambda ns, sid: ns.resolve_elicitation("conv_abc", sid, {"action": "accept"}),
            id="elicitation_id",
        ),
        pytest.param(lambda ns, sid: _drain(ns.stream(sid)), id="stream"),
    ],
)
async def test_session_routes_reject_ids_that_escape_the_session_path(
    call: Callable[[SessionsNamespace, str], Awaitable[Any]],
) -> None:
    calls: list[str] = []

    def handler(request: httpx.Request) -> httpx.Response:
        calls.append(f"{request.method} {request.url.path}")
        return httpx.Response(200, json=_session_response_body())

    ns, client = _make_namespace(handler)
    try:
        with pytest.raises(ValueError):
            await call(ns, "conv_abc/permissions/alice")
    finally:
        await client.aclose()

    assert calls == []


# ── create_from_agent_id() / list_launch_hosts() ──────────────────────


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "host_id,host_type", [(None, "external"), ("host_1", "external"), (None, "managed")]
)
@pytest.mark.parametrize("read_timeout", [0.05, 7200.0, None])
async def test_create_from_agent_id_preserves_request_timeouts(
    host_id: str | None, host_type: Literal["external", "managed"], read_timeout: float | None
) -> None:
    captured: dict[str, Any] = {}

    def handler(request: httpx.Request) -> httpx.Response:
        captured["body"] = json.loads(request.content.decode())
        captured["timeout"] = request.extensions["timeout"]
        return httpx.Response(200, json=_session_response_body(status="idle"))

    ns, client = _make_namespace(handler)
    client.timeout = httpx.Timeout(connect=2, read=read_timeout, write=3, pool=4)
    workspace = "https://github.com/example/repo" if host_type == "managed" else "/w"
    try:
        await ns.create_from_agent_id(
            "ag_abc",
            workspace=workspace,
            host_id=host_id,
            host_type=host_type,
            sandbox_provider="modal" if host_type == "managed" else None,
        )
    finally:
        await client.aclose()

    expected_body: dict[str, object] = {"agent_id": "ag_abc", "workspace": workspace}
    if host_id is not None:
        expected_body["host_id"] = host_id
    if host_type == "managed":
        expected_body.update(host_type="managed", sandbox_provider="modal")
    assert captured["body"] == expected_body
    timeout = captured["timeout"]
    assert {key: timeout[key] for key in ("connect", "write", "pool")} == {
        "connect": 2,
        "write": 3,
        "pool": 4,
    }
    if host_id is not None and read_timeout is not None:
        assert timeout["read"] > _MAX_LAUNCH_TIMEOUT_S
        assert timeout["read"] >= read_timeout
    else:
        assert timeout["read"] == read_timeout
    assert client.timeout.read == read_timeout


@pytest.mark.asyncio
async def test_host_launch_waits_past_the_ordinary_http_read_timeout() -> None:
    """A real HTTP read waits for a delayed launch without extending ordinary requests."""
    pending: set[asyncio.Task[None]] = set()

    async def respond(reader: asyncio.StreamReader, writer: asyncio.StreamWriter) -> None:
        try:
            await reader.readuntil(b"\r\n\r\n")
            await asyncio.sleep(0.2)
            body = json.dumps(_session_response_body(status="idle")).encode()
            writer.write(
                b"HTTP/1.1 201 Created\r\nContent-Type: application/json\r\n"
                + f"Content-Length: {len(body)}\r\nConnection: close\r\n\r\n".encode()
                + body
            )
            await writer.drain()
        finally:
            writer.close()
            await writer.wait_closed()

    def connected(reader: asyncio.StreamReader, writer: asyncio.StreamWriter) -> None:
        task = asyncio.create_task(respond(reader, writer))
        pending.add(task)
        task.add_done_callback(pending.discard)

    server = await asyncio.start_server(connected, "127.0.0.1", 0)
    base_url = f"http://127.0.0.1:{server.sockets[0].getsockname()[1]}"
    try:
        async with server, httpx.AsyncClient(timeout=0.05, trust_env=False) as http:
            sessions = SessionsNamespace(http, base_url)
            launched = await sessions.create_from_agent_id("ag_abc", host_id="host_1")
            assert launched.id == "conv_abc"
            with pytest.raises(httpx.ReadTimeout):
                await sessions.create_from_agent_id("ag_abc")
    finally:
        for task in pending:
            task.cancel()
        await asyncio.gather(*pending, return_exceptions=True)


def _host(
    host_id: str,
    *,
    status: str = "online",
    sandbox_provider: str | None = None,
    harnesses: dict[str, object] | None = None,
    name: str | None = "",
) -> dict[str, object]:
    """Build one ``GET /v1/hosts`` row; ``name=""`` means ``<host_id>.local``."""
    return {
        "host_id": host_id,
        "name": f"{host_id}.local" if name == "" else name,
        "status": status,
        "sandbox_provider": sandbox_provider,
        "configured_harnesses": harnesses,
    }


async def _launch_hosts(
    body: object,
    *,
    status_code: int = 200,
    **kwargs: Any,
) -> list[tuple[str, str, bool, str | None]]:
    """Run ``list_launch_hosts`` on a mocked listing; return (id, name, launchable, reason)."""

    def handler(request: httpx.Request) -> httpx.Response:
        assert request.url.path == "/v1/hosts"
        return httpx.Response(status_code, json=body)

    ns, client = _make_namespace(handler)
    try:
        hosts = await ns.list_launch_hosts(**kwargs)
    finally:
        await client.aclose()
    return [(h.host_id, h.name, h.launchable, h.unavailable_reason) for h in hosts]


@pytest.mark.asyncio
async def test_list_launch_hosts_flags_hosts_that_cannot_launch() -> None:
    """Readiness follows the server's launch check; auth and unresponsive CLIs are advisory."""
    hosts = [
        _host("offline", status="offline", harnesses={"claude-sdk": True}),
        _host("sandbox", sandbox_provider="modal", harnesses={"claude-sdk": True}),
        _host("missing", harnesses={"claude-sdk": "binary-missing"}),
        _host("old", harnesses={"claude-sdk": "version-too-low"}),
        _host("disabled", harnesses={"claude-sdk": False}),
        _host("absent", harnesses={"codex": True}),
        _host("needs_auth", harnesses={"claude-sdk": "needs-auth"}),
        _host("unresponsive", harnesses={"claude-sdk": "cli-unresponsive"}),
        _host("ready", harnesses={"claude-sdk": True}),
        _host("unknown", harnesses=None),
        _host("future", harnesses={"claude-sdk": {"state": "future"}}),
    ]

    listed = await _launch_hosts({"hosts": hosts}, harness="claude-sdk")

    assert [(h, ok, why) for h, _, ok, why in listed] == [
        ("missing", False, "binary-missing"),
        ("old", False, "version-too-low"),
        ("disabled", False, "unconfigured"),
        ("absent", False, "unconfigured"),
        ("needs_auth", True, None),
        ("unresponsive", True, None),
        ("ready", True, None),
        ("unknown", True, None),
        ("future", True, None),
    ]


@pytest.mark.asyncio
@pytest.mark.parametrize(("reported", "launchable"), [("claude-sdk", True), ("claude", False)])
async def test_list_launch_hosts_matches_server_canonical_key(
    reported: str, launchable: bool
) -> None:
    hosts = [_host("h1", harnesses={reported: True})]

    listed = await _launch_hosts(
        {"hosts": hosts},
        harness="claude",
    )

    assert [(h, ok) for h, _, ok, _ in listed] == [("h1", launchable)]


@pytest.mark.asyncio
@pytest.mark.parametrize("harness", [None, "auto", ""])
async def test_list_launch_hosts_without_harness_marks_every_host_launchable(
    harness: str | None,
) -> None:
    hosts = [_host("h1", harnesses={"claude-sdk": False})]

    assert [ok for _, _, ok, _ in await _launch_hosts({"hosts": hosts}, harness=harness)] == [True]


@pytest.mark.asyncio
async def test_list_launch_hosts_skips_malformed_rows_and_names_by_id() -> None:
    hosts: list[object] = [
        "not-a-row",
        {"status": "online"},
        _host(""),
        _host("unnamed", name=None),
        _host("ok"),
    ]

    assert [(h, n) for h, n, _, _ in await _launch_hosts({"hosts": hosts})] == [
        ("unnamed", "unnamed"),
        ("ok", "ok.local"),
    ]


@pytest.mark.asyncio
@pytest.mark.parametrize("body", [{}, {"hosts": None}, {"hosts": {"oops": True}}])
async def test_list_launch_hosts_rejects_a_non_list_listing(body: dict[str, object]) -> None:
    with pytest.raises(OmnigentError, match=r"GET /v1/hosts.*unexpected hosts listing"):
        await _launch_hosts(body)


@pytest.mark.asyncio
@pytest.mark.parametrize("status", [404, 500])
async def test_list_launch_hosts_http_failure_raises(status: int) -> None:
    """Like other SDK calls, a 404 raises; callers decide what an older server means."""
    with pytest.raises(OmnigentError):
        await _launch_hosts({}, status_code=status)


# ── resolve_agent() user-agent fallback ───────────────────────────────


def _agents_handler(
    server: list[str], user: list[str]
) -> Callable[[httpx.Request], httpx.Response]:
    def handler(request: httpx.Request) -> httpx.Response:
        assert request.url.path == "/v1/agents"
        if request.url.params.get("scope") == "user":
            rows = [{"id": f"uid_{n}", "name": n, "harness": "codex"} for n in user]
        else:
            rows = [{"id": f"id_{n}", "name": n, "harness": "claude-sdk"} for n in server]
        return httpx.Response(200, json={"data": rows, "has_more": False})

    return handler


@pytest.mark.asyncio
async def test_resolve_agent_falls_back_to_the_callers_user_agents() -> None:
    ns, client = _make_namespace(_agents_handler(["scribe"], ["mine"]))
    try:
        agent = await ns.resolve_agent("mine")
    finally:
        await client.aclose()

    assert (agent.id, agent.harness) == ("uid_mine", "codex")


@pytest.mark.asyncio
async def test_resolve_agent_miss_lists_both_kinds_of_agent() -> None:
    ns, client = _make_namespace(_agents_handler(["scribe"], ["mine"]))
    try:
        with pytest.raises(LookupError) as excinfo:
            await ns.resolve_agent("ghost")
    finally:
        await client.aclose()

    assert "scribe" in str(excinfo.value) and "mine" in str(excinfo.value)


@pytest.mark.asyncio
async def test_resolve_agent_validates_the_whole_matching_page() -> None:
    """A matching first row cannot hide malformed registrations later in that page."""

    def handler(request: httpx.Request) -> httpx.Response:
        return httpx.Response(200, json={"data": [{"id": "ag_good", "name": "good"}, {}]})

    namespace, client = _make_namespace(handler)
    async with client:
        with pytest.raises(OmnigentError, match="malformed agent row"):
            await namespace.resolve_agent("good")
