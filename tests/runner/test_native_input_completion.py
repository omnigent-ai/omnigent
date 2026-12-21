"""A native input's delivery receipt must not release its permission cap."""

from dataclasses import asdict
from unittest.mock import Mock
from uuid import uuid4

import pytest

from omnigent.harnesses.codex_native import forwarder
from omnigent.inner.executor import NativeTurnAcceptance
from omnigent.native import turn_status
from omnigent.native.input_completion import disarm, observe
from omnigent.runner import create_runner_app
from omnigent.runner.native_input_completion import NATIVE_INPUT_END, NativeInputCompletions
from tests.runner.conftest import (
    _drain_session_event_queue,
    _FakeProcessManager,
    _runner_client,
    _ScriptedHarnessClient,
    _sse,
)
from tests.runner.helpers import NullServerClient


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("status", "acceptance_kind"),
    [("idle", "start"), ("failed", "start"), ("idle", "steer"), ("idle", None)],
    ids=["start-idle", "start-failed", "steer", "legacy-kind"],
)
async def test_codex_receipt_keeps_the_cap_until_its_exact_native_end(status, acceptance_kind):
    session_id = uuid4().hex
    input_id = uuid4().hex
    acceptance = NativeTurnAcceptance(session_id, "thread-a", "codex_turn-a")
    raw_acceptance = asdict(acceptance)
    if acceptance_kind is None:
        raw_acceptance.pop("kind", None)
    else:
        raw_acceptance["kind"] = acceptance_kind
    harness = _ScriptedHarnessClient(
        [
            _sse({"type": "response.created", "response": {"id": "generic-a"}}),
            _sse(
                {
                    "type": "response.completed",
                    "response": {"id": "generic-a", "status": "completed"},
                    "native_acceptance": raw_acceptance,
                }
            ),
        ]
    )
    app = create_runner_app(
        process_manager=_FakeProcessManager(harness), server_client=NullServerClient()
    )
    queue_map = app.state.session_event_queues
    if acceptance_kind != "start":
        turn_status.begin_delivery(session_id, None, codex=True)
        assert turn_status.status_fields(session_id, "running", acceptance.response_id) == {
            "response_id": acceptance.response_id
        }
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
                    "factory_turn_input_id": input_id,
                    "content": [{"type": "input_text", "text": "Inspect the ticket"}],
                },
            )
            assert accepted.status_code == 200, accepted.text
            receipts = _drain_session_event_queue(queue_map.get(session_id))
            assert any(event.get("type") == "response.completed" for event in receipts)
            assert all(event.get("type") != NATIVE_INPUT_END for event in receipts)
            assert turn_status.status_fields(session_id, "running") == {
                "response_id": acceptance.response_id,
                **({"opened_by_input_id": input_id} if acceptance_kind == "start" else {}),
            }
            assert turn_status.status_fields(session_id, "waiting") == {
                "response_id": acceptance.response_id,
            }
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
        turn_status.forget(session_id)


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


@pytest.mark.parametrize(
    "scenario", ["claude", "codex-before-acceptance", "codex-completed-system-error"]
)
def test_native_delivery_tags_are_one_shot_and_session_local(scenario):
    codex = scenario != "claude"
    session_id = uuid4().hex
    try:
        delivery = turn_status.begin_delivery(session_id, "person", codex=codex)
        if codex:
            # Pane activity before the submit acceptance cannot identify a Codex turn.
            assert turn_status.status_fields(session_id, "running") == {}
            if scenario == "codex-before-acceptance":
                assert turn_status.status_fields(session_id, "running", "other-response") == {
                    "response_id": "other-response"
                }
                assert turn_status.status_fields(session_id, "running", "response-a") == {
                    "response_id": "response-a"
                }
            turn_status.accept_delivery(session_id, delivery, "response-a", kind="start")
        fields = turn_status.status_fields(session_id, "running")
        assert fields["opened_by_input_id"] == "person"
        response_id = fields["response_id"]
        assert turn_status.status_fields("other-session", "running", response_id) == {}
        assert turn_status.status_fields(session_id, "waiting", response_id) == {
            "response_id": response_id
        }
        # Steering cannot put its input on a repeated edge from the live turn.
        steering = turn_status.begin_delivery(session_id, "steering", codex=codex)
        assert "opened_by_input_id" not in turn_status.status_fields(
            session_id, "running", response_id
        )
        # A newer non-person delivery replaces any unconsumed tag; old failures cannot
        # discard a newer delivery's identity.
        turn_status.begin_delivery(session_id, None, codex=codex)
        turn_status.discard_delivery(session_id, steering)
        assert "opened_by_input_id" not in turn_status.status_fields(
            session_id, "running", "response-b"
        )
        failed = turn_status.begin_delivery(session_id, "failed", codex=codex)
        turn_status.discard_delivery(session_id, failed)
        turn_status.accept_delivery(session_id, delivery, "old-acceptance", kind="start")
        assert "opened_by_input_id" not in turn_status.status_fields(
            session_id, "running", "response-c"
        )
        # A turn that ends before its running edge cannot lend its tag to the next one.
        ended = turn_status.begin_delivery(session_id, "ended", codex=codex)
        turn_status.accept_delivery(session_id, ended, "response-d", kind="start")
        assert turn_status.status_fields(session_id, "idle", "response-d") == {
            "response_id": "response-d"
        }
        if scenario == "codex-completed-system-error":
            assert turn_status.status_fields(session_id, "failed") == {}
            assert turn_status.status_fields(session_id, "failed", "explicit-response") == {
                "response_id": "explicit-response"
            }
        assert "opened_by_input_id" not in turn_status.status_fields(
            session_id, "running", "terminal-turn"
        )
    finally:
        turn_status.forget(session_id)
    assert turn_status.status_fields(session_id, "running", "after-cleanup") == {}
