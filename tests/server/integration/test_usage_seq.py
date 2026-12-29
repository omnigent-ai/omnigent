"""Guard sequenced session usage reports, over HTTP and on the runner tunnel."""

from __future__ import annotations

import asyncio
import contextlib
import json
from collections.abc import Iterator, Mapping
from typing import Any

import httpx
import pytest
from asgiref.testing import ApplicationCommunicator
from fastapi import FastAPI

from omnigent.runner.transports.ws_tunnel.frames import (
    EVENT_INGEST_CAPABILITY,
    EVENT_USAGE_SEQ_CAPABILITY,
    USAGE_USE_HTTP_ERROR,
    EventAckFrame,
    EventBatchFrame,
    EventReadyFrame,
    HelloFrame,
    decode_frame,
    encode_frame,
)
from omnigent.runtime import telemetry
from omnigent.server.feature_flags import (
    FEATURES_ENV_VAR,
    Feature,
    FeatureFlags,
    resolve_feature_flags,
)
from omnigent.server.routes._sessions import orchestration
from omnigent.stores.conversation_store.sqlalchemy_store import SqlAlchemyConversationStore
from omnigent.telemetry.events import NativeSessionUsageEvent
from omnigent.telemetry.request_headers import INSTALLATION_ID_HEADER
from tests.budgets import budget
from tests.server.helpers import create_test_agent

_RUNNER_ID = "runner-usage-seq"
_EPOCH = "e1"
_USAGE_OVER_TUNNEL = Feature.RUNNER_USAGE_OVER_TUNNEL.value


def _set_usage_over_tunnel(app: FastAPI, enabled: bool) -> None:
    app.state.feature_flags = resolve_feature_flags(
        {FEATURES_ENV_VAR: _USAGE_OVER_TUNNEL if enabled else f"-{_USAGE_OVER_TUNNEL}"}
    )


@pytest.fixture(autouse=True)
def _usage_over_tunnel_on(app: FastAPI) -> None:
    """Tunnel tests run with the feature on; the ones about the gate turn it off."""
    _set_usage_over_tunnel(app, True)


def _usage(data: dict[str, Any], n: int | None = None, epoch: str = _EPOCH) -> dict[str, Any]:
    """Build an ``external_session_usage`` event, sequenced when *n* is set."""
    if n is not None:
        data = {**data, "usage_seq": [epoch, n]}
    return {"type": "external_session_usage", "data": data}


def _capture_published(monkeypatch: pytest.MonkeyPatch, published: list[dict[str, Any]]) -> None:
    monkeypatch.setattr(
        "omnigent.server.routes.sessions.session_stream.publish",
        lambda _sid, event: published.append(event),
    )


def _conversation(db_uri: str, session_id: str) -> Any:
    conv = SqlAlchemyConversationStore(db_uri).get_conversation(session_id)
    assert conv is not None
    return conv


def _usage_of(db_uri: str, session_id: str) -> dict[str, Any]:
    conv = _conversation(db_uri, session_id)
    return dict(conv.session_usage or {})


def _context_tokens(db_uri: str, session_id: str) -> str | None:
    return _conversation(db_uri, session_id).labels.get("omnigent.last_context_tokens")


def _seq_label(db_uri: str, session_id: str) -> dict[str, Any]:
    return json.loads(_conversation(db_uri, session_id).labels["omnigent.usage_seq"])


async def _session(client: httpx.AsyncClient) -> str:
    agent = await create_test_agent(client)
    created = await client.post("/v1/sessions", json={"agent_id": agent["id"]})
    assert created.status_code == 201, created.text
    return created.json()["id"]


async def _post(client: httpx.AsyncClient, session_id: str, event: dict[str, Any]) -> None:
    resp = await client.post(f"/v1/sessions/{session_id}/events", json=event)
    assert resp.status_code == 202, resp.text


