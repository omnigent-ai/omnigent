"""A native input's delivery receipt must not release its permission cap."""

import asyncio
from dataclasses import asdict
from unittest.mock import Mock
from uuid import uuid4

import pytest

from omnigent.harnesses.codex_native import forwarder
from omnigent.inner.executor import NativeTurnAcceptance
from omnigent.native.input_completion import disarm, observe
from omnigent.runner import create_runner_app
from omnigent.runner.native_input_completion import NATIVE_INPUT_END, NativeInputCompletions
from omnigent.runner.native_turn_opener import NativeTurnOpeners
from tests.runner.conftest import (
    _drain_session_event_queue,
    _FakeProcessManager,
    _runner_client,
    _ScriptedHarnessClient,
    _sse,
)
from tests.runner.helpers import NullServerClient


@pytest.mark.asyncio
async def test_native_opener_waits_for_its_receipt_and_survives_steering():
    openers = NativeTurnOpeners()
    opening = [{"type": "input_text", "text": "Open the turn"}]
    steering = [{"type": "input_text", "text": "Another person's notification"}]
    rejected = openers.submit("session", "rejected", {"content": steering})
    submitted = openers.submit("session", "delivery", {"content": opening, "user_authored": True})
    openers.discard_submission("session", rejected)
    assert list(openers._submitted["session"]) == [submitted]
    openers.forget("session")
    openers.submit("session", "delivery", {"content": opening, "user_authored": True})
    openers.accept("session", "codex_first")
    waiting = asyncio.create_task(openers.context("session", timeout_s=1))
    await asyncio.sleep(0)
    assert not waiting.done()
    openers.submit("session", "steer-delivery", {"content": steering})
    openers.observe(
        "session",
        "native_receipt",
        {
            "content": steering,
            "response_id": "codex_first",
            "persisted_item_id": "b" * 32,
        },
    )
    assert not waiting.done()
    receipt = {"content": opening, "response_id": "codex_first", "persisted_item_id": "a" * 32}
    assert openers.receipt_headers("session", receipt) == {"X-Omnigent-Turn-Id": "codex_first"}
    openers.observe("session", "native_receipt", receipt)
    context = await waiting
    assert context is not None and context.opening_item_id == "a" * 32
    for kind in ("codex_end", "native_status"):
        openers.observe("session", kind, {"response_id": "codex_earlier", "status": "idle"})
        assert await openers.context("session") == context
    openers.pane_status("session", "idle", same_id_resume=True)
    assert openers.pane_status("session", "running", same_id_resume=True) is None
    assert await openers.context("session") is None
    assert openers.pane_status("session", "idle", same_id_resume=True) is None
    openers.observe(
        "session", "native_status", {"status": "running", "response_id": "codex_first"}
    )
    assert await openers.context("session") == context
    openers.pane_status("session", "idle")
    # Claude's explicit same-response running frame can also restore its proof.
    openers.observe(
        "session", "native_status", {"status": "running", "response_id": "codex_first"}
    )
    assert await openers.context("session") == context
    openers.observe("session", "codex_end", {"response_id": "codex_first", "status": "idle"})
    assert await openers.context("session") is None


@pytest.mark.asyncio
async def test_native_opener_without_a_saved_receipt_times_out():
    identity = {"input_stable_id": "a" * 32}
    openers = NativeTurnOpeners()
    content = [{"type": "input_text", "text": "Open the turn"}]
    openers.submit("session", "delivery", {"content": content, "user_authored": True, **identity})
    openers.observe(
        "session",
        "native_receipt",
        {
            "content": content,
            "response_id": "native-turn",
            **identity,
        },
    )
    assert await openers.context("session", timeout_s=0.001) is None
    # Later writes in the same turn don't wait again for a receipt that never came.
    assert await asyncio.wait_for(openers.context("session", timeout_s=30), 1) is None
    openers.forget("session")
    openers.submit("session", "next-delivery", {"content": content, "user_authored": True})
    openers.observe("session", "native_receipt_unverified", {"content": content})
    openers.observe("session", "native_status_pending", {"status": "running"})
    openers.observe(
        "session", "native_status", {"status": "running", "response_id": "native-turn"}
    )
    assert await asyncio.wait_for(openers.context("session", timeout_s=30), 0.1) is None
    assert await openers.context("session") is None


