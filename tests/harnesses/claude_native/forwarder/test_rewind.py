"""A Claude Code ``/rewind`` run in the terminal moves the session to a truncated fork."""

from __future__ import annotations

import json
import time
from dataclasses import replace
from pathlib import Path
from typing import Any

import httpx
import pytest

import omnigent.harnesses.claude_native.forwarder as forwarder
from omnigent.harnesses.claude_native.bridge import (
    BRIDGE_ID_LABEL_KEY,
    PaneSignals,
    RewindConfirmation,
    prepare_bridge_dir,
    read_active_session_id,
)

_AGENT = "claude-native-ui"


def _records() -> list[dict[str, Any]]:
    """Two finished turns, as Claude writes them."""
    stamp = time.time()

    def prompt(uuid: str, parent: str | None, text: str, age: float) -> dict[str, Any]:
        return {
            "type": "user",
            "uuid": uuid,
            "parentUuid": parent,
            "timestamp": time.strftime("%Y-%m-%dT%H:%M:%S.000Z", time.gmtime(stamp - age)),
            "message": {"role": "user", "content": text},
        }

    def reply(uuid: str, parent: str, text: str) -> dict[str, Any]:
        return {
            "type": "assistant",
            "uuid": uuid,
            "parentUuid": parent,
            "requestId": f"req_{uuid}",
            "message": {
                "role": "assistant",
                "id": f"msg_{uuid}",
                "content": [{"type": "text", "text": text}],
            },
        }

    return [
        prompt("p1", None, "first question", 300),
        reply("a1", "p1", "first answer"),
        {"type": "system", "subtype": "turn_duration", "uuid": "t1", "parentUuid": "a1"},
        prompt("p2", "t1", "second question", 20),
        reply("a2", "p2", "second answer"),
        {"type": "system", "subtype": "turn_duration", "uuid": "t2", "parentUuid": "a2"},
    ]


def _setup(tmp_path: Path, monkeypatch: pytest.MonkeyPatch, extra: list[dict[str, Any]]):
    monkeypatch.setattr("omnigent.harnesses.claude_native.bridge._BRIDGE_ROOT", tmp_path / "root")
    bridge_dir = prepare_bridge_dir("conv_old", bridge_id="bridge_shared", workspace=tmp_path)
    transcript = tmp_path / "session.jsonl"
    lines = [json.dumps(record) for record in _records()]
    transcript.write_text("\n".join(lines) + "\n", encoding="utf-8")
    cursor = transcript.stat().st_size
    with transcript.open("a", encoding="utf-8") as handle:
        for record in extra:
            handle.write(json.dumps(record) + "\n")
    state = forwarder.TranscriptForwardState(
        transcript_path=transcript,
        line_cursor=0,
        byte_offset=cursor,
        cursor_fingerprint=forwarder._jsonl_cursor_fingerprint(transcript, cursor),
    )
    return bridge_dir, transcript, cursor, state