async def test_late_context_report_does_not_regress_a_newer_one(
    client: httpx.AsyncClient, db_uri: str, monkeypatch: pytest.MonkeyPatch
) -> None:
    session_id = await _session(client)
    await _post(client, session_id, _usage({"context_tokens": 500}, n=2))
    published: list[dict[str, Any]] = []
    _capture_published(monkeypatch, published)

    await _post(client, session_id, _usage({"context_tokens": 900}, n=1))

    assert _context_tokens(db_uri, session_id) == "500"
    assert _seq_label(db_uri, session_id) == {"epoch": _EPOCH, "n": 2, "policy_n": None}
    # The late copy changed nothing, so no client sees a regressed ring.
    assert published == []


async def test_late_cost_report_still_applies_its_cost(
    client: httpx.AsyncClient, db_uri: str
) -> None:
    """Cost and context reports advance independently, so order between them is free."""
    session_id = await _session(client)
    await _post(client, session_id, _usage({"context_tokens": 500}, n=2))

    await _post(client, session_id, _usage({"cumulative_cost_usd": 0.4}, n=1))

    assert _usage_of(db_uri, session_id)["total_cost_usd"] == 0.4
    assert _context_tokens(db_uri, session_id) == "500"


async def test_duplicate_report_is_a_no_op(client: httpx.AsyncClient, db_uri: str) -> None:
    session_id = await _session(client)
    report = _usage(
        {
            "context_tokens": 700,
            "cumulative_cost_usd": 0.4,
            "cumulative_input_tokens": 100,
            "cumulative_output_tokens": 20,
        },
        n=1,
    )
    await _post(client, session_id, report)
    first = _usage_of(db_uri, session_id)

    await _post(client, session_id, report)

    assert _usage_of(db_uri, session_id) == first
    assert first["total_cost_usd"] == 0.4
    assert first["total_tokens"] == 120
    assert _context_tokens(db_uri, session_id) == "700"


async def test_newer_report_can_lower_context(client: httpx.AsyncClient, db_uri: str) -> None:
    """``/compact`` and ``/clear`` shrink the window; a newer report must still apply."""
    session_id = await _session(client)
    await _post(client, session_id, _usage({"context_tokens": 90000}, n=1))

    await _post(client, session_id, _usage({"context_tokens": 2000}, n=2))

    assert _context_tokens(db_uri, session_id) == "2000"


async def test_late_token_only_report_changes_and_publishes_nothing(
    client: httpx.AsyncClient, db_uri: str, monkeypatch: pytest.MonkeyPatch
) -> None:
    session_id = await _session(client)
    await _post(
        client,
        session_id,
        _usage({"cumulative_input_tokens": 200, "cumulative_output_tokens": 40}, n=2),
    )
    before = _usage_of(db_uri, session_id)
    published: list[dict[str, Any]] = []
    _capture_published(monkeypatch, published)

    await _post(
        client,
        session_id,
        _usage({"cumulative_input_tokens": 100, "cumulative_output_tokens": 10}, n=1),
    )

    assert _usage_of(db_uri, session_id) == before
    assert before["total_tokens"] == 240
    assert published == []


async def test_late_policy_cost_is_dropped(client: httpx.AsyncClient, db_uri: str) -> None:
    session_id = await _session(client)
    await _post(client, session_id, _usage({"policy_cost_usd": 0.5}, n=2))

    await _post(client, session_id, _usage({"policy_cost_usd": 0.3}, n=1))
    await _post(client, session_id, _usage({"context_tokens": 10}, n=3))

    assert _usage_of(db_uri, session_id)["policy_cost_usd"] == 0.5
    assert _seq_label(db_uri, session_id) == {"epoch": _EPOCH, "n": 3, "policy_n": 2}


async def test_late_policy_cost_still_raises_the_gate(
    client: httpx.AsyncClient, db_uri: str
) -> None:
    """A late enforcement cost below the stored one is dropped; one above it applies."""
    session_id = await _session(client)
    await _post(client, session_id, _usage({"policy_cost_usd": 0.5}, n=2))

    await _post(client, session_id, _usage({"policy_cost_usd": 0.8}, n=1))

    assert _usage_of(db_uri, session_id)["policy_cost_usd"] == 0.8
    assert _seq_label(db_uri, session_id) == {"epoch": _EPOCH, "n": 2, "policy_n": 2}