@pytest.mark.asyncio
@pytest.mark.parametrize("response_id", ["native-first", "native-next"])
async def test_native_opener_waits_for_an_in_flight_native_status(response_id):
    openers = NativeTurnOpeners()
    content = [{"type": "input_text", "text": "Open the turn"}]
    openers.submit("session", "delivery", {"content": content, "user_authored": True})
    receipt = {
        "content": content,
        "response_id": "native-first",
        "persisted_item_id": "a" * 32,
    }
    openers.receipt_headers("session", receipt)
    openers.observe("session", "native_opener_verified", receipt)
    openers.observe("session", "native_receipt_pending", receipt)
    openers.observe(
        "session", "native_status", {"status": "running", "response_id": "native-first"}
    )
    openers.observe("session", "native_status_pending", {"status": "running"})
    waiting = asyncio.create_task(openers.context("session", timeout_s=1))
    await asyncio.sleep(0)
    assert not waiting.done()
    openers.observe("session", "native_status", {"status": "running", "response_id": response_id})
    context = await waiting
    if response_id == "native-first":
        assert context is not None and context.response_id == response_id
        assert context.opening_item_id == "a" * 32
    else:
        assert context is None
        assert await openers.context("session") is None


@pytest.mark.asyncio
@pytest.mark.parametrize(("pane_first", "person"), [(False, False), (False, True), (True, True)])
async def test_native_opener_never_adopts_a_live_pane_turn(pane_first, person):
    openers = NativeTurnOpeners()
    if pane_first:
        openers.pane_status("session", "running")
    content = [{"type": "input_text", "text": "Open the submitted turn"}]
    openers.submit(
        "session", "delivery", {"content": content, **({"user_authored": True} if person else {})}
    )
    response_id = openers.pane_status("session", "running")
    receipt = {"content": content, "response_id": response_id, "persisted_item_id": "a" * 32}
    assert bool(openers.receipt_headers("session", receipt)) is (person and not pane_first)
    openers.observe(
        "session", "native_receipt" if person else "native_receipt_unverified", receipt
    )
    context = await openers.context("session")
    assert (context is not None) is (person and not pane_first)
    openers.pane_status("session", "idle")
    assert openers.pane_status("session", "running") != response_id
    assert await openers.context("session") is None


@pytest.mark.asyncio
@pytest.mark.parametrize("stop_before_receipt", [False, True])
async def test_native_opener_keeps_a_stop_that_arrives_before_the_opening_receipt(
    stop_before_receipt,
):
    openers = NativeTurnOpeners()
    opening = [{"type": "input_text", "text": "Open the turn"}]
    following = [{"type": "input_text", "text": "Next person's turn"}]
    boundary = {"path": "transcript.jsonl", "anchor": 20}
    openers.submit("session", "delivery-first", {"content": opening, "user_authored": True})
    openers.submit("session", "delivery-next", {"content": following, "user_authored": True})
    if stop_before_receipt:
        openers.observe("session", "claude_boundary", boundary)
        openers.observe("session", "native_status", {"status": "idle", "turn_completed": True})
    openers.observe(
        "session",
        "native_receipt",
        {
            "content": opening,
            "persisted_item_id": "a" * 32,
            "response_id": "native-first",
            "path": "transcript.jsonl",
            "offset": 0,
        },
    )
    if not stop_before_receipt:
        openers.observe("session", "claude_boundary", boundary)
        openers.pane_status("session", "idle")
    response_id = openers.pane_status("session", "running")
    receipt = {
        "content": following,
        "persisted_item_id": "b" * 32,
        "response_id": "native-next",
        "path": "transcript.jsonl",
        "offset": 30,
        "boundaries": [{**boundary, "next_input_offset": 30}],
    }
    assert openers.receipt_headers("session", receipt) == {"X-Omnigent-Turn-Id": response_id}
    receipt["response_id"] = response_id
    openers.observe("session", "native_receipt", receipt)
    context = await openers.context("session")
    assert context is not None and context.opening_item_id == "b" * 32
    openers.submit("session", "steering-delivery", {"content": opening, "user_authored": True})
    assert await openers.context("session") == context