class _Server:
    """Records the requests a rewind rotation makes and answers like Omnigent."""

    def __init__(
        self,
        *,
        refuse_transfer: bool = False,
        lose_transfer_response: bool = False,
        continuations: bool | None = True,
        items_before: list[dict[str, Any]] | None = None,
        items: list[dict[str, Any]] | None = None,
    ) -> None:
        self.calls: list[tuple[str, str, Any]] = []
        self.refuse_transfer = refuse_transfer
        # The transfer happens but its response never arrives.
        self.lose_transfer_response = lose_transfer_response
        # What ``GET /v1/info`` says about continuation forks; ``None`` is a server without it.
        self.continuations = continuations
        # Answer to "the items just before the first rewound-away prompt"; ``None`` is unknown.
        self.items_before = items_before
        # Every item of the session, for a cut inside history a cold resume rebuilt.
        self.items = items

    def __call__(self, request: httpx.Request) -> httpx.Response:
        body = json.loads(request.content) if request.content else None
        self.calls.append((request.method, request.url.path, body))
        path = request.url.path
        if request.method == "GET" and path == "/v1/sessions/conv_old":
            return httpx.Response(
                200,
                json={
                    "id": "conv_old",
                    "title": "Fix login",
                    "agent_id": "ag_claude",
                    "runner_id": "runner_one",
                    "labels": {BRIDGE_ID_LABEL_KEY: "bridge_shared"},
                },
            )
        if request.method == "GET" and path == "/v1/info":
            info: dict[str, Any] = {}
            if self.continuations is not None:
                info["session_fork_continuation"] = self.continuations
            return httpx.Response(200, json=info)
        if request.method == "GET" and path == "/v1/sessions/conv_old/items":
            if "after" in request.url.params:
                if self.items_before is None:
                    return httpx.Response(404, json={})
                return httpx.Response(200, json={"data": self.items_before})
            return httpx.Response(
                200, json={"data": self.items or [], "has_more": False, "last_id": None}
            )
        if request.method == "POST" and path == "/v1/sessions/conv_old/fork":
            return httpx.Response(201, json={"id": "conv_fork"})
        if request.method == "POST" and path.endswith("/transfer"):
            if self.lose_transfer_response:
                raise httpx.ReadTimeout("response lost", request=request)
            return httpx.Response(409 if self.refuse_transfer else 200, json={})
        return httpx.Response(200, json={})

    def paths(self) -> list[tuple[str, str]]:
        return [(method, path) for method, path, _ in self.calls]


async def _plan(state, dedupe):
    return await forwarder._plan_session_rewind(
        state=state,
        dedupe=dedupe,
        agent_name=_AGENT,
        snapshot_end=forwarder._transcript_end_offset(state.transcript_path),
    )


async def _rotate(server: _Server, bridge_dir: Path, state, dedupe) -> str | None:
    """Do what one poll does when it finds a rewind: plan it, then move the session."""
    if state is None:
        return None
    plan = await _plan(state, dedupe)
    if plan is None:
        return None
    async with httpx.AsyncClient(
        transport=httpx.MockTransport(server), base_url="http://ap"
    ) as client:
        return await forwarder._rotate_session_for_rewind(
            client=client,
            session_id="conv_old",
            bridge_dir=bridge_dir,
            plan=plan,
            dedupe=dedupe,
            agent_name=_AGENT,
        )