async def test_report_numbered_too_high_cannot_freeze_the_budget_gate(
    client: httpx.AsyncClient, db_uri: str
) -> None:
    """The session's own token can post any number; real costs after it still count."""
    session_id = await _session(client)
    await _post(client, session_id, _usage({"policy_cost_usd": 0.5}, n=1))
    await _post(client, session_id, _usage({"policy_cost_usd": 0.5}, n=10**15))

    await _post(client, session_id, _usage({"policy_cost_usd": 2.0}, n=2))
    assert _usage_of(db_uri, session_id)["policy_cost_usd"] == 2.0
    await _post(client, session_id, _usage({"policy_cost_usd": 3.0}, n=3))

    assert _usage_of(db_uri, session_id)["policy_cost_usd"] == 3.0


async def test_report_numbered_too_high_cannot_freeze_token_totals(
    client: httpx.AsyncClient, db_uri: str
) -> None:
    """A token-priced harness's totals keep rising behind a forged number."""
    session_id = await _session(client)
    await _post(
        client,
        session_id,
        _usage({"cumulative_input_tokens": 100, "cumulative_output_tokens": 10}, n=10**15),
    )

    await _post(
        client,
        session_id,
        _usage({"cumulative_input_tokens": 300, "cumulative_output_tokens": 50}, n=2),
    )
    usage = _usage_of(db_uri, session_id)
    assert (usage["input_tokens"], usage["output_tokens"]) == (300, 50)
    # Late totals below the stored ones are still dropped.
    await _post(
        client,
        session_id,
        _usage({"cumulative_input_tokens": 400, "cumulative_output_tokens": 20}, n=3),
    )

    usage = _usage_of(db_uri, session_id)
    assert (usage["input_tokens"], usage["output_tokens"]) == (300, 50)


async def test_policy_cost_after_a_newer_token_report_still_applies(
    client: httpx.AsyncClient, db_uri: str
) -> None:
    """Only a report carrying ``policy_cost_usd`` sets the enforcement position."""
    session_id = await _session(client)
    await _post(
        client,
        session_id,
        _usage({"cumulative_input_tokens": 100, "cumulative_output_tokens": 10}, n=2),
    )

    await _post(client, session_id, _usage({"policy_cost_usd": 0.4}, n=1))

    assert _usage_of(db_uri, session_id)["policy_cost_usd"] == 0.4
    assert _seq_label(db_uri, session_id) == {"epoch": _EPOCH, "n": 2, "policy_n": 1}


@pytest.mark.parametrize("key", ["omnigent.usage_seq", "OMNIGENT.Usage_Seq"])
async def test_clients_cannot_write_the_usage_order_label(
    client: httpx.AsyncClient, db_uri: str, key: str
) -> None:
    session_id = await _session(client)
    await _post(client, session_id, _usage({"context_tokens": 500}, n=2))

    resp = await client.patch(
        f"/v1/sessions/{session_id}",
        json={"labels": {key: json.dumps({"epoch": _EPOCH, "n": 10**15, "policy_n": None})}},
    )

    assert resp.status_code == 400, resp.text
    assert _seq_label(db_uri, session_id) == {"epoch": _EPOCH, "n": 2, "policy_n": None}


async def test_usage_order_label_is_dropped_on_create(
    client: httpx.AsyncClient, db_uri: str
) -> None:
    """A /clear copies its source's labels; the new session starts unordered."""
    agent = await create_test_agent(client)
    created = await client.post(
        "/v1/sessions",
        json={
            "agent_id": agent["id"],
            "labels": {"omnigent.usage_seq": '{"epoch":"e1","n":9,"policy_n":9}'},
        },
    )
    assert created.status_code == 201, created.text
    session_id = created.json()["id"]

    assert "omnigent.usage_seq" not in _conversation(db_uri, session_id).labels
    await _post(client, session_id, _usage({"policy_cost_usd": 0.2}, n=1))
    assert _usage_of(db_uri, session_id)["policy_cost_usd"] == 0.2


