"""A Claude Code ``/rewind`` run in the terminal moves the session to a truncated fork."""

from __future__ import annotations

import json
import time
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

    def __init__(self, *, refuse_transfer: bool = False) -> None:
        self.calls: list[tuple[str, str, Any]] = []
        self.refuse_transfer = refuse_transfer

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
        if request.method == "POST" and path == "/v1/sessions/conv_old/fork":
            return httpx.Response(201, json={"id": "conv_fork"})
        if request.method == "POST" and path.endswith("/transfer"):
            return httpx.Response(409 if self.refuse_transfer else 200, json={})
        return httpx.Response(200, json={})

    def paths(self) -> list[tuple[str, str]]:
        return [(method, path) for method, path, _ in self.calls]


async def _rotate(server: _Server, bridge_dir: Path, state, dedupe) -> str | None:
    async with httpx.AsyncClient(
        transport=httpx.MockTransport(server), base_url="http://ap"
    ) as client:
        return await forwarder._maybe_rotate_session_on_rewind(
            client=client,
            session_id="conv_old",
            bridge_dir=bridge_dir,
            state=state,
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
    assert fork["up_to_response_id"].startswith("resp_claude_")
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

    def handler(request: httpx.Request) -> httpx.Response:
        if request.method == "GET":
            return httpx.Response(
                200, json={"id": "conv_old", "agent_id": "ag_claude", "runner_id": "runner_one"}
            )
        if request.method == "POST" and request.url.path == "/v1/sessions":
            return httpx.Response(201, json={"id": "conv_empty"})
        return httpx.Response(200, json={})

    async with httpx.AsyncClient(
        transport=httpx.MockTransport(handler), base_url="http://ap"
    ) as client:
        rotated = await forwarder._maybe_rotate_session_on_rewind(
            client=client,
            session_id="conv_old",
            bridge_dir=bridge_dir,
            state=state,
            dedupe=dedupe,
            agent_name=_AGENT,
        )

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