@pytest.mark.asyncio
@pytest.mark.parametrize("status", ["idle", "failed"])
async def test_codex_receipt_keeps_the_cap_until_its_exact_native_end(status):
    session_id = uuid4().hex
    input_id = uuid4().hex
    acceptance = NativeTurnAcceptance(session_id, "thread-a", "codex_turn-a")
    harness = _ScriptedHarnessClient(
        [
            _sse({"type": "response.created", "response": {"id": "generic-a"}}),
            _sse(
                {
                    "type": "response.completed",
                    "response": {"id": "generic-a", "status": "completed"},
                    "native_acceptance": asdict(acceptance),
                }
            ),
        ]
    )
    app = create_runner_app(
        process_manager=_FakeProcessManager(harness), server_client=NullServerClient()
    )
    queue_map = app.state.session_event_queues
    try:
        async with _runner_client(app) as client:
            accepted = await client.post(
                f"/v1/sessions/{session_id}/events?stream=true",
                json={
                    "type": "message",
                    "role": "user",
                    "agent_id": uuid4().hex,
                    "harness": "codex-native",
                    "harness_override": "codex-native",
                    "model": "test-agent",
                    "stable_id": input_id,
                    "factory_capped_input": True,
                    "content": [{"type": "input_text", "text": "Inspect the ticket"}],
                },
            )
            assert accepted.status_code == 200, accepted.text
            receipts = _drain_session_event_queue(queue_map.get(session_id))
            assert any(event.get("type") == "response.completed" for event in receipts)
            assert all(event.get("type") != NATIVE_INPUT_END for event in receipts)
            # Neither a different turn nor an unconfirmed status can release it.
            for response_id, ended in (
                ("codex_earlier", True),
                (acceptance.response_id, False),
                (acceptance.response_id, True),
            ):
                observe(
                    session_id,
                    "codex_end" if ended else "generic_error",
                    {"status": status, "response_id": response_id},
                )
                ends = [
                    e
                    for e in _drain_session_event_queue(queue_map.get(session_id))
                    if e.get("type") == NATIVE_INPUT_END
                ]
                assert ends == (
                    [
                        {
                            "type": NATIVE_INPUT_END,
                            "input_stable_id": input_id,
                            "response_id": acceptance.response_id,
                        }
                    ]
                    if ended and response_id == acceptance.response_id
                    else []
                )
    finally:
        queue_map.pop(session_id, None)
        disarm(session_id)


def test_codex_a_queued_input_and_a_restart_need_their_own_evidence():
    mappings = NativeInputCompletions()
    first = NativeTurnAcceptance("session", "thread", "codex_a")
    second = NativeTurnAcceptance("session", "thread", "codex_b")
    mappings.accept_codex("session", first, "a" * 32)
    mappings.accept_codex("session", second, "b" * 32)

    def end(response_id):
        return {"status": "idle", "response_id": response_id, "native_turn_ended": True}

    assert [e["input_stable_id"] for e in mappings.end_codex("session", end("codex_a"))] == [
        "a" * 32
    ]
    assert NativeInputCompletions().end_codex("session", end("codex_b")) == []
    assert [e["input_stable_id"] for e in mappings.end_codex("session", end("codex_b"))] == [
        "b" * 32
    ]


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "source,real_end",
    [
        ("turn/completed", True),
        ("turn/failed:recovered", True),
        ("thread/resume", False),
        ("error", False),
        ("turn/started", False),
    ],
)
async def test_only_an_armed_real_codex_boundary_notifies_its_observer(
    monkeypatch, source, real_end
):
    from unittest.mock import AsyncMock

    from omnigent.native.input_completion import arm

    posted = AsyncMock(return_value=True)
    observer = Mock()
    monkeypatch.setattr(forwarder, "_post_status", posted)
    edge = forwarder._CodexTurnStatusEdge(status="idle", turn_id="turn-a", source=source)
    # A CLI or restarted process has no registered observer and emits no report.
    disarm("session")
    await forwarder._post_turn_status_edge(Mock(), session_id="session", edge=edge)
    assert not observer.called
    arm("session", observer)
    try:
        await forwarder._post_turn_status_edge(Mock(), session_id="session", edge=edge)
        assert observer.called is real_end
        assert all("native_turn_ended" not in call.kwargs for call in posted.call_args_list)
        # An end the server didn't receive is no evidence the input ended.
        observer.reset_mock()
        posted.return_value = False
        await forwarder._post_turn_status_edge(Mock(), session_id="session", edge=edge)
        assert not observer.called
    finally:
        disarm("session")


