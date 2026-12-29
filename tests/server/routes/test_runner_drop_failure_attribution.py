"""The failure row for a held turn names the drop that interrupted it."""

from __future__ import annotations

import asyncio
import logging
import time
from collections.abc import AsyncIterator
from types import SimpleNamespace
from typing import cast

import httpx
import pytest

from omnigent.runner.transports.ws_tunnel.frames import RUNNER_IDLE_SHUTDOWN_CLOSE_REASON
from omnigent.runner.transports.ws_tunnel.registry import RunnerSession, TunnelEnd
from omnigent.server import disconnect_evidence
from omnigent.server.disconnect_evidence import DisconnectEvidence
from omnigent.server.routes._sessions import helpers
from omnigent.server.schemas import ErrorDetail

_DETAIL = "Runner disconnected unexpectedly."


def _session(end: TunnelEnd | None) -> RunnerSession:
    return cast(RunnerSession, SimpleNamespace(connected_at=1_000.0, ended=end))


def _end(**fields: object) -> TunnelEnd:
    base: dict[str, object] = {
        "at": 1_013.25,
        "peer_code": None,
        "peer_reason": None,
        "server_code": None,
    }
    base.update(fields)
    return TunnelEnd(**base)  # type: ignore[arg-type]


@pytest.mark.parametrize(
    ("end", "code", "category"),
    [
        (_end(peer_code=1006), 1006, "abnormal"),
        (_end(peer_code=1006, peer_reason="host went to sleep, dave's laptop"), 1006, "abnormal"),
        (
            _end(peer_code=1000, peer_reason=RUNNER_IDLE_SHUTDOWN_CLOSE_REASON),
            1000,
            "idle_shutdown",
        ),
        (_end(peer_code=1001, peer_reason="runner shutting down"), 1001, "runner_closed"),
        (_end(server_code=4003), 4003, "server_closed"),
        # A peer reply to a close this server requested first is still the server's close.
        (_end(server_code=1001, peer_code=1006), 1006, "server_closed"),
        (_end(), None, "none"),
    ],
    ids=[
        "reasonless-1006",
        "1006-with-text",
        "idle-shutdown",
        "runner-close",
        "server-close",
        "server-then-peer",
        "no-close",
    ],
)
def test_drop_evidence_is_a_bounded_category(
    end: TunnelEnd, code: int | None, category: str
) -> None:
    evidence = DisconnectEvidence.from_session(_session(end))

    assert evidence is not None
    assert (evidence.close_code, evidence.close_reason_category) == (code, category)
    assert evidence.connection_age_s == 13.25
    attributes = evidence.log_attributes(hold_s=86400.0, hold_outcome="expired")
    assert attributes["drop_disconnected_at"] == "1970-01-01T00:16:53.250+00:00"
    assert attributes["drop_close_code"] == ("unknown" if code is None else str(code))
    assert attributes["hold_s"] == "86400.0"
    assert "dave" not in repr(attributes)


def test_a_session_without_an_end_snapshot_has_no_evidence() -> None:
    assert DisconnectEvidence.from_session(_session(None)) is None


def test_failure_row_carries_drop_attributes(caplog: pytest.LogCaptureFixture) -> None:
    helpers._session_status_cache["conv_drop1"] = "running"
    evidence = {"drop_close_code": "1006", "hold_outcome": "expired"}
    try:
        with caplog.at_level(logging.ERROR, logger="omnigent.server.routes.sessions"):
            helpers._publish_status(
                "conv_drop1",
                "failed",
                ErrorDetail(code="runner_disconnected", message=_DETAIL),
                failure_origin="runner_offline_sweep",
                disconnect_evidence=evidence,
            )
    finally:
        helpers._session_status_cache.pop("conv_drop1", None)
    [record] = [r for r in caplog.records if "session turn failed" in r.getMessage()]
    assert record.attributes["drop_close_code"] == "1006"
    assert record.attributes["hold_outcome"] == "expired"
    assert record.getMessage().endswith(": Runner disconnected unexpectedly.")


def test_no_evidence_leaves_failure_row_unchanged(caplog: pytest.LogCaptureFixture) -> None:
    helpers._session_status_cache["conv_drop2"] = "running"
    try:
        with caplog.at_level(logging.ERROR, logger="omnigent.server.routes.sessions"):
            helpers._publish_status("conv_drop2", "failed", None, failure_origin="x")
    finally:
        helpers._session_status_cache.pop("conv_drop2", None)
    [record] = [r for r in caplog.records if "session turn failed" in r.getMessage()]
    assert not any(key.startswith("drop_") for key in record.attributes)
    assert disconnect_evidence.drop_attributes(None, hold_s=None, hold_outcome=None) == {}