async def test_new_reporter_epoch_starts_fresh(client: httpx.AsyncClient, db_uri: str) -> None:
    """A restarted runner numbers from 1 again under a new epoch."""
    session_id = await _session(client)
    await _post(client, session_id, _usage({"context_tokens": 500}, n=9))

    await _post(client, session_id, _usage({"context_tokens": 700}, n=1, epoch="e2"))

    assert _context_tokens(db_uri, session_id) == "700"
    assert _seq_label(db_uri, session_id) == {"epoch": "e2", "n": 1, "policy_n": None}


async def test_unsequenced_report_applies_as_today(client: httpx.AsyncClient, db_uri: str) -> None:
    session_id = await _session(client)
    await _post(client, session_id, _usage({"context_tokens": 500}, n=2))

    await _post(client, session_id, _usage({"context_tokens": 900}))

    assert _context_tokens(db_uri, session_id) == "900"


@pytest.mark.parametrize(
    "usage_seq",
    [["e1"], ["", 1], ["e1", 0], ["e1", True], ["e1", 1.0], "e1:1", ["e" * 65, 1], [1, 1]],
)
async def test_malformed_usage_seq_is_rejected(
    client: httpx.AsyncClient, db_uri: str, usage_seq: object
) -> None:
    session_id = await _session(client)
    resp = await client.post(
        f"/v1/sessions/{session_id}/events",
        json={
            "type": "external_session_usage",
            "data": {"context_tokens": 5, "usage_seq": usage_seq},
        },
    )
    assert resp.status_code == 400, resp.text
    assert _context_tokens(db_uri, session_id) is None


async def _connect(
    app: FastAPI, headers: list[tuple[bytes, bytes]] | None = None
) -> tuple[ApplicationCommunicator, EventReadyFrame]:
    path = f"/v1/runners/{_RUNNER_ID}/tunnel"
    comm = ApplicationCommunicator(
        app,
        {
            "type": "websocket",
            "asgi": {"version": "3.0"},
            "scheme": "ws",
            "path": path,
            "raw_path": path.encode(),
            "query_string": b"",
            "headers": headers or [],
            "client": ("127.0.0.1", 50000),
            "server": ("testserver", 80),
            "subprotocols": [],
        },
    )
    await comm.send_input({"type": "websocket.connect"})
    assert (await comm.receive_output(timeout=budget(2.0)))["type"] == "websocket.accept"
    await comm.send_input(
        {
            "type": "websocket.receive",
            "text": encode_frame(
                HelloFrame(
                    runner_version="test",
                    frame_protocol_version=1,
                    capabilities=[EVENT_INGEST_CAPABILITY],
                )
            ),
        }
    )
    ready = decode_frame((await comm.receive_output(timeout=budget(2.0)))["text"])
    assert isinstance(ready, EventReadyFrame)
    return comm, ready


async def _send_batch(comm: ApplicationCommunicator, batch: EventBatchFrame) -> EventAckFrame:
    await comm.send_input({"type": "websocket.receive", "text": encode_frame(batch)})
    # Runner recovery RPCs share this socket with event acknowledgements.
    for _ in range(10):
        frame = decode_frame((await comm.receive_output(timeout=budget(3.0)))["text"])
        if isinstance(frame, EventAckFrame):
            return frame
    raise AssertionError("server never acknowledged the event batch")


async def _close(comm: ApplicationCommunicator) -> None:
    await comm.send_input({"type": "websocket.disconnect", "code": 1000})
    with contextlib.suppress(asyncio.TimeoutError):
        await comm.wait(timeout=budget(2.0))


_USAGE_SHAPES = pytest.mark.parametrize(
    ("data", "expect_cost", "expect_context"),
    [
        ({"cumulative_cost_usd": 0.25, "cost_complete": True}, 0.25, None),
        ({"context_tokens": 4321, "context_window": 200000}, None, "4321"),
        ({"context_tokens": 4321, "cumulative_cost_usd": 0.25}, 0.25, "4321"),
    ],
    ids=["cost", "context", "merged"],
)