@pytest.mark.asyncio
async def test_confirmed_rewind_forks_just_before_the_prompt_and_moves_the_terminal(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """
    The dialog's confirmation forks the session before the quoted prompt.

    The fork keeps the source's title and its first turn, gets the live
    terminal's bridge id before the runner is bound so no second Claude
    launches, takes over the terminal, and the old session is told where it went.
    """
    bridge_dir, transcript, _, state = _setup(tmp_path, monkeypatch, [])
    dedupe = forwarder._ForwardDedupeState()
    dedupe.rewind_confirmed = (
        RewindConfirmation(prompt="second question", age_seconds=20),
        time.time(),
    )
    server = _Server()

    rotated = await _rotate(server, bridge_dir, state, dedupe)

    assert rotated == "conv_fork"
    fork = next(body for method, path, body in server.calls if path.endswith("/fork"))
    assert fork["title"] == "Fix login"
    assert fork["continuation"] is True
    from omnigent.harnesses.claude_native.bridge import read_transcript_items_from_offset

    first_reply = next(
        item
        for item in read_transcript_items_from_offset(
            transcript, 0, start_line=0, agent_name=_AGENT
        ).items
        if item.source_id.startswith("a1:")
    )
    assert fork["up_to_response_id"] == first_reply.response_id
    patches = [(path, body) for method, path, body in server.calls if method == "PATCH"]
    assert patches[0] == (
        "/v1/sessions/conv_fork",
        {"labels": {BRIDGE_ID_LABEL_KEY: "bridge_shared"}},
    )
    assert patches[1] == ("/v1/sessions/conv_fork", {"runner_id": "runner_one"})
    assert patches[2] == (
        "/v1/sessions/conv_old",
        {"runner_id": "", "labels": {BRIDGE_ID_LABEL_KEY: "conv_old-cleared"}},
    )
    superseded = next(
        body
        for _, path, body in server.calls
        if path == "/v1/sessions/conv_old/events" and body["type"] == "external_session_superseded"
    )
    assert superseded["data"] == {"target_conversation_id": "conv_fork", "reason": "rewind"}
    assert read_active_session_id(bridge_dir) == "conv_fork"
    saved = forwarder._read_forward_state(bridge_dir)
    assert saved is not None
    assert saved.byte_offset == transcript.stat().st_size
    assert saved.rewound_parent_uuid == "t1"
    assert saved.rewound_resume_offset == saved.byte_offset


@pytest.mark.asyncio
async def test_prompt_after_a_rewind_forks_once_even_when_the_dialog_was_missed(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A prompt continuing from turn 1 is the exact signal; the cursor resumes at that prompt."""
    new_prompt = {
        "type": "user",
        "uuid": "p3",
        "parentUuid": "t1",
        "message": {"role": "user", "content": "second question, reworded"},
    }
    bridge_dir, _transcript, cursor, state = _setup(tmp_path, monkeypatch, [new_prompt])
    server = _Server()
    dedupe = forwarder._ForwardDedupeState()

    rotated = await _rotate(server, bridge_dir, state, dedupe)

    assert rotated == "conv_fork"
    saved = forwarder._read_forward_state(bridge_dir)
    assert saved is not None
    assert saved.byte_offset == cursor
    assert saved.rewound_parent_uuid == "t1"
    assert saved.rewound_resume_offset == saved.byte_offset
    # The new session's own cursor already knows this rewind, so its prompt is ordinary.
    assert await _rotate(server, bridge_dir, saved, forwarder._ForwardDedupeState()) is None


@pytest.mark.asyncio
async def test_rewind_before_the_first_prompt_continues_in_a_fresh_session(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Nothing is kept, so the replacement is created empty as for ``/clear``."""
    bridge_dir, _, _, state = _setup(tmp_path, monkeypatch, [])
    dedupe = forwarder._ForwardDedupeState()
    dedupe.rewind_confirmed = (
        RewindConfirmation(prompt="first question", age_seconds=300, age_unit_seconds=1),
        time.time(),
    )

    requests: list[tuple[str, str]] = []

    def handler(request: httpx.Request) -> httpx.Response:
        requests.append((request.method, request.url.path))
        if request.method == "GET" and request.url.path == "/v1/sessions/conv_old":
            return httpx.Response(
                200, json={"id": "conv_old", "agent_id": "ag_claude", "runner_id": "runner_one"}
            )
        if request.method == "GET" and request.url.path == "/v1/info":
            return httpx.Response(200, json={"session_fork_continuation": True})
        if request.method == "GET":
            return httpx.Response(404, json={})
        if request.method == "POST" and request.url.path == "/v1/sessions":
            return httpx.Response(201, json={"id": "conv_empty"})
        return httpx.Response(200, json={})

    plan = await _plan(state, dedupe)
    assert plan is not None
    async with httpx.AsyncClient(
        transport=httpx.MockTransport(handler), base_url="http://ap"
    ) as client:
        rotated = await forwarder._rotate_session_for_rewind(
            client=client,
            session_id="conv_old",
            bridge_dir=bridge_dir,
            plan=plan,
            dedupe=dedupe,
            agent_name=_AGENT,
        )

    assert ("POST", "/v1/sessions") in requests
    assert ("POST", "/v1/sessions/conv_old/fork") not in requests
    assert rotated == "conv_empty"


@pytest.mark.asyncio
async def test_failed_rewind_move_is_not_retried_every_poll(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A refused terminal transfer is logged once; the next poll does not fork again."""
    new_prompt = {
        "type": "user",
        "uuid": "p3",
        "parentUuid": "t1",
        "message": {"role": "user", "content": "second question, reworded"},
    }
    bridge_dir, _, _, state = _setup(tmp_path, monkeypatch, [new_prompt])
    server = _Server(refuse_transfer=True)
    dedupe = forwarder._ForwardDedupeState()

    assert await _rotate(server, bridge_dir, state, dedupe) is None
    forks = [path for _, path in server.paths() if path.endswith("/fork")]
    assert await _rotate(server, bridge_dir, state, dedupe) is None

    assert [path for _, path in server.paths() if path.endswith("/fork")] == forks
    assert read_active_session_id(bridge_dir) != "conv_fork"


@pytest.mark.asyncio
async def test_fork_that_never_received_the_terminal_is_deleted(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A refused transfer must not leave the new fork behind in the sidebar."""
    new_prompt = {
        "type": "user",
        "uuid": "p3",
        "parentUuid": "t1",
        "message": {"role": "user", "content": "second question, reworded"},
    }
    bridge_dir, _, _, state = _setup(tmp_path, monkeypatch, [new_prompt])
    server = _Server(refuse_transfer=True)

    assert await _rotate(server, bridge_dir, state, forwarder._ForwardDedupeState()) is None

    assert ("DELETE", "/v1/sessions/conv_fork") in server.paths()
    # The old session was never re-keyed or released.
    assert ("PATCH", "/v1/sessions/conv_old") not in server.paths()


@pytest.mark.asyncio
async def test_no_rewind_without_a_cursor_or_a_new_prompt(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A poll with nothing new makes no request at all."""
    bridge_dir, _, _, state = _setup(tmp_path, monkeypatch, [])
    server = _Server()
    dedupe = forwarder._ForwardDedupeState()

    assert await _rotate(server, bridge_dir, None, dedupe) is None
    assert await _rotate(server, bridge_dir, state, dedupe) is None
    assert server.calls == []


def _dialog(prompt: str = "second question") -> PaneSignals:
    return PaneSignals(rewind_confirmation=RewindConfirmation(prompt=prompt, age_seconds=20))


def test_restored_prompt_in_the_input_box_confirms_the_rewind() -> None:
    """The dialog closing with its prompt back in the input box means it was restored."""
    dedupe = forwarder._ForwardDedupeState()

    forwarder._track_rewind_confirmation(_dialog(), dedupe)
    assert dedupe.rewind_pending is not None
    assert dedupe.rewind_confirmed is None

    forwarder._track_rewind_confirmation(PaneSignals(composer_draft="second question"), dedupe)
    assert dedupe.rewind_pending is None
    assert dedupe.rewind_confirmed is not None
    assert dedupe.rewind_confirmed[0].prompt == "second question"


def test_dialog_closed_with_an_empty_input_box_is_given_up_on() -> None:
    """``Never mind`` and Escape leave the input box empty, so nothing is confirmed."""
    dedupe = forwarder._ForwardDedupeState()
    forwarder._track_rewind_confirmation(_dialog(), dedupe)

    for _ in range(forwarder._REWIND_RESTORE_POLLS):
        forwarder._track_rewind_confirmation(PaneSignals(composer_draft=""), dedupe)

    assert dedupe.rewind_pending is None
    assert dedupe.rewind_confirmed is None


def test_first_empty_input_frame_does_not_end_the_wait() -> None:
    """Claude can draw an empty input box before the restored prompt appears."""
    dedupe = forwarder._ForwardDedupeState()
    forwarder._track_rewind_confirmation(_dialog(), dedupe)

    forwarder._track_rewind_confirmation(PaneSignals(composer_draft=""), dedupe)
    forwarder._track_rewind_confirmation(PaneSignals(composer_draft="second question"), dedupe)

    assert dedupe.rewind_confirmed is not None


def test_a_dialog_for_another_prompt_replaces_the_pending_one() -> None:
    """Moving the selection re-quotes; the age is dated from the newest dialog."""
    dedupe = forwarder._ForwardDedupeState()
    forwarder._track_rewind_confirmation(_dialog("first question"), dedupe)
    forwarder._track_rewind_confirmation(_dialog("second question"), dedupe)

    assert dedupe.rewind_pending is not None
    assert dedupe.rewind_pending[0].prompt == "second question"


@pytest.mark.asyncio
async def test_cut_is_the_response_the_server_stored_before_the_rewound_prompt(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """The fork keeps through the id the server holds, not the one the transcript implies."""
    bridge_dir, _, _, state = _setup(tmp_path, monkeypatch, [])
    dedupe = forwarder._ForwardDedupeState()
    dedupe.rewind_confirmed = (
        RewindConfirmation(prompt="second question", age_seconds=20),
        time.time(),
    )
    server = _Server(items_before=[{"id": "item_a", "response_id": "resp_stored_by_server"}])

    assert await _rotate(server, bridge_dir, state, dedupe) == "conv_fork"

    fork = next(body for _, path, body in server.calls if path.endswith("/fork"))
    assert fork["up_to_response_id"] == "resp_stored_by_server"


@pytest.mark.asyncio
async def test_cut_inside_history_a_cold_resume_rebuilt_is_found_from_the_items(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """
    A rewound prompt that is itself rebuilt history is not an item the server can place.

    A cold resume rebuilds earlier turns under uuids derived from the stored item
    ids, so the rewound prompt is matched to its item that way and the cut is
    the response before it.
    """
    from omnigent.harnesses.claude_native.main import _synthetic_claude_transcript_uuid

    rebuilt_uuid = _synthetic_claude_transcript_uuid(
        session_id="conv_old",
        external_session_id="claude_session",
        item={"id": "item_second"},
        index=0,
    )
    records = _records()
    for record in records:
        record["sessionId"] = "claude_session"
    records[3]["uuid"] = rebuilt_uuid
    records[4]["parentUuid"] = rebuilt_uuid
    monkeypatch.setattr("omnigent.harnesses.claude_native.bridge._BRIDGE_ROOT", tmp_path / "root")
    bridge_dir = prepare_bridge_dir("conv_old", bridge_id="bridge_shared", workspace=tmp_path)
    transcript = tmp_path / "session.jsonl"
    transcript.write_text("\n".join(json.dumps(r) for r in records) + "\n", encoding="utf-8")
    end = transcript.stat().st_size
    state = forwarder.TranscriptForwardState(
        transcript_path=transcript,
        line_cursor=0,
        byte_offset=end,
        cursor_fingerprint=forwarder._jsonl_cursor_fingerprint(transcript, end),
    )
    dedupe = forwarder._ForwardDedupeState()
    dedupe.rewind_confirmed = (
        RewindConfirmation(prompt="second question", age_seconds=20),
        time.time(),
    )
    server = _Server(
        items=[
            {"id": "item_first", "response_id": "resp_first"},
            {"id": "item_second", "response_id": "resp_second"},
        ]
    )

    assert await _rotate(server, bridge_dir, state, dedupe) == "conv_fork"

    fork = next(body for _, path, body in server.calls if path.endswith("/fork"))
    assert fork["up_to_response_id"] == "resp_first"


@pytest.mark.asyncio
async def test_prompt_written_after_the_snapshot_is_not_skipped_by_the_new_session(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """
    The new session's cursor is the snapshot the rewind was decided on.

    The restored prompt is submitted right after the dialog is confirmed. The
    cursor must stay before it, however far the file has grown since.
    """
    bridge_dir, transcript, cursor, state = _setup(tmp_path, monkeypatch, [])
    dedupe = forwarder._ForwardDedupeState()
    dedupe.rewind_confirmed = (
        RewindConfirmation(prompt="second question", age_seconds=20),
        time.time(),
    )
    plan = await _plan(state, dedupe)
    assert plan is not None
    with transcript.open("a", encoding="utf-8") as handle:
        handle.write(
            json.dumps(
                {
                    "type": "user",
                    "uuid": "p3",
                    "parentUuid": "t1",
                    "message": {"role": "user", "content": "second question, reworded"},
                }
            )
            + "\n"
        )
    server = _Server()
    async with httpx.AsyncClient(
        transport=httpx.MockTransport(server), base_url="http://ap"
    ) as client:
        await forwarder._rotate_session_for_rewind(
            client=client,
            session_id="conv_old",
            bridge_dir=bridge_dir,
            plan=plan,
            dedupe=dedupe,
            agent_name=_AGENT,
        )

    saved = forwarder._read_forward_state(bridge_dir)
    assert saved is not None
    assert saved.byte_offset == cursor < transcript.stat().st_size


@pytest.mark.asyncio
async def test_confirmed_rewind_resumes_at_a_prompt_already_written(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """When the restored prompt is already in the snapshot, the new session starts at it."""
    new_prompt = {
        "type": "user",
        "uuid": "p3",
        "parentUuid": "t1",
        "message": {"role": "user", "content": "second question, reworded"},
    }
    _, _, cursor, state = _setup(tmp_path, monkeypatch, [new_prompt])
    dedupe = forwarder._ForwardDedupeState()
    dedupe.rewind_confirmed = (
        RewindConfirmation(prompt="second question", age_seconds=20),
        time.time(),
    )

    plan = await _plan(state, dedupe)

    assert plan is not None
    assert plan.resume_offset == cursor
    assert plan.from_dialog


@pytest.mark.asyncio
async def test_second_rewind_to_the_same_point_is_found_after_the_first(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Only the prompt right after a rewind is exempt; a later one to the same record is not."""
    first = {
        "type": "user",
        "uuid": "p3",
        "parentUuid": "t1",
        "message": {"role": "user", "content": "second question, reworded"},
    }
    reply = {
        "type": "assistant",
        "uuid": "a3",
        "parentUuid": "p3",
        "requestId": "req_a3",
        "message": {
            "role": "assistant",
            "id": "msg_a3",
            "content": [{"type": "text", "text": "x"}],
        },
    }
    second = {
        "type": "user",
        "uuid": "p4",
        "parentUuid": "t1",
        "message": {"role": "user", "content": "second question, third try"},
    }
    _, transcript, cursor, state = _setup(tmp_path, monkeypatch, [first, reply])
    marked = replace(state, rewound_parent_uuid="t1", rewound_resume_offset=cursor)
    after_reply = transcript.stat().st_size
    with transcript.open("a", encoding="utf-8") as handle:
        handle.write(json.dumps(second) + "\n")
    caught_up = replace(
        marked,
        byte_offset=after_reply,
        cursor_fingerprint=forwarder._jsonl_cursor_fingerprint(transcript, after_reply),
    )

    # The first continuation, still unread, is the exempt one.
    assert (
        await forwarder._plan_session_rewind(
            state=replace(marked, byte_offset=cursor),
            dedupe=forwarder._ForwardDedupeState(),
            agent_name=_AGENT,
            snapshot_end=after_reply,
        )
        is None
    )
    plan = await _plan(caught_up, forwarder._ForwardDedupeState())

    assert plan is not None
    assert plan.point.parent_uuid == "t1"


@pytest.mark.asyncio
async def test_backlog_with_an_ordinary_prompt_before_the_rewinding_one(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """The old session keeps what came before the rewinding prompt; the new one starts at it."""
    ordinary = {
        "type": "user",
        "uuid": "p3",
        "parentUuid": "t2",
        "message": {"role": "user", "content": "third question"},
    }
    reply = {
        "type": "assistant",
        "uuid": "a3",
        "parentUuid": "p3",
        "requestId": "req_a3",
        "message": {
            "role": "assistant",
            "id": "msg_a3",
            "content": [{"type": "text", "text": "x"}],
        },
    }
    end = {"type": "system", "subtype": "turn_duration", "uuid": "t3", "parentUuid": "a3"}
    rewinding = {
        "type": "user",
        "uuid": "p4",
        "parentUuid": "t1",
        "message": {"role": "user", "content": "second question, reworded"},
    }
    _, _, cursor, state = _setup(tmp_path, monkeypatch, [ordinary, reply, end, rewinding])

    plan = await _plan(state, forwarder._ForwardDedupeState())

    assert plan is not None
    assert plan.resume_offset > cursor
    assert plan.point.parent_uuid == "t1"


@pytest.mark.asyncio
async def test_items_are_forwarded_only_up_to_the_snapshot(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A prompt written after the snapshot is neither posted nor passed by the cursor."""
    later = {
        "type": "user",
        "uuid": "p3",
        "parentUuid": "t2",
        "message": {"role": "user", "content": "third question"},
    }
    bridge_dir, transcript, cursor, state = _setup(tmp_path, monkeypatch, [])
    snapshot_end = cursor
    with transcript.open("a", encoding="utf-8") as handle:
        handle.write(json.dumps(later) + "\n")
    posted: list[Any] = []

    def handler(request: httpx.Request) -> httpx.Response:
        posted.append(json.loads(request.content))
        return httpx.Response(202, json={})

    async with httpx.AsyncClient(
        transport=httpx.MockTransport(handler), base_url="http://ap"
    ) as client:
        result = await forwarder._forward_available_items(
            client=client,
            session_id="conv_old",
            bridge_dir=bridge_dir,
            agent_name=_AGENT,
            state=state,
            retry_tracker=forwarder._PostRetryTracker(),
            dedupe=forwarder._ForwardDedupeState(),
            end_offset=snapshot_end,
        )

    assert posted == []
    assert result.byte_offset == snapshot_end


@pytest.mark.asyncio
async def test_fork_is_kept_when_the_transfer_result_is_unknown(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """
    A lost transfer response may follow a transfer that happened.

    Deleting the fork then would close the live terminal it now owns, so only a
    refusal removes it.
    """
    new_prompt = {
        "type": "user",
        "uuid": "p3",
        "parentUuid": "t1",
        "message": {"role": "user", "content": "second question, reworded"},
    }
    bridge_dir, _, _, state = _setup(tmp_path, monkeypatch, [new_prompt])
    server = _Server(lose_transfer_response=True)

    assert await _rotate(server, bridge_dir, state, forwarder._ForwardDedupeState()) is None

    assert ("POST", "/v1/sessions/conv_fork") not in server.paths()
    assert not any(method == "DELETE" for method, _ in server.paths())


def test_hooks_cutoff_is_taken_before_the_transcript_snapshot(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A reply and its Stop written between the two reads are both left for the next poll."""
    hooks = tmp_path / "hooks.jsonl"
    hooks.write_text("one\n", encoding="utf-8")
    transcript = tmp_path / "t.jsonl"
    transcript.write_text("a\n", encoding="utf-8")
    real_end = forwarder._transcript_end_offset

    def end_after_stop(path: Path) -> int:
        # Claude finishes the reply and fires Stop just as the transcript is measured.
        with transcript.open("a", encoding="utf-8") as handle:
            handle.write("reply\n")
        with hooks.open("a", encoding="utf-8") as handle:
            handle.write("stop\n")
        return real_end(path)

    monkeypatch.setattr(forwarder, "_transcript_end_offset", end_after_stop)

    cutoff, end = forwarder._poll_snapshot(hooks, transcript)

    # The Stop is past the cutoff, so it waits for the poll that also sees the reply.
    assert cutoff == len("one\n")
    assert end == transcript.stat().st_size


@pytest.mark.asyncio
@pytest.mark.parametrize("continuations", [False, None], ids=["flag-off", "older-server"])
async def test_rewind_is_left_alone_when_the_server_takes_no_continuation_forks(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, continuations: bool | None
) -> None:
    """
    With the feature off, or on a server that predates it, nothing is forked or moved.

    A terminal rewind then behaves as it did before: the chat stays on the old session.
    The prompt that continues it is not offered again.
    """
    new_prompt = {
        "type": "user",
        "uuid": "p3",
        "parentUuid": "t1",
        "message": {"role": "user", "content": "second question, reworded"},
    }
    bridge_dir, _, _, state = _setup(tmp_path, monkeypatch, [new_prompt])
    dedupe = forwarder._ForwardDedupeState()
    server = _Server(continuations=continuations)

    assert await _rotate(server, bridge_dir, state, dedupe) is None
    assert await _rotate(server, bridge_dir, state, dedupe) is None

    assert server.paths().count(("GET", "/v1/info")) == 1
    assert not any(method != "GET" for method, _ in server.paths())
    assert read_active_session_id(bridge_dir) != "conv_fork"