async def test_offline_sweep_forwards_drop_evidence_to_failure_row(
    db_uri: str, caplog: pytest.LogCaptureFixture
) -> None:
    from omnigent.server.routes import sessions
    from omnigent.server.routes._sessions import orchestration
    from omnigent.stores.conversation_store.sqlalchemy_store import SqlAlchemyConversationStore

    store = SqlAlchemyConversationStore(db_uri)
    row = store.create_conversation()
    store.set_runner_id(row.id, "runner-drop-evidence")
    store.set_session_live_status(row.id, "running")
    sessions._session_status_cache[row.id] = "running"
    try:
        with caplog.at_level(logging.ERROR, logger="omnigent.server.routes.sessions"):
            await orchestration._mark_runner_sessions_offline_impl(
                [store.get_conversation(row.id)],
                ErrorDetail(code="runner_disconnected", message=_DETAIL),
                store,
                disconnect_evidence={"drop_close_code": "1006", "hold_outcome": "expired"},
            )
    finally:
        sessions._session_status_cache.pop(row.id, None)
    [record] = [r for r in caplog.records if "session turn failed" in r.getMessage()]
    assert record.attributes["drop_close_code"] == "1006"
    assert record.attributes["origin"] == "runner_offline_sweep"


def _evidence(at: float, code: int = 1006) -> DisconnectEvidence:
    return DisconnectEvidence(
        disconnected_at=at,
        close_code=code,
        close_reason_category="abnormal",
        connection_age_s=42.5,
    )


def test_a_runner_drop_is_recalled_only_from_its_window() -> None:
    disconnect_evidence.remember_runner_drop("runner-window", _evidence(at=2_000.0))
    disconnect_evidence.remember_runner_drop("runner-window", None)

    recalled = disconnect_evidence.recent_runner_drop("runner-window", since=2_000.0)
    assert recalled is not None and recalled.close_code == 1006
    assert disconnect_evidence.recent_runner_drop("runner-window", since=2_000.5) is None
    assert disconnect_evidence.recent_runner_drop("runner-other", since=0.0) is None
    assert disconnect_evidence.recent_runner_drop(None, since=0.0) is None


def test_remembered_drops_are_bounded(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(disconnect_evidence, "_RECENT_DROP_LIMIT", 2)
    for index in range(3):
        disconnect_evidence.remember_runner_drop(f"runner-{index}", _evidence(at=float(index)))

    assert disconnect_evidence.recent_runner_drop("runner-0", since=0.0) is None
    assert disconnect_evidence.recent_runner_drop("runner-2", since=0.0) is not None


class _EndsWithoutDone(httpx.AsyncByteStream):
    async def __aiter__(self) -> AsyncIterator[bytes]:
        yield b'data: {"type":"session.status","status":"running"}\n\n'


@pytest.mark.asyncio
@pytest.mark.parametrize("drop_age", ["during_stream", "before_stream"])
async def test_relay_give_up_names_the_drop_that_cut_its_stream(
    db_uri: str,
    monkeypatch: pytest.MonkeyPatch,
    caplog: pytest.LogCaptureFixture,
    drop_age: str,
) -> None:
    """The mid-turn failure row carries the close code of the drop that ended its stream."""
    from omnigent.runtime import session_stream
    from omnigent.server.routes._sessions import orchestration
    from omnigent.stores.conversation_store.sqlalchemy_store import SqlAlchemyConversationStore

    monkeypatch.setattr(orchestration, "RUNNER_DISCONNECT_GRACE_S", 0.4)
    monkeypatch.setattr(orchestration, "_RELAY_RETRY_INTERVAL_S", 0.1)
    store = SqlAlchemyConversationStore(db_uri)
    session_id = store.create_conversation().id
    orchestration._session_status_cache[session_id] = "running"
    if drop_age == "before_stream":
        # A drop older than the stream cannot be the one that cut it.
        disconnect_evidence.remember_runner_drop("runner-relay", _evidence(at=time.time() - 60))
    attempts = 0

    def respond(request: httpx.Request) -> httpx.Response:
        del request
        nonlocal attempts
        attempts += 1
        if attempts == 1 and drop_age == "during_stream":
            disconnect_evidence.remember_runner_drop("runner-relay", _evidence(at=time.time()))
        return httpx.Response(200, stream=_EndsWithoutDone())

    try:
        with caplog.at_level(logging.INFO):
            async with httpx.AsyncClient(
                base_url="http://runner", transport=httpx.MockTransport(respond)
            ) as client:
                await asyncio.wait_for(
                    orchestration._relay_runner_stream(
                        session_id, client, store, runner_id="runner-relay"
                    ),
                    timeout=10,
                )
    finally:
        orchestration._session_status_cache.pop(session_id, None)
        orchestration._session_active_response_cache.pop(session_id, None)
        session_stream.close(session_id)

    def rows(event: str) -> list[logging.LogRecord]:
        return [
            record
            for record in caplog.records
            if getattr(record, "event_name", None) == event
            and getattr(record, "session_id", None) == session_id
        ]

    [failure] = rows("session_turn_failed")
    [outcome] = rows("runner_stream_disconnected")
    assert failure.attributes["origin"] == "runner_disconnected_mid_turn"
    assert outcome.attributes["decision"] == "failed_mid_turn"
    for record in (failure, outcome):
        if drop_age == "during_stream":
            assert record.attributes["drop_close_code"] == "1006"
            assert record.attributes["drop_close_reason_category"] == "abnormal"
            assert record.attributes["drop_connection_age_s"] == "42.5"
        else:
            assert not any(key.startswith("drop_") for key in record.attributes)
    # The user-visible failure text is unchanged.
    assert failure.getMessage().endswith(": Runner disconnected unexpectedly.")