@pytest.mark.asyncio
async def test_an_armed_claude_runner_confirms_only_its_exact_receipt(tmp_path, monkeypatch):
    from unittest.mock import AsyncMock

    from omnigent.harnesses.claude_native import bridge
    from omnigent.harnesses.claude_native.input_completion import ClaudeInputBoundaries
    from omnigent.native.input_completion import ARMED_MARKER
    from tests.harnesses.claude_native.forwarder.test_input_completion import append

    sid, input_id = uuid4().hex, uuid4().hex
    monkeypatch.setattr(
        "omnigent.runner.app._claude_native_bridge_id_for_session", AsyncMock(return_value=sid)
    )
    monkeypatch.setattr(bridge, "bridge_dir_for_bridge_id", lambda _bridge_id: tmp_path)
    harness = _ScriptedHarnessClient(
        [
            _sse({"type": "response.created", "response": {"id": "receipt"}}),
            _sse(
                {
                    "type": "response.completed",
                    "response": {"id": "receipt", "status": "completed"},
                }
            ),
        ]
    )
    app = create_runner_app(
        process_manager=_FakeProcessManager(harness), server_client=NullServerClient()
    )
    queue_map = app.state.session_event_queues
    transcript = tmp_path / "transcript.jsonl"
    offset = append(transcript, "user", "A")
    append(transcript, "assistant", "Done")
    boundaries = ClaudeInputBoundaries()
    try:
        async with _runner_client(app) as client:
            accepted = await client.post(
                f"/v1/sessions/{sid}/events?stream=true",
                json={
                    "type": "message",
                    "role": "user",
                    "agent_id": uuid4().hex,
                    "harness": "claude-native",
                    "harness_override": "claude-native",
                    "model": "test-agent",
                    "stable_id": input_id,
                    "factory_capped_input": True,
                    "content": [{"type": "input_text", "text": "A"}],
                },
            )
            assert accepted.status_code == 200, accepted.text
            marker = tmp_path / ARMED_MARKER
            assert marker.exists()
            assert all(
                e.get("type") != NATIVE_INPUT_END
                for e in _drain_session_event_queue(queue_map.get(sid))
            )
            observe(
                sid,
                "claude_receipt",
                {**boundaries.receipt(str(transcript), offset), "source_id": "mirror-a"},
            )
            matched = await client.post(
                f"/v1/sessions/{sid}/events",
                json={
                    "type": "factory_input_receipt",
                    "source_id": "mirror-a",
                    "input_stable_id": input_id,
                },
            )
            assert matched.status_code == 204, matched.text
            observe(
                sid,
                "claude_boundary",
                boundaries.candidate(
                    str(transcript), bridge._offset_after_last_main_reply(str(transcript))
                ),
            )
            [candidate] = _drain_session_event_queue(queue_map.get(sid))
            assert candidate["type"] == "input.native_turn_candidate" and marker.exists()
            next_offset = append(transcript, "user", "B")
            observe(
                sid,
                "claude_receipt",
                {**boundaries.receipt(str(transcript), next_offset), "source_id": "mirror-b"},
            )
            # A receipt that did not exactly match a server pending input proves nothing.
            assert _drain_session_event_queue(queue_map.get(sid)) == []
            confirmed = await client.post(
                f"/v1/sessions/{sid}/events",
                json={
                    "type": "factory_input_receipt",
                    "source_id": "mirror-b",
                    "input_stable_id": uuid4().hex,
                },
            )
            assert confirmed.status_code == 204, confirmed.text
            assert _drain_session_event_queue(queue_map.get(sid)) == [
                {"type": NATIVE_INPUT_END, "input_stable_id": candidate["marker"]}
            ]
            assert not marker.exists()
    finally:
        disarm(sid)
        queue_map.pop(sid, None)