@_USAGE_SHAPES
async def test_tunnel_usage_report_applies_like_http(
    app: FastAPI,
    client: httpx.AsyncClient,
    db_uri: str,
    data: dict[str, Any],
    expect_cost: float | None,
    expect_context: str | None,
) -> None:
    session_id = await _session(client)
    assert SqlAlchemyConversationStore(db_uri).set_runner_id(session_id, _RUNNER_ID)
    comm, _ = await _connect(app)
    try:
        ack = await _send_batch(comm, EventBatchFrame("b1", session_id, [_usage(data, n=1)]))
    finally:
        await _close(comm)

    assert ack == EventAckFrame("b1", 1)
    assert _usage_of(db_uri, session_id).get("total_cost_usd") == expect_cost
    assert _context_tokens(db_uri, session_id) == expect_context
    assert _seq_label(db_uri, session_id)["n"] == 1


async def test_tunnel_usage_telemetry_names_the_runner_machine(
    app: FastAPI,
    client: httpx.AsyncClient,
    db_uri: str,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """The tunnel handshake carries the installation header an HTTP post would."""
    events: list[Any] = []
    monkeypatch.setattr(orchestration, "_tel_emit", events.append)
    installation_id = "6f1c1a52-3a4e-4c55-9d43-0b6f1e2a7c10"
    session_id = await _session(client)
    assert SqlAlchemyConversationStore(db_uri).set_runner_id(session_id, _RUNNER_ID)
    comm, _ = await _connect(
        app, [(INSTALLATION_ID_HEADER.lower().encode(), installation_id.encode())]
    )
    try:
        ack = await _send_batch(
            comm,
            EventBatchFrame("b1", session_id, [_usage({"cumulative_cost_usd": 0.1}, n=1)]),
        )
    finally:
        await _close(comm)

    assert ack == EventAckFrame("b1", 1)
    [event] = [e for e in events if isinstance(e, NativeSessionUsageEvent)]
    assert event.host_installation_id == installation_id


async def test_tunnel_report_for_a_session_moved_off_the_runner_is_refused(
    app: FastAPI, client: httpx.AsyncClient, db_uri: str
) -> None:
    """The runner retries a refused report over HTTP, where it applies as it does today."""
    session_id = await _session(client)
    assert SqlAlchemyConversationStore(db_uri).set_runner_id(session_id, "runner-replacement")
    comm, _ = await _connect(app)
    try:
        sequenced = await _send_batch(
            comm, EventBatchFrame("b1", session_id, [_usage({"context_tokens": 77}, n=1)])
        )
        unsequenced = await _send_batch(
            comm, EventBatchFrame("b2", session_id, [_usage({"context_tokens": 88})])
        )
    finally:
        await _close(comm)

    assert sequenced.applied == 0
    assert sequenced.error == "forbidden"
    assert not sequenced.retryable
    # Reports from runners that do not number them keep today's discard.
    assert unsequenced == EventAckFrame("b2", 1)
    assert _context_tokens(db_uri, session_id) is None


async def test_tunnel_frame_trace_context_parents_the_ingest_span(
    app: FastAPI,
    client: httpx.AsyncClient,
    db_uri: str,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    carriers: list[tuple[str, dict[str, str]]] = []

    @contextlib.contextmanager
    def _record(name: str, carrier: Mapping[str, str], **_: Any) -> Iterator[None]:
        carriers.append((name, dict(carrier)))
        yield

    monkeypatch.setattr(telemetry, "consume_frame_span", _record)
    session_id = await _session(client)
    assert SqlAlchemyConversationStore(db_uri).set_runner_id(session_id, _RUNNER_ID)
    trace = {"traceparent": "00-0af7651916cd43dd8448eb211c80319c-b7ad6b7169203331-01"}
    comm, _ = await _connect(app)
    try:
        traced = await _send_batch(
            comm,
            EventBatchFrame("b1", session_id, [_usage({"context_tokens": 1}, n=1)], trace),
        )
        untraced = await _send_batch(
            comm, EventBatchFrame("b2", session_id, [_usage({"context_tokens": 2}, n=2)])
        )
    finally:
        await _close(comm)

    assert traced.applied == untraced.applied == 1
    assert carriers == [("runner.event_batch", trace)]


@_USAGE_SHAPES
async def test_tunnel_usage_report_goes_to_http_while_off(
    app: FastAPI,
    client: httpx.AsyncClient,
    db_uri: str,
    data: dict[str, Any],
    expect_cost: float | None,
    expect_context: str | None,
) -> None:
    """Off, the tunnel applies nothing and the runner's HTTP re-post applies the report."""
    session_id = await _session(client)
    assert SqlAlchemyConversationStore(db_uri).set_runner_id(session_id, _RUNNER_ID)
    _set_usage_over_tunnel(app, False)
    comm, _ = await _connect(app)
    try:
        ack = await _send_batch(comm, EventBatchFrame("b1", session_id, [_usage(data, n=1)]))
    finally:
        await _close(comm)

    assert ack == EventAckFrame("b1", 0, USAGE_USE_HTTP_ERROR)
    assert "total_cost_usd" not in _usage_of(db_uri, session_id)
    assert _context_tokens(db_uri, session_id) is None
    assert "omnigent.usage_seq" not in _conversation(db_uri, session_id).labels

    await _post(client, session_id, _usage(data, n=1))
    assert _usage_of(db_uri, session_id).get("total_cost_usd") == expect_cost
    assert _context_tokens(db_uri, session_id) == expect_context
    assert _seq_label(db_uri, session_id)["n"] == 1


async def test_turning_it_off_mid_connection_sends_the_next_report_to_http(
    app: FastAPI, client: httpx.AsyncClient, db_uri: str
) -> None:
    """The gate is read per sequenced batch, so no reconnect is needed either way."""
    session_id = await _session(client)
    assert SqlAlchemyConversationStore(db_uri).set_runner_id(session_id, _RUNNER_ID)
    comm, ready = await _connect(app)
    try:
        first = await _send_batch(
            comm, EventBatchFrame("b1", session_id, [_usage({"context_tokens": 11}, n=1)])
        )
        _set_usage_over_tunnel(app, False)
        refused = await _send_batch(
            comm, EventBatchFrame("b2", session_id, [_usage({"context_tokens": 22}, n=2)])
        )
        # Other runner events on the tunnel are not part of the gate.
        unsequenced = await _send_batch(
            comm, EventBatchFrame("b3", session_id, [_usage({"context_tokens": 33})])
        )
        _set_usage_over_tunnel(app, True)
        resumed = await _send_batch(
            comm, EventBatchFrame("b4", session_id, [_usage({"context_tokens": 44}, n=3)])
        )
    finally:
        await _close(comm)

    assert EVENT_USAGE_SEQ_CAPABILITY in ready.capabilities
    assert first == EventAckFrame("b1", 1)
    assert refused == EventAckFrame("b2", 0, USAGE_USE_HTTP_ERROR)
    assert unsequenced == EventAckFrame("b3", 1)
    assert resumed == EventAckFrame("b4", 1)
    assert _context_tokens(db_uri, session_id) == "44"
    assert _seq_label(db_uri, session_id)["n"] == 3


class _RaisingFlags(FeatureFlags):
    def enabled(self, feature: Feature) -> bool:
        raise RuntimeError("flags unavailable")


@pytest.mark.parametrize(
    ("flags", "advertised"),
    [
        (resolve_feature_flags({}), False),
        (resolve_feature_flags({FEATURES_ENV_VAR: _USAGE_OVER_TUNNEL}), True),
        (resolve_feature_flags({FEATURES_ENV_VAR: f"-{_USAGE_OVER_TUNNEL}"}), False),
        (None, False),
        (_RaisingFlags(), False),
    ],
    ids=["default", "on", "off", "missing", "raising"],
)
async def test_ready_advertises_usage_seq_only_when_enabled(
    app: FastAPI, flags: FeatureFlags | None, advertised: bool
) -> None:
    if flags is None:
        del app.state.feature_flags
    else:
        app.state.feature_flags = flags
    comm, ready = await _connect(app)
    await _close(comm)

    assert (EVENT_USAGE_SEQ_CAPABILITY in ready.capabilities) is advertised
