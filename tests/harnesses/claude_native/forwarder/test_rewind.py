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
        # Which session owns the live terminal, as the runner would say.
        self.terminal_owner = "conv_old"
        # Whether the transfer is refused or lost *before* it happens, not after.
        self.lose_transfer_before_commit = False
        # While set, the runner cannot say who owns the terminal.
        self.terminal_unreadable = False
        # The transfer answers 429 this many times before it is acted on.
        self.transfer_rate_limits = 0
        # Paged answers for "the items just before the rewound prompt", by the ``after`` asked
        # for; the key ``"*"`` is the first page. Replaces ``items_before`` when set.
        self.items_before_pages: dict[str, dict[str, Any]] | None = None
        # Paths that answer 429 this many times before being acted on, e.g. the fork POST.
        self.rate_limited_paths: dict[tuple[str, str], int] = {}
        # The old session's release PATCH fails at the transport this many times first.
        self.release_failures = 0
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
        if self.rate_limited_paths.get((request.method, path)):
            self.rate_limited_paths[(request.method, path)] -= 1
            return httpx.Response(429, headers={"Retry-After": "0"}, json={})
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
            if "after" in request.url.params and self.items_before_pages is not None:
                after = request.url.params["after"]
                page = self.items_before_pages.get(after, self.items_before_pages["*"])
                return httpx.Response(200, json=page)
            if "after" in request.url.params:
                if self.items_before is None:
                    return httpx.Response(404, json={})
                return httpx.Response(200, json={"data": self.items_before})
            return httpx.Response(
                200, json={"data": self.items or [], "has_more": False, "last_id": None}
            )
        if request.method == "POST" and path == "/v1/sessions/conv_old/fork":
            return httpx.Response(201, json={"id": "conv_fork"})
        if (
            request.method == "PATCH"
            and path == "/v1/sessions/conv_old"
            and (body and body.get("runner_id") == "" and self.release_failures)
        ):
            self.release_failures -= 1
            raise httpx.ConnectError("connection dropped", request=request)
        if request.method == "GET" and "/resources/terminals/" in path:
            if self.terminal_unreadable:
                return httpx.Response(503, json={})
            owner = path.split("/")[3]
            return httpx.Response(200 if owner == self.terminal_owner else 404, json={})
        if request.method == "POST" and path.endswith("/transfer"):
            if self.transfer_rate_limits:
                self.transfer_rate_limits -= 1
                return httpx.Response(429, headers={"Retry-After": "0"}, json={})
            if self.refuse_transfer:
                return httpx.Response(409, json={})
            if not self.lose_transfer_before_commit:
                self.terminal_owner = "conv_fork"
            if self.lose_transfer_response:
                raise httpx.ReadTimeout("response lost", request=request)
            return httpx.Response(200, json={})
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
async def test_rewind_before_the_first_prompt_is_an_empty_continuation_of_the_source(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """
    Nothing is kept, yet the replacement is still the source's continuation.

    An ordinary new session would take the creation defaults, such as default public
    access, instead of the source's sharing; the continuation fork copies no items and
    is shared as the source is.
    """
    bridge_dir, _, _, state = _setup(tmp_path, monkeypatch, [])
    dedupe = forwarder._ForwardDedupeState()
    dedupe.rewind_confirmed = (
        RewindConfirmation(prompt="first question", age_seconds=300, age_unit_seconds=1),
        time.time(),
    )
    server = _Server()

    rotated = await _rotate(server, bridge_dir, state, dedupe)

    assert rotated == "conv_fork"
    fork = next(body for method, path, body in server.calls if path.endswith("/fork"))
    assert fork["continuation"] is True
    assert fork["empty"] is True
    assert "up_to_response_id" not in fork
    assert ("POST", "/v1/sessions") not in server.paths()
    assert read_active_session_id(bridge_dir) == "conv_fork"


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


async def _reconcile(server: _Server, bridge_dir: Path, dedupe) -> str | None:
    """Do what the next poll does about a rewind whose transfer result was lost."""
    async with httpx.AsyncClient(
        transport=httpx.MockTransport(server), base_url="http://ap"
    ) as client:
        return await forwarder._reconcile_rewind_transfer(
            client=client,
            bridge_dir=bridge_dir,
            dedupe=dedupe,
            agent_name=_AGENT,
        )


_REWORDED = {
    "type": "user",
    "uuid": "p3",
    "parentUuid": "t1",
    "message": {"role": "user", "content": "second question, reworded"},
}


@pytest.mark.asyncio
async def test_committed_transfer_with_a_lost_response_is_finished_on_the_next_poll(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """
    The move commits but its response never arrives: the next poll finishes the rewind.

    The fork is kept, not deleted, since it owns the live terminal. Asking which session
    owns the terminal then completes the bridge, the cursor and the old session's notice
    exactly as an answered transfer would have.
    """
    bridge_dir, _, _, state = _setup(tmp_path, monkeypatch, [_REWORDED])
    dedupe = forwarder._ForwardDedupeState()
    server = _Server(lose_transfer_response=True)

    assert await _rotate(server, bridge_dir, state, dedupe) is None

    assert dedupe.rewind_transfer_pending is not None
    assert not any(method == "DELETE" for method, _ in server.paths())
    assert read_active_session_id(bridge_dir) != "conv_fork"

    assert await _reconcile(server, bridge_dir, dedupe) == "conv_fork"

    assert dedupe.rewind_transfer_pending is None
    assert read_active_session_id(bridge_dir) == "conv_fork"
    assert not any(method == "DELETE" for method, _ in server.paths())
    patched_old = [
        body
        for method, path, body in server.calls
        if method == "PATCH" and path == "/v1/sessions/conv_old"
    ]
    assert patched_old
    assert patched_old[-1]["labels"] == {BRIDGE_ID_LABEL_KEY: "conv_old-cleared"}
    assert any(
        path == "/v1/sessions/conv_old/events" and body["type"] == "external_session_superseded"
        for _, path, body in server.calls
    )


@pytest.mark.asyncio
async def test_transfer_that_never_happened_removes_the_unplaced_fork(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A lost response with the old session still holding the terminal means nothing moved."""
    bridge_dir, _, _, state = _setup(tmp_path, monkeypatch, [_REWORDED])
    dedupe = forwarder._ForwardDedupeState()
    server = _Server(lose_transfer_response=True)
    server.lose_transfer_before_commit = True

    assert await _rotate(server, bridge_dir, state, dedupe) is None
    assert await _reconcile(server, bridge_dir, dedupe) is None

    assert dedupe.rewind_transfer_pending is None
    assert ("DELETE", "/v1/sessions/conv_fork") in server.paths()
    assert read_active_session_id(bridge_dir) != "conv_fork"


@pytest.mark.asyncio
async def test_undecided_transfer_is_asked_again_then_given_up_on(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """With neither session reporting the terminal, the fork is kept and asking is bounded."""
    bridge_dir, _, _, state = _setup(tmp_path, monkeypatch, [_REWORDED])
    dedupe = forwarder._ForwardDedupeState()
    server = _Server(lose_transfer_response=True)
    server.lose_transfer_before_commit = True
    server.terminal_owner = "nobody"

    assert await _rotate(server, bridge_dir, state, dedupe) is None
    for _ in range(forwarder._REWIND_RECONCILE_POLLS):
        assert dedupe.rewind_transfer_pending is not None
        assert await _reconcile(server, bridge_dir, dedupe) is None

    assert dedupe.rewind_transfer_pending is None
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


_CONTINUATION = [
    _REWORDED,
    {
        "type": "assistant",
        "uuid": "a3",
        "parentUuid": "p3",
        "requestId": "req_a3",
        "message": {
            "role": "assistant",
            "id": "msg_a3",
            "content": [{"type": "text", "text": "a different answer"}],
        },
    },
]


def _posted_texts(server: _Server, session_id: str) -> list[str]:
    """Texts of the transcript items posted to *session_id*, in order."""
    texts: list[str] = []
    for method, path, body in server.calls:
        if method != "POST" or path != f"/v1/sessions/{session_id}/events":
            continue
        for event in body["events"] if isinstance(body, dict) and "events" in body else [body]:
            data = event.get("data") if isinstance(event, dict) else None
            item = data.get("item_data") if isinstance(data, dict) else None
            for part in (item or {}).get("content", []) or []:
                if isinstance(part, dict) and "text" in part:
                    texts.append(part["text"])
    return texts


async def _run_poll_loop(
    server: _Server,
    bridge_dir: Path,
    transcript: Path,
    state,
    monkeypatch: pytest.MonkeyPatch,
    *,
    until,
    timeout_s: float = 15.0,
) -> None:
    """Run the real poll loop against *server* until ``until()`` holds."""
    import asyncio

    from omnigent import cli_auth
    from omnigent.harnesses.claude_native import bridge as bridge_module

    real_open = cli_auth.open_server_client

    def open_client(url: str, **kwargs: Any) -> httpx.AsyncClient:
        kwargs["transport"] = httpx.MockTransport(server)
        return real_open("http://ap", **kwargs)

    monkeypatch.setattr(cli_auth, "open_server_client", open_client)
    state_file = bridge_dir / bridge_module._STATE_FILE
    saved = json.loads(state_file.read_text(encoding="utf-8")) if state_file.exists() else {}
    saved["transcript_path"] = str(transcript)
    state_file.write_text(json.dumps(saved), encoding="utf-8")
    forwarder._write_forward_state(bridge_dir, state)
    task = asyncio.create_task(
        forwarder.forward_claude_transcript_to_session(
            base_url="http://ap",
            headers={},
            session_id="conv_old",
            bridge_dir=bridge_dir,
            agent_name=_AGENT,
            start_at_end=False,
            poll_interval_s=0.01,
        )
    )
    try:
        deadline = time.monotonic() + timeout_s
        while not until():
            assert time.monotonic() < deadline, "the poll loop did not get there"
            assert not task.done(), task.exception()
            await asyncio.sleep(0.01)
    finally:
        task.cancel()
        with pytest.raises(asyncio.CancelledError):
            await task


@pytest.mark.asyncio
async def test_poll_loop_forwards_nothing_while_the_terminal_owner_is_unknown(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """
    An unanswered transfer pauses forwarding; the continuation is posted once, to the fork.

    The transfer commits but its response is lost, and the runner cannot yet say who owns
    the terminal. The branch's prompt and reply are already written, so forwarding on as
    if nothing had been found would post them to the source and then, once the fork is
    known to own the terminal, again to the fork.
    """
    bridge_dir, transcript, cursor, state = _setup(tmp_path, monkeypatch, _CONTINUATION)
    server = _Server(lose_transfer_response=True)
    server.terminal_unreadable = True

    def undecided_for_a_while() -> bool:
        return (
            sum(1 for m, p, _ in server.calls if m == "GET" and "/resources/terminals/" in p) >= 6
        )

    await _run_poll_loop(
        server, bridge_dir, transcript, state, monkeypatch, until=undecided_for_a_while
    )

    assert ("POST", "/v1/sessions/conv_old/events") not in server.paths() or not any(
        text in _posted_texts(server, "conv_old")
        for text in ("second question, reworded", "a different answer")
    )
    assert read_active_session_id(bridge_dir) != "conv_fork"
    assert forwarder._read_forward_state(bridge_dir).byte_offset == cursor

    server.terminal_unreadable = False
    await _run_poll_loop(
        server,
        bridge_dir,
        transcript,
        forwarder._read_forward_state(bridge_dir),
        monkeypatch,
        until=lambda: "a different answer" in _posted_texts(server, "conv_fork"),
    )

    assert read_active_session_id(bridge_dir) == "conv_fork"
    assert _posted_texts(server, "conv_fork").count("second question, reworded") == 1
    assert _posted_texts(server, "conv_fork").count("a different answer") == 1
    assert "second question, reworded" not in _posted_texts(server, "conv_old")
    assert "a different answer" not in _posted_texts(server, "conv_old")


@pytest.mark.asyncio
async def test_a_transport_failure_after_the_transfer_still_finishes_the_rewind(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """
    The terminal moved, then releasing the old session dropped: nothing is lost.

    The cursor and the old session's notice are still done and the continuation is
    forwarded to the fork; the release is retried by later polls on its own.
    """
    bridge_dir, transcript, _, state = _setup(tmp_path, monkeypatch, _CONTINUATION)
    server = _Server()
    server.release_failures = 2

    def released() -> bool:
        return sum(
            1
            for m, p, b in server.calls
            if m == "PATCH" and p == "/v1/sessions/conv_old" and b.get("runner_id") == ""
        ) >= 3 and "a different answer" in _posted_texts(server, "conv_fork")

    await _run_poll_loop(server, bridge_dir, transcript, state, monkeypatch, until=released)

    assert read_active_session_id(bridge_dir) == "conv_fork"
    assert not any(method == "DELETE" for method, _ in server.paths())
    assert any(
        path == "/v1/sessions/conv_old/events" and body["type"] == "external_session_superseded"
        for _, path, body in server.calls
        if isinstance(body, dict) and "type" in body
    )
    assert _posted_texts(server, "conv_fork").count("second question, reworded") == 1
    assert "second question, reworded" not in _posted_texts(server, "conv_old")


@pytest.mark.asyncio
async def test_finalization_that_fails_after_the_transfer_is_retried_not_dropped(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A cursor write that fails once leaves the committed rewind pending, then completes it."""
    bridge_dir, _, _, state = _setup(tmp_path, monkeypatch, [_REWORDED])
    dedupe = forwarder._ForwardDedupeState()
    server = _Server()
    real_write = forwarder._write_forward_state_async
    failures = [OSError("disk full")]

    async def flaky(bridge: Path, forward_state: Any) -> None:
        if failures:
            raise failures.pop()
        await real_write(bridge, forward_state)

    monkeypatch.setattr(forwarder, "_write_forward_state_async", flaky)

    assert await _rotate(server, bridge_dir, state, dedupe) is None
    pending = dedupe.rewind_transfer_pending
    assert pending is not None and pending.committed and pending.bridged
    assert not pending.cursor_written
    assert not any(method == "DELETE" for method, _ in server.paths())

    assert await _reconcile(server, bridge_dir, dedupe) == "conv_fork"

    assert dedupe.rewind_transfer_pending is None
    assert forwarder._read_forward_state(bridge_dir).rewound_resume_offset is not None
    assert any(
        path == "/v1/sessions/conv_old/events"
        and body.get("type") == "external_session_superseded"
        for _, path, body in server.calls
        if isinstance(body, dict)
    )


def test_a_backlog_past_what_rewind_looked_at_is_not_forwarded(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """
    A branching prompt beyond the checked stretch is left for a later poll, not skipped.

    A stalled forwarder can come back to more than the rewind check reads. Forwarding the
    whole backlog would move the cursor past a prompt nothing had looked at.
    """
    from omnigent.harnesses.claude_native import rewind as rewind_module

    filler = {
        "type": "system",
        "subtype": "local_command",
        "uuid": "f",
        "parentUuid": "t2",
        "content": "x" * 4000,
    }
    _, transcript, cursor, _ = _setup(tmp_path, monkeypatch, [])
    monkeypatch.setattr(rewind_module, "_TAIL_SCAN_BYTES", 64 * 1024)
    with transcript.open("a", encoding="utf-8") as handle:
        for n in range(40):
            handle.write(json.dumps({**filler, "uuid": f"f{n}"}) + "\n")
        handle.write(json.dumps(_REWORDED) + "\n")
    end = transcript.stat().st_size

    examined = rewind_module.examined_end(transcript, cursor=cursor, end=end)

    assert cursor < examined < end
    with transcript.open("rb") as handle:
        handle.seek(examined - 1)
        assert handle.read(1) == b"\n"
    # The first poll cannot see the branching prompt; the poll that reaches it does.
    assert (
        rewind_module.find_branched_prompt(
            transcript, cursor=cursor, end=examined, agent_name=_AGENT
        )
        is None
    )
    assert rewind_module.examined_end(transcript, cursor=examined, end=end) == end or (
        examined < rewind_module.examined_end(transcript, cursor=examined, end=end) <= end
    )
    cursor = examined
    while (next_end := rewind_module.examined_end(transcript, cursor=cursor, end=end)) < end:
        cursor = next_end
    assert (
        rewind_module.find_branched_prompt(transcript, cursor=cursor, end=end, agent_name=_AGENT)
        is not None
    )


@pytest.mark.asyncio
async def test_rate_limited_terminal_transfer_is_sent_again_not_treated_as_a_refusal(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A 429 on the transfer waits and retries; the fork is not deleted and the rewind moves."""
    from omnigent.util import http_retry

    async def no_wait(_seconds: float) -> None:
        return None

    monkeypatch.setattr(http_retry.asyncio, "sleep", no_wait)
    bridge_dir, _, _, state = _setup(tmp_path, monkeypatch, [_REWORDED])
    server = _Server()
    server.transfer_rate_limits = 1

    rotated = await _rotate(server, bridge_dir, state, forwarder._ForwardDedupeState())

    assert rotated == "conv_fork"
    assert not any(method == "DELETE" for method, _ in server.paths())
    assert sum(1 for m, p in server.paths() if m == "POST" and p.endswith("/transfer")) == 2


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "limited", [("GET", "/v1/sessions/conv_old"), ("POST", "/v1/sessions/conv_old/fork")]
)
async def test_rate_limit_before_the_transfer_is_waited_out(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, limited: tuple[str, str]
) -> None:
    """A 429 on the snapshot read or the fork is sent again; it is not an unsent rewind."""
    from omnigent.util import http_retry

    async def no_wait(_seconds: float) -> None:
        return None

    monkeypatch.setattr(http_retry.asyncio, "sleep", no_wait)
    bridge_dir, _, _, state = _setup(tmp_path, monkeypatch, [_REWORDED])
    server = _Server()
    server.rate_limited_paths[limited] = 1

    assert await _rotate(server, bridge_dir, state, forwarder._ForwardDedupeState()) == "conv_fork"
    assert sum(1 for call in server.paths() if call == limited) >= 2
    # The refused fork is sent again; the one that went through is the only fork made.
    assert sum(1 for m, p in server.paths() if m == "POST" and p.endswith("/fork")) <= 2
    assert not any(method == "DELETE" for method, _ in server.paths())


@pytest.mark.asyncio
async def test_rate_limit_that_outlasts_the_wait_keeps_the_rewind_for_the_next_poll(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Nothing moved, so the plan is kept (and old-session forwarding paused), not consumed."""
    bridge_dir, _, _, state = _setup(tmp_path, monkeypatch, [_REWORDED])
    dedupe = forwarder._ForwardDedupeState()
    server = _Server()
    # A Retry-After beyond the budget stops the wait at once with the 429.
    real = server.__call__

    def long_retry_after(request: httpx.Request) -> httpx.Response:
        if request.method == "POST" and request.url.path.endswith("/fork") and server.blocked:
            return httpx.Response(429, headers={"Retry-After": "9999"}, json={})
        return real(request)

    server.blocked = True  # type: ignore[attr-defined]
    plan = await _plan(state, dedupe)
    assert plan is not None
    transport = httpx.MockTransport(long_retry_after)
    async with httpx.AsyncClient(transport=transport, base_url="http://ap") as client:
        first = await forwarder._rotate_session_for_rewind(
            client=client,
            session_id="conv_old",
            bridge_dir=bridge_dir,
            plan=plan,
            dedupe=dedupe,
            agent_name=_AGENT,
        )
        assert first is None
        assert dedupe.rewind_retry is not None
        assert dedupe.rewind_retry.plan is plan
        assert not any(method == "DELETE" for method, _ in server.paths())

        server.blocked = False  # type: ignore[attr-defined]
        second = await forwarder._rotate_session_for_rewind(
            client=client,
            session_id="conv_old",
            bridge_dir=bridge_dir,
            plan=dedupe.rewind_retry.plan,
            dedupe=dedupe,
            agent_name=_AGENT,
        )

    assert second == "conv_fork"
    assert dedupe.rewind_retry is None


@pytest.mark.asyncio
async def test_a_page_of_markers_after_the_last_reply_is_not_an_empty_history(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """
    Journal markers have no response of their own, so a full page of them says nothing.

    The cut reads older pages until the retained reply, and only a history that ends
    with none is empty. Otherwise the viewers would move to an empty fork while Claude
    still remembers the conversation.
    """
    markers = [
        {"id": f"mark_{n}", "type": "journal_marker", "response_id": ""} for n in range(100)
    ]
    bridge_dir, _, _, state = _setup(tmp_path, monkeypatch, [_REWORDED])
    dedupe = forwarder._ForwardDedupeState()
    dedupe.rewind_confirmed = (
        RewindConfirmation(prompt="second question", age_seconds=20),
        time.time(),
    )
    server = _Server()
    server.items_before_pages = {
        "*": {"data": markers, "has_more": True, "last_id": "mark_99"},
        "mark_99": {
            "data": [{"id": "item_first", "response_id": "resp_first"}],
            "has_more": False,
            "last_id": "item_first",
        },
    }

    assert await _rotate(server, bridge_dir, state, dedupe) == "conv_fork"

    fork = next(body for _, path, body in server.calls if path.endswith("/fork"))
    assert fork["up_to_response_id"] == "resp_first"
    assert "empty" not in fork


@pytest.mark.asyncio
async def test_cut_is_unknown_when_the_markers_outlast_the_read_budget(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """An exhausted read budget is not proof of an empty history: nothing is forked."""
    monkeypatch.setattr(forwarder, "_REWIND_ITEM_PAGES", 2)
    markers = [{"id": f"mark_{n}", "type": "journal_marker", "response_id": ""} for n in range(5)]
    bridge_dir, _, _, state = _setup(tmp_path, monkeypatch, [_REWORDED])
    dedupe = forwarder._ForwardDedupeState()
    dedupe.rewind_confirmed = (
        RewindConfirmation(prompt="second question", age_seconds=20),
        time.time(),
    )
    server = _Server()
    server.items_before_pages = {"*": {"data": markers, "has_more": True, "last_id": "mark_4"}}

    assert await _rotate(server, bridge_dir, state, dedupe) is None

    assert not any(path.endswith("/fork") for _, path in server.paths())


@pytest.mark.asyncio
async def test_second_rewind_into_history_a_continuation_copied_is_placed_by_its_prompt(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """
    A continuation's copied items have new ids, so the prompt is found by its text.

    The transcript records still carry uuids derived from the first session's ids, which
    match nothing in the continuation. A prompt that is the only one with its text is
    still placed, and the cut is the response before it.
    """
    records = _records()
    for record in records:
        record["sessionId"] = "claude_session"
    records[3]["uuid"] = "uuid_from_another_sessions_item_ids"
    records[4]["parentUuid"] = "uuid_from_another_sessions_item_ids"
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

    def user(item_id: str, response_id: str, text: str) -> dict[str, Any]:
        return {
            "id": item_id,
            "response_id": response_id,
            "type": "message",
            "role": "user",
            "content": [{"type": "input_text", "text": text}],
        }

    server = _Server(
        items=[
            user("copied_1", "resp_first", "first question"),
            user("copied_2", "resp_second", "second question"),
        ]
    )

    assert await _rotate(server, bridge_dir, state, dedupe) == "conv_fork"

    fork = next(body for _, path, body in server.calls if path.endswith("/fork"))
    assert fork["up_to_response_id"] == "resp_first"
