"""Unit tests for Codex ``/side`` ephemeral side-chat support.

Each test verifies one piece of the mechanism against the real forwarder code
and the real ``side_chat`` helpers, with the app-server and Omnigent HTTP calls
faked. No live Codex is needed.
"""

from __future__ import annotations

import asyncio
import json
import threading
from collections.abc import AsyncIterator
from pathlib import Path
from types import SimpleNamespace
from typing import Any
from unittest.mock import AsyncMock

import httpx
import pytest

from omnigent.harnesses.codex_native import app_server as codex_app_server
from omnigent.harnesses.codex_native import forwarder as fwd
from omnigent.harnesses.codex_native import main as codex_native
from omnigent.harnesses.codex_native import side_chat
from omnigent.harnesses.codex_native.app_server import CodexAppServerResponseError
from omnigent.harnesses.codex_native.bridge import (
    CodexNativeBridgeState,
    codex_home_for_bridge_dir,
    read_child_usage_baselines,
    record_child_usage_baseline,
    write_bridge_state,
    write_unmirrored_codex_settings,
)
from omnigent.runtime.prompt import SIDE_REFERENCE_ONLY_INSTRUCTIONS

_JsonObject = dict[str, Any]


@pytest.fixture
async def side_chat_api_client() -> AsyncIterator[httpx.AsyncClient]:
    async with httpx.AsyncClient(
        base_url="http://test",
        transport=httpx.MockTransport(
            lambda request: httpx.Response(200, json={"data": [], "child_session_id": "conv_side"})
        ),
    ) as client:
        yield client


class _FakeCodexClient:
    """Records app-server ``request`` calls and returns canned envelopes."""

    def __init__(self, responses: dict[str, _JsonObject | Exception]) -> None:
        self.responses = responses
        self.calls: list[tuple[str, _JsonObject]] = []

    async def request(self, method: str, params: _JsonObject) -> _JsonObject:
        self.calls.append((method, params))
        response = self.responses.get(method, {"result": {}})
        if isinstance(response, Exception):
            raise response
        return response


_CATALOG: _JsonObject = {
    "result": {
        "data": [
            {
                "id": model,
                "defaultReasoningEffort": "medium",
                "supportedReasoningEfforts": [{"reasoningEffort": effort} for effort in efforts],
            }
            for model, efforts in (
                ("gpt-5.5", ["low", "medium", "high", "xhigh"]),
                ("gpt-6-sol", ["low", "medium", "high", "xhigh", "max", "ultra"]),
            )
        ],
        "nextCursor": None,
    }
}


def _write_parent_settings(bridge_dir: Path, model: str | None, effort: str | None) -> None:
    codex_home = codex_home_for_bridge_dir(bridge_dir)
    codex_home.mkdir(parents=True, exist_ok=True)
    lines = [
        f'{key} = "{value}"\n'
        for key, value in (("model", model), ("model_reasoning_effort", effort))
        if value
    ]
    (codex_home / "config.toml").write_text("".join(lines), encoding="utf-8")


class _SavedSideChatHistory:
    """Write a side-chat rollout with reference context and recorded usage."""

    @staticmethod
    def message(text: str) -> _JsonObject:
        return {
            "id": text,
            "type": "message",
            "role": "user",
            "content": [{"type": "input_text", "text": text}],
            "created_at": 20,
        }

    def __init__(
        self,
        bridge_dir: Path,
        thread_id: str,
        *,
        parent_text: str,
        side_texts: list[str],
        model_provider: str,
        usage: tuple[int, int, int],
        baseline: tuple[int, int, int],
    ) -> None:
        def rollout(items: list[_JsonObject], session_id: str) -> list[_JsonObject]:
            return codex_native._codex_rollout_records_from_session_items(
                items,
                session_id=session_id,
                external_session_id=thread_id,
                cwd=bridge_dir,
                model_provider=model_provider,
                cli_version="0.0.0",
            )

        self.records = rollout([self.message(parent_text)], "conv_parent")
        self.records.append(
            {
                "timestamp": self.records[0]["timestamp"],
                "type": "response_item",
                "payload": {
                    "type": "message",
                    "role": "developer",
                    "content": [
                        {"type": "input_text", "text": side_chat.SIDE_REFERENCE_ONLY_INSTRUCTIONS}
                    ],
                },
            }
        )
        self.records.extend(rollout([self.message(text) for text in side_texts], "conv_side")[1:])
        self.usage = codex_native._codex_token_usage(
            input_tokens=usage[0], cached_input_tokens=usage[1], output_tokens=usage[2]
        )
        self.records.append(
            codex_native._codex_token_count_record(self.records, total_token_usage=self.usage)
        )
        self.path = codex_native._codex_resume_rollout_path(
            codex_home_for_bridge_dir(bridge_dir), thread_id
        )
        self.path.parent.mkdir(parents=True, exist_ok=True)
        self.path.write_text("".join(json.dumps(record) + "\n" for record in self.records))
        record_child_usage_baseline(bridge_dir, thread_id, baseline)


def _text_items(text: str) -> list[_JsonObject]:
    return [{"type": "text", "text": text}]


def _fork_started(
    *, thread_id: str, forked_from: str | None, ephemeral: bool = True
) -> _JsonObject:
    thread: _JsonObject = {"id": thread_id, "ephemeral": ephemeral}
    if forked_from is not None:
        thread["forkedFromId"] = forked_from
    return {"method": "thread/started", "params": {"thread": thread}}


# --------------------------------------------------------------------------- #
# side_chat_question_from_content — /side detection on typed message text
# --------------------------------------------------------------------------- #
def test_side_chat_question_extracts_question() -> None:
    assert side_chat.side_chat_question_from_content(
        _text_items("/side why is the sky blue?")
    ) == ("why is the sky blue?")
    assert side_chat.side_chat_question_from_content("/side and as a string?") == (
        "and as a string?"
    )
    # Any text block, at any length: the reader the owner check relies on.
    assert side_chat.side_chat_question_from_content(
        [{"type": "input_text", "text": "/side " + " " * 4000 + "why?"}]
    ) == (" " * 4000 + "why?")


def test_side_chat_question_preserves_first_line_indentation() -> None:
    assert side_chat.side_chat_question_from_content(
        _text_items("/side   - First\n  - Second")
    ) == ("  - First\n  - Second")


def test_side_chat_question_ignores_non_side_and_empty() -> None:
    assert side_chat.side_chat_question_from_content(_text_items("hello")) is None
    assert side_chat.side_chat_question_from_content(_text_items("/sidebar thing")) is None
    assert side_chat.side_chat_question_from_content(_text_items("/side   ")) is None
    assert side_chat.side_chat_question_from_content([]) is None
    assert side_chat.side_chat_question_from_content(_text_items("a") + _text_items("b")) is None


def test_an_attachment_never_reads_as_a_side_command() -> None:
    attachment = {
        "type": "input_file",
        "filename": "note.txt",
        # "/side why?"
        "file_data": "data:text/plain;base64,L3NpZGUgd2h5Pw==",
    }
    assert side_chat.side_chat_question_from_content([attachment]) is None


@pytest.mark.parametrize("attachment_type", ["input_file", "input_image", "image"])
def test_side_command_rejects_attachments(attachment_type: str) -> None:
    from omnigent.errors import OmnigentError

    attachment = {"type": attachment_type, "file_id": "attached-file"}
    with pytest.raises(OmnigentError, match="attachments") as error:
        side_chat.side_chat_question_from_content([*_text_items("/side explain this"), attachment])
    assert error.value.http_status == 400
    assert (
        side_chat.side_chat_question_from_content([*_text_items("explain this"), attachment])
        is None
    )


# --------------------------------------------------------------------------- #
# fork_ephemeral_side_thread / submit_side_turn / open_side_chat_on_client
# --------------------------------------------------------------------------- #
@pytest.mark.asyncio
async def test_fork_sends_ephemeral_fork_rpc_and_returns_child_id() -> None:
    client = _FakeCodexClient({"thread/fork": {"result": {"thread": {"id": "thread_side"}}}})

    child = await side_chat.fork_ephemeral_side_thread(client, "thread_parent")

    assert child == "thread_side"
    assert [method for method, _ in client.calls] == ["thread/fork", "thread/inject_items"]
    method, params = client.calls[0]
    assert method == "thread/fork"
    assert params["threadId"] == "thread_parent"
    assert params["ephemeral"] is True
    # Required by codex >= 0.154.0 for an ephemeral fork.
    assert params["excludeTurns"] is True
    assert "side conversation" in params["developerInstructions"]
    assert "model" not in params
    assert "config" not in params
    # The model never sees fork developerInstructions, so the boundary must follow
    # the inherited history, including any parent turn that is still running.
    assert client.calls[1][1] == {
        "threadId": "thread_side",
        "items": [
            {
                "type": "message",
                "role": "developer",
                "content": [{"type": "input_text", "text": SIDE_REFERENCE_ONLY_INSTRUCTIONS}],
            }
        ],
    }


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("message", "code", "opens"),
    [
        ("Method not found", -32601, True),
        ("unknown variant `thread/inject_items`, expected one of `thread/fork`", -32600, True),
        ("thread not found", -32600, False),
    ],
)
async def test_fork_boundary_injection_tolerates_only_a_codex_without_it(
    message: str, code: int, opens: bool
) -> None:
    error = CodexAppServerResponseError({"code": code, "message": message})
    client = _FakeCodexClient(
        {
            "thread/fork": {"result": {"thread": {"id": "thread_side"}}},
            "thread/inject_items": error,
        }
    )

    if opens:
        assert await side_chat.fork_ephemeral_side_thread(client, "thread_parent") == "thread_side"
    else:
        with pytest.raises(CodexAppServerResponseError) as caught:
            await side_chat.fork_ephemeral_side_thread(client, "thread_parent")
        assert caught.value is error


@pytest.mark.parametrize(
    ("config", "unmirrored", "expected"),
    [
        # A web switch mirrored into config.toml.
        (("gpt-6-sol", "max"), {}, {"model": "gpt-6-sol", "effort": "max"}),
        # A switch whose config.toml mirror failed.
        (
            ("gpt-5.5", "high"),
            {"model": "gpt-6-sol", "effort": "max"},
            {"model": "gpt-6-sol", "effort": "max"},
        ),
        # An effort the model does not advertise is clamped.
        (("gpt-5.5", "max"), {}, {"model": "gpt-5.5", "effort": "xhigh"}),
        (("gpt-6-sol", None), {}, {"model": "gpt-6-sol"}),
        ((None, "high"), {}, {"effort": "high"}),
        (None, {}, {}),
    ],
)
@pytest.mark.asyncio
async def test_parent_side_chat_settings_follow_the_parent_thread(
    tmp_path: Path,
    config: tuple[str | None, str | None] | None,
    unmirrored: dict[str, str],
    expected: dict[str, str],
) -> None:
    if config is not None:
        _write_parent_settings(tmp_path, *config)
    write_unmirrored_codex_settings(tmp_path, unmirrored)
    client = _FakeCodexClient({"model/list": _CATALOG})

    assert await side_chat.parent_side_chat_settings(client, tmp_path) == expected


@pytest.mark.asyncio
async def test_parent_side_chat_settings_keep_the_effort_when_the_catalog_fails(
    tmp_path: Path,
) -> None:
    _write_parent_settings(tmp_path, "gpt-6-sol", "max")
    client = SimpleNamespace(request=AsyncMock(side_effect=RuntimeError("app-server unavailable")))

    settings = await side_chat.parent_side_chat_settings(client, tmp_path)

    assert settings == {"model": "gpt-6-sol", "effort": "max"}
    client.request.assert_awaited_once()


@pytest.mark.asyncio
async def test_parent_side_chat_settings_reuse_the_parent_turns_catalog(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(codex_app_server, "_effort_catalog_cache", {})
    monkeypatch.setattr(codex_app_server, "_effort_catalog_misses", {})
    socket_path = str(tmp_path / "app-server.sock")
    write_bridge_state(
        tmp_path,
        CodexNativeBridgeState(
            session_id="conv_parent",
            socket_path=socket_path,
            thread_id="thread_parent",
            codex_home=str(codex_home_for_bridge_dir(tmp_path)),
        ),
    )
    _write_parent_settings(tmp_path, "gpt-6-sol", "max")
    await codex_app_server.resolve_codex_effort_for_model(
        _FakeCodexClient({"model/list": _CATALOG}), "max", "gpt-6-sol", transport=socket_path
    )
    side_client = _FakeCodexClient({})

    settings = await side_chat.parent_side_chat_settings(side_client, tmp_path)

    assert settings == {"model": "gpt-6-sol", "effort": "max"}
    assert side_client.calls == []

    await side_chat.submit_side_turn(
        side_client,
        "thread_side",
        "follow up",
        model="gpt-6-sol",
        effort="max",
        transport=socket_path,
    )
    await side_chat.submit_side_turn(
        side_client,
        "thread_side",
        "reset effort",
        model="gpt-6-sol",
        reset_effort=True,
        transport=socket_path,
    )
    assert [method for method, _ in side_client.calls] == ["turn/start", "turn/start"]
    assert [params["effort"] for _, params in side_client.calls] == ["max", "medium"]


@pytest.mark.asyncio
async def test_fork_returns_none_when_response_has_no_thread_id() -> None:
    client = _FakeCodexClient({"thread/fork": {"result": {}}})
    assert await side_chat.fork_ephemeral_side_thread(client, "thread_parent") is None


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "settings",
    [
        {},
        {"model": "gpt-6-sol", "effort": "max"},
        {"model": "gpt-6-sol", "reset_effort": True},
        {"reset_effort": True},
        {"effort": "max"},
        {"model": "gpt-5.5", "effort": "max"},
    ],
)
async def test_submit_side_turn_targets_child_thread(settings: dict[str, Any]) -> None:
    client = _FakeCodexClient(
        {
            "turn/start": {"result": {"turn": {"id": "turn_1"}}},
            "model/list": _CATALOG,
            "thread/read": {"result": {"thread": {"model": "gpt-5.5"}}},
        }
    )

    turn_id = await side_chat.submit_side_turn(
        client, "thread_side", "why is the sky blue?", **settings
    )

    assert turn_id == "turn_1"
    method, params = client.calls[-1]
    assert method == "turn/start"
    assert params["threadId"] == "thread_side"
    assert params["input"] == [{"type": "text", "text": "why is the sky blue?"}]
    assert "collaborationMode" not in params
    assert params.get("model") == settings.get("model")
    assert params.get("effort") == (
        "medium"
        if settings.get("reset_effort")
        else "xhigh"
        if settings.get("model") == "gpt-5.5" or settings == {"effort": "max"}
        else settings.get("effort")
    )


@pytest.mark.parametrize(
    "error",
    [
        CodexAppServerResponseError({"code": -32600, "message": "thread not found"}),
        CodexAppServerResponseError({"code": -32603, "message": "no active turn to interrupt"}),
        RuntimeError("request timed out"),
    ],
)
async def test_interrupt_side_turn_propagates_unrelated_errors(error: Exception) -> None:
    client = AsyncMock()
    client.request.side_effect = error

    with pytest.raises(type(error)) as caught:
        await side_chat.interrupt_side_turn(client, "thread_side", "turn_side")

    assert caught.value is error
    client.request.assert_awaited_once_with(
        "turn/interrupt", {"threadId": "thread_side", "turnId": "turn_side"}
    )


@pytest.mark.asyncio
@pytest.mark.parametrize("parent_item_id", ["parent-before", ""])
async def test_open_side_chat_forks_then_submits_first_turn(parent_item_id: str) -> None:
    client = _FakeCodexClient(
        {
            "thread/fork": {"result": {"thread": {"id": "thread_side"}}},
            "turn/start": {"result": {"turn": {"id": "turn_1"}}},
        }
    )

    def handler(request: httpx.Request) -> httpx.Response:
        if request.method == "GET":
            assert client.calls == [], "Capture the boundary before the native fork"
            assert request.url.path == "/v1/sessions/conv_parent/items"
            assert dict(request.url.params) == {"limit": "1", "order": "desc"}
            return httpx.Response(
                200, json={"data": [{"id": parent_item_id}] if parent_item_id else []}
            )
        assert [method for method, _ in client.calls] == ["thread/fork", "thread/inject_items"]
        event = json.loads(request.content)
        assert event["data"]["parent_item_id"] == parent_item_id
        assert event["data"]["agent_nickname"] == "Side chat"
        return httpx.Response(202, json={"child_session_id": "conv_side"})

    async with httpx.AsyncClient(
        transport=httpx.MockTransport(handler), base_url="http://test"
    ) as ap_client:
        child = await side_chat.open_side_chat_on_client(
            client,
            ap_client=ap_client,
            parent_session_id="conv_parent",
            parent_thread_id="thread_parent",
            question="what does this repo do?",
        )

    assert child == "thread_side"
    # order: fork, boundary, then the first turn on the CHILD (not the main thread)
    assert [m for m, _ in client.calls] == ["thread/fork", "thread/inject_items", "turn/start"]
    assert client.calls[1][1]["threadId"] == "thread_side"
    assert client.calls[2][1]["threadId"] == "thread_side"


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "failure", ["fork", "history", "invalid-page", "invalid-item", "registration"]
)
async def test_open_side_chat_aborts_when_context_or_fork_fails(failure: str) -> None:
    client = _FakeCodexClient(
        {"thread/fork": {"result": {} if failure == "fork" else {"thread": {"id": "thread_side"}}}}
    )

    def handler(request: httpx.Request) -> httpx.Response:
        if request.method == "GET":
            if failure == "history":
                return httpx.Response(503)
            items = (
                None if failure == "invalid-page" else ([{}] if failure == "invalid-item" else [])
            )
            return httpx.Response(200, json={"data": items})
        return httpx.Response(422)

    async with httpx.AsyncClient(
        transport=httpx.MockTransport(handler), base_url="http://test"
    ) as ap_client:
        if failure == "fork":
            assert (
                await side_chat.open_side_chat_on_client(
                    client,
                    ap_client=ap_client,
                    parent_session_id="conv_parent",
                    parent_thread_id="thread_parent",
                    question="q",
                )
                is None
            )
        else:
            with pytest.raises((httpx.HTTPStatusError, RuntimeError)):
                await side_chat.open_side_chat_on_client(
                    client,
                    ap_client=ap_client,
                    parent_session_id="conv_parent",
                    parent_thread_id="thread_parent",
                    question="q",
                )
    assert [m for m, _ in client.calls] == {
        "fork": ["thread/fork"],
        "registration": ["thread/fork", "thread/inject_items"],
    }.get(failure, [])


# --------------------------------------------------------------------------- #
# is_omnigent_side_fork — discriminator
# --------------------------------------------------------------------------- #
def test_is_omnigent_side_fork_discriminates_fork_from_system_ephemeral() -> None:
    assert side_chat.is_omnigent_side_fork(
        _fork_started(thread_id="s", forked_from="thread_parent")
    )
    # system/housekeeping ephemeral (no forkedFromId) must NOT match
    assert not side_chat.is_omnigent_side_fork(_fork_started(thread_id="sys", forked_from=None))
    # non-thread/started
    assert not side_chat.is_omnigent_side_fork({"method": "turn/started", "params": {}})


# --------------------------------------------------------------------------- #
# register_side_fork_child — forwarder auto-surface
# --------------------------------------------------------------------------- #
def _ensure_stub(child_session_id: str | None) -> AsyncMock:
    """Stand in for ``_ensure_child_session``, mapping the child like the real one."""

    async def _ensure(_client, **kwargs: Any) -> None:
        if child_session_id is not None:
            kwargs["forwarder_state"].note_child_thread(
                kwargs["child_thread_id"], child_session_id
            )

    return AsyncMock(side_effect=_ensure)


@pytest.mark.asyncio
async def test_register_side_fork_child_registers_matching_fork(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    ensure = _ensure_stub("conv_side")
    monkeypatch.setattr(fwd, "_ensure_child_session", ensure)
    state = fwd._CodexForwarderState()

    child_session = await side_chat.register_side_fork_child(
        object(),  # ap_client unused: the pipeline is stubbed
        forwarder_state=state,
        parent_session_id="conv_parent",
        parent_thread_id="thread_parent",
        event=_fork_started(thread_id="thread_side", forked_from="thread_parent"),
    )

    assert child_session == "conv_side"
    assert state.session_for_child_thread("thread_side") == "conv_side"
    kwargs = ensure.await_args.kwargs
    assert kwargs["parent_session_id"] == "conv_parent"
    assert kwargs["child_thread_id"] == "thread_side"
    # a display name, so the rail/composer tray never shows the raw thread id
    assert kwargs["item"]["agent_nickname"] == side_chat.SIDE_CHAT_DISPLAY_NAME


@pytest.mark.asyncio
async def test_register_side_fork_child_backfills_via_the_full_pipeline(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """The side fork must go through ``_ensure_child_session``.

    Registering the child alone leaves the side chat an empty session: only the
    pipeline's backfill replays the forked thread, so a bare
    ``_register_child_session`` call is the bug this guards.
    """
    ensure = _ensure_stub("conv_side")
    register = AsyncMock(return_value="conv_side")
    monkeypatch.setattr(fwd, "_ensure_child_session", ensure)
    monkeypatch.setattr(fwd, "_register_child_session", register)

    await side_chat.register_side_fork_child(
        object(),
        forwarder_state=fwd._CodexForwarderState(),
        parent_session_id="conv_parent",
        parent_thread_id="thread_parent",
        event=_fork_started(thread_id="thread_side", forked_from="thread_parent"),
    )

    ensure.assert_awaited_once()
    register.assert_not_awaited()  # never bypass the pipeline


@pytest.mark.asyncio
async def test_register_side_fork_child_ignores_system_ephemeral_and_wrong_parent(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    ensure = _ensure_stub("conv_side")
    monkeypatch.setattr(fwd, "_ensure_child_session", ensure)
    state = fwd._CodexForwarderState()

    # system ephemeral (no forkedFromId) -> ignored
    assert (
        await side_chat.register_side_fork_child(
            object(),
            forwarder_state=state,
            parent_session_id="conv_parent",
            parent_thread_id="thread_parent",
            event=_fork_started(thread_id="sys", forked_from=None),
        )
        is None
    )
    # a fork of a DIFFERENT thread (not our parent) -> ignored
    assert (
        await side_chat.register_side_fork_child(
            object(),
            forwarder_state=state,
            parent_session_id="conv_parent",
            parent_thread_id="thread_parent",
            event=_fork_started(thread_id="other", forked_from="thread_elsewhere"),
        )
        is None
    )
    ensure.assert_not_awaited()


@pytest.mark.asyncio
async def test_register_side_fork_child_is_idempotent(monkeypatch: pytest.MonkeyPatch) -> None:
    ensure = _ensure_stub("conv_side")
    monkeypatch.setattr(fwd, "_ensure_child_session", ensure)
    state = fwd._CodexForwarderState()
    state.note_child_thread("thread_side", "conv_side")  # already known

    result = await side_chat.register_side_fork_child(
        object(),
        forwarder_state=state,
        parent_session_id="conv_parent",
        parent_thread_id="thread_parent",
        event=_fork_started(thread_id="thread_side", forked_from="thread_parent"),
    )

    assert result == "conv_side"
    ensure.assert_not_awaited()  # no duplicate registration


@pytest.mark.asyncio
async def test_register_child_session_forwards_the_display_nickname(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """``agent_nickname`` must reach the server, else the child keeps a UUID title."""
    posted: dict[str, Any] = {}

    async def _post(_client, session_id: str, *, event_type: str, data: _JsonObject):
        posted.update({"session_id": session_id, "event_type": event_type, "data": data})

        class _R:
            status_code = 200

            @staticmethod
            def json() -> dict[str, str]:
                return {"child_session_id": "conv_side"}

        return _R()

    monkeypatch.setattr(fwd, "_post_session_event", _post)

    child = await fwd._register_child_session(
        object(),
        parent_session_id="conv_parent",
        parent_thread_id="thread_parent",
        child_thread_id="thread_side",
        item={"agent_nickname": "Side chat"},
    )

    assert child == "conv_side"
    assert posted["data"]["agent_nickname"] == "Side chat"
    assert posted["data"]["thread_id"] == "thread_side"


# --------------------------------------------------------------------------- #
# forwarder routing / isolation (real forwarder code) — once the child is mapped
# --------------------------------------------------------------------------- #
def _item_event(thread_id: str) -> _JsonObject:
    return {"threadId": thread_id, "item": {"id": "item_1", "type": "agentMessage"}}


def test_registered_side_fork_routes_to_child_and_parent_stays_isolated() -> None:
    state = fwd._CodexForwarderState()
    state.note_child_thread("thread_side", "conv_side")

    def resolve(thread_id: str) -> tuple[str | None, bool]:
        return fwd._resolve_event_session(
            _item_event(thread_id),
            "item/completed",
            "thread_parent",
            state,
            fallback_session_id="conv_parent",
        )

    assert resolve("thread_side") == ("conv_side", True)  # side -> child
    assert resolve("thread_parent") == ("conv_parent", False)  # main untouched
    assert resolve("thread_rando") == (None, False)  # unknown thread dropped, no leak


def test_side_fork_thread_started_is_rotation_ignored() -> None:
    # the fork is ephemeral, so the rotation path skips it -> can't hijack main
    event = _fork_started(thread_id="thread_side", forked_from="thread_parent")
    assert fwd._thread_started_is_ephemeral(event) is True


# --------------------------------------------------------------------------- #
# bridge-dir handoff: the executor records, the forwarder forks
# --------------------------------------------------------------------------- #
def test_side_chat_requests_peek_does_not_consume_until_discarded(tmp_path: Path) -> None:
    assert side_chat.peek_side_chat_requests(tmp_path) == []  # nothing pending

    side_chat.request_side_chat(tmp_path, "why is the sky blue?")
    side_chat.request_side_chat(tmp_path, "and the sea?")

    pending = side_chat.peek_side_chat_requests(tmp_path)
    assert sorted(r.question for r in pending) == ["and the sea?", "why is the sky blue?"]
    # Peek does NOT consume — a re-peek still sees them, so a fork failure or a
    # not-yet-ready parent thread can retry instead of losing the question.
    assert len(side_chat.peek_side_chat_requests(tmp_path)) == 2

    for request in pending:
        side_chat.discard_side_chat_request(request.path)
    # Discarded, so a later drain never re-forks them.
    assert side_chat.peek_side_chat_requests(tmp_path) == []


def test_peek_side_chat_requests_discards_corrupt_payloads(tmp_path: Path) -> None:
    (tmp_path / "side_chat_requests").mkdir()
    (tmp_path / "side_chat_requests" / "bad.json").write_text("{not json", encoding="utf-8")
    side_chat.request_side_chat(tmp_path, "good one")

    pending = side_chat.peek_side_chat_requests(tmp_path)
    assert [r.question for r in pending] == ["good one"]
    # A corrupt request can never fork, so it is removed rather than retried forever.
    assert not (tmp_path / "side_chat_requests" / "bad.json").exists()


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("filesystem_operation", "cancel_during_discard"),
    [("glob", False), ("read_text", False), ("unlink", False), ("unlink", True)],
)
async def test_drive_side_chat_requests_forks_on_the_forwarder_client(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    side_chat_api_client: httpx.AsyncClient,
    filesystem_operation: str,
    cancel_during_discard: bool,
) -> None:
    """The drain loop must fork on the connection it was handed.

    A fork made on the executor's client streams its answer into a connection
    that closes immediately, which is why this runs on the forwarder's client.
    """
    client = _FakeCodexClient(
        {
            "thread/fork": {"result": {"thread": {"id": "thread_side"}}},
            "turn/start": {"result": {"turn": {"id": "turn_1"}}},
        }
    )
    side_chat.request_side_chat(tmp_path, "what does this repo do?")
    request_dir = tmp_path / "side_chat_requests"
    blocked_path = (
        request_dir if filesystem_operation == "glob" else next(request_dir.glob("*.json"))
    )
    loop = asyncio.get_running_loop()
    entered = asyncio.Event()
    finished = asyncio.Event()
    release = threading.Event()
    original_operation = getattr(Path, filesystem_operation)

    def stalled_operation(path: Path, *args: Any, **kwargs: Any) -> Any:
        if path != blocked_path:
            return original_operation(path, *args, **kwargs)
        loop.call_soon_threadsafe(entered.set)
        try:
            release.wait(timeout=5)
            return original_operation(path, *args, **kwargs)
        finally:
            loop.call_soon_threadsafe(finished.set)

    async def _stop(_seconds: float) -> None:
        raise asyncio.CancelledError

    monkeypatch.setattr(fwd, "_sleep", _stop)
    monkeypatch.setattr(Path, filesystem_operation, stalled_operation)
    drain = asyncio.create_task(
        fwd._drive_side_chat_requests(
            client,
            ap_client=side_chat_api_client,
            bridge_dir=tmp_path,
            target=SimpleNamespace(thread_id="thread_parent", session_id="conv_parent"),
        )
    )
    try:
        await asyncio.wait_for(entered.wait(), timeout=10)
        assert not finished.is_set(), "Filesystem I/O blocked the event loop"
        if cancel_during_discard:
            drain.cancel()
            await asyncio.sleep(0)
            assert not drain.done(), "Forwarder exited before acknowledging the request"
    finally:
        release.set()
        with pytest.raises(asyncio.CancelledError):
            await asyncio.wait_for(drain, timeout=10)
        await asyncio.wait_for(finished.wait(), timeout=10)

    assert [m for m, _ in client.calls] == ["thread/fork", "thread/inject_items", "turn/start"]
    assert client.calls[0][1]["threadId"] == "thread_parent"
    assert client.calls[0][1]["ephemeral"] is True
    assert client.calls[2][1]["threadId"] == "thread_side"  # first turn on the fork
    assert side_chat.peek_side_chat_requests(tmp_path) == []  # request consumed after forking


@pytest.mark.asyncio
@pytest.mark.parametrize("current_thread_id", [None, "thread_replacement"])
async def test_drive_side_chat_requests_uses_the_parent_after_scanning(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    current_thread_id: str | None,
    side_chat_api_client: httpx.AsyncClient,
) -> None:
    client = _FakeCodexClient(
        {
            "thread/fork": {"result": {"thread": {"id": "thread_side"}}},
            "turn/start": {"result": {"turn": {"id": "turn_1"}}},
        }
    )
    side_chat.request_side_chat(tmp_path, "q")
    target = SimpleNamespace(thread_id="thread_parent", session_id="conv_parent")
    loop = asyncio.get_running_loop()
    original_peek = side_chat.peek_side_chat_requests

    def peek_during_rotation(bridge_dir: Path) -> list[side_chat.SideChatRequest]:
        loop.call_soon_threadsafe(setattr, target, "thread_id", current_thread_id)
        return original_peek(bridge_dir)

    async def _stop(_seconds: float) -> None:
        raise asyncio.CancelledError

    monkeypatch.setattr(side_chat, "peek_side_chat_requests", peek_during_rotation)
    monkeypatch.setattr(fwd, "_sleep", _stop)
    with pytest.raises(asyncio.CancelledError):
        await fwd._drive_side_chat_requests(
            client, ap_client=side_chat_api_client, bridge_dir=tmp_path, target=target
        )

    if current_thread_id is None:
        assert client.calls == []
        assert [request.question for request in original_peek(tmp_path)] == ["q"]
    else:
        assert client.calls[0][1]["threadId"] == current_thread_id
        assert original_peek(tmp_path) == []


@pytest.mark.asyncio
async def test_drive_side_chat_requests_forks_with_the_parents_switched_settings(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, side_chat_api_client: httpx.AsyncClient
) -> None:
    # The app-server's launch -c model would otherwise pair the old model with the new effort.
    _write_parent_settings(tmp_path, "gpt-6-sol", "max")
    client = _FakeCodexClient(
        {
            "model/list": _CATALOG,
            "thread/fork": {"result": {"thread": {"id": "thread_side"}}},
            "turn/start": {"result": {"turn": {"id": "turn_1"}}},
        }
    )
    side_chat.request_side_chat(tmp_path, "q")

    async def _stop(_seconds: float) -> None:
        raise asyncio.CancelledError

    monkeypatch.setattr(fwd, "_sleep", _stop)
    with pytest.raises(asyncio.CancelledError):
        await fwd._drive_side_chat_requests(
            client,
            ap_client=side_chat_api_client,
            bridge_dir=tmp_path,
            target=SimpleNamespace(thread_id="thread_parent", session_id="conv_parent"),
        )

    forks = [params for method, params in client.calls if method == "thread/fork"]
    assert len(forks) == 1
    assert forks[0]["model"] == "gpt-6-sol"
    assert forks[0]["config"] == {"model_reasoning_effort": "max"}
    assert "side conversation" in forks[0]["developerInstructions"]
    assert [method for method, _ in client.calls][-1] == "turn/start"


@pytest.mark.asyncio
async def test_drive_side_chat_requests_keeps_the_request_until_the_parent_thread_is_ready(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    # Regression for the "dropped when the thread isn't ready yet" bug: the
    # request must SURVIVE (not be consumed) so a later cycle forks it.
    client = _FakeCodexClient({})
    side_chat.request_side_chat(tmp_path, "q")

    async def _stop(_seconds: float) -> None:
        raise asyncio.CancelledError

    monkeypatch.setattr(fwd, "_sleep", _stop)
    with pytest.raises(asyncio.CancelledError):
        await fwd._drive_side_chat_requests(
            client,
            ap_client=AsyncMock(),
            bridge_dir=tmp_path,
            target=SimpleNamespace(thread_id=None, session_id="conv_parent"),
        )

    assert client.calls == []  # no thread to fork from yet
    # The question is NOT lost — it waits for a cycle where the thread is ready.
    assert [r.question for r in side_chat.peek_side_chat_requests(tmp_path)] == ["q"]


@pytest.mark.asyncio
async def test_drive_side_chat_requests_surfaces_a_notice_and_discards_on_failure(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, side_chat_api_client: httpx.AsyncClient
) -> None:
    # A fork that fails must not vanish silently: surface a visible notice, then
    # discard the request so the same failure isn't retried forever.
    client = _FakeCodexClient({"thread/fork": {"result": {}}})  # no thread id -> failure
    side_chat.request_side_chat(tmp_path, "doomed")

    notices: list[tuple[str, str]] = []

    async def _fake_notice(_ap: object, session_id: str, key: str) -> None:
        notices.append((session_id, key))

    async def _stop(_seconds: float) -> None:
        raise asyncio.CancelledError

    monkeypatch.setattr(fwd, "_post_side_chat_failed_notice", _fake_notice)
    monkeypatch.setattr(fwd, "_sleep", _stop)
    with pytest.raises(asyncio.CancelledError):
        await fwd._drive_side_chat_requests(
            client,
            ap_client=side_chat_api_client,
            bridge_dir=tmp_path,
            target=SimpleNamespace(thread_id="thread_parent", session_id="conv_parent"),
        )

    assert notices and notices[0][0] == "conv_parent"  # user-visible failure notice
    assert side_chat.peek_side_chat_requests(tmp_path) == []  # discarded, not retried forever


# --------------------------------------------------------------------------- #
# parent-wake suppression for codex sub-agents
# --------------------------------------------------------------------------- #
def test_codex_native_subagent_wrapper_is_recognized() -> None:
    """A codex sub-agent must not wake the parent with an inbox notice.

    Its result is consumed inside the parent's own app-server thread tree, so a
    wake would inject "[System: sub-agent … finished …]" into the chat the user
    is reading.
    """
    from omnigent.runner.subagent_work import (
        is_codex_native_subagent_wrapper,
    )

    assert is_codex_native_subagent_wrapper("codex-native-ui-subagent") is True
    # other harnesses' sub-agents still deliver through the inbox
    assert is_codex_native_subagent_wrapper("claude-code-native-ui-subagent") is False
    assert is_codex_native_subagent_wrapper("something-else") is False
    assert is_codex_native_subagent_wrapper(None) is False


@pytest.mark.asyncio
async def test_side_effort_reset_without_live_model_does_not_submit() -> None:
    client = _FakeCodexClient({"thread/read": {"result": {"thread": {}}}})
    with pytest.raises(ValueError, match="capabilities unavailable"):
        await side_chat.submit_side_turn(client, "thread_side", "hello", reset_effort=True)
    assert client.calls == [("thread/read", {"threadId": "thread_side", "includeTurns": False})]


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("lost", "reference_boundary", "saved_usage"),
    [
        (False, "parent-before", True),
        (True, "parent-before", True),
        (True, "parent-before", False),
        (True, "", True),
        (True, None, True),
        (True, "missing", True),
    ],
    ids=[
        "live",
        "runner-restarted",
        "no-saved-usage",
        "empty-parent",
        "legacy",
        "missing-boundary",
    ],
)
async def test_resume_side_chat_keeps_its_thread_and_saved_context(
    tmp_path: Path, lost: bool, reference_boundary: str | None, saved_usage: bool
) -> None:
    thread_id = "019e96aa-0be2-7343-8d3b-6f914d60936b"
    child = {
        "id": "conv_side",
        "kind": "sub_agent",
        "parent_session_id": "conv_parent",
        "created_at": 20,
        "native_usage_baseline": {
            "cumulative_input_tokens": 130,
            "cumulative_output_tokens": 20,
            "cumulative_cache_read_input_tokens": 30,
        },
        "labels": {
            "omnigent.wrapper": "codex-native-ui-subagent",
            "omnigent.codex_native.subagent_thread_id": thread_id,
            "omnigent.codex_native.agent_nickname": "Side chat",
            "omnigent.closed": "true",
        },
    }
    if reference_boundary is not None:
        child["labels"][side_chat.PARENT_REFERENCE_ITEM_LABEL] = reference_boundary
    if not saved_usage:
        del child["native_usage_baseline"]
    _write_parent_settings(tmp_path, "gpt-6-sol", "medium")
    write_bridge_state(
        tmp_path,
        CodexNativeBridgeState(
            session_id="conv_parent",
            socket_path="ws://127.0.0.1:1234",
            thread_id="thread_parent",
            codex_home=str(codex_home_for_bridge_dir(tmp_path)),
            cwd=str(tmp_path),
        ),
    )
    history_requests: list[str] = []

    def message(text: str, created_at: int) -> _JsonObject:
        return {
            "id": text,
            "type": "message",
            "role": "user",
            "content": [{"type": "input_text", "text": text}],
            "created_at": created_at,
        }

    def handler(request: httpx.Request) -> httpx.Response:
        if request.url.path == "/v1/sessions/conv_side":
            return httpx.Response(200, json=child)
        if request.url.path == "/v1/sessions/conv_parent":
            return httpx.Response(200, json={"workspace": None})
        history_requests.append(str(request.url))
        if request.url.path == "/v1/sessions/conv_parent/items":
            return httpx.Response(
                200,
                json={
                    "data": [message("parent-before", 20), message("parent-after", 20)],
                    "has_more": False,
                },
            )
        assert request.url.path == "/v1/sessions/conv_side/items"
        # Saved usage can advance during replay before the history fetch.
        if saved_usage:
            child["native_usage_baseline"] = {
                "cumulative_input_tokens": 137,
                "cumulative_output_tokens": 20,
                "cumulative_cache_read_input_tokens": 30,
            }
        if request.url.params.get("after") == "page-one":
            return httpx.Response(
                200, json={"data": [message("side-second", 22)], "has_more": False}
            )
        return httpx.Response(
            200,
            json={"data": [message("side-first", 21)], "has_more": True, "last_id": "page-one"},
        )

    record_child_usage_baseline(tmp_path, thread_id, (400, 200, 100))
    state = fwd._CodexForwarderState(
        parent_session_id="conv_parent", child_usage_baseline_dir=tmp_path
    )
    calls: list[tuple[str, _JsonObject]] = []

    async def request(method: str, params: _JsonObject) -> _JsonObject:
        assert state.session_for_child_thread(thread_id) == "conv_side"
        calls.append((method, params))
        if method == "config/read":
            return {"result": {"config": {"model_provider": "provider_override"}}}
        if lost and len(calls) == 1:
            raise CodexAppServerResponseError(
                {"code": -32600, "message": f"no rollout found for thread id {thread_id}"}
            )
        if method == "thread/resume" and "path" in params:
            assert state.child_usage_baselines[thread_id] == (0, 0, 0)
            assert read_child_usage_baselines(tmp_path)[thread_id] == (0, 0, 0)
        return {"result": {"thread": {"id": thread_id}}}

    codex_client = SimpleNamespace(request=request)
    async with httpx.AsyncClient(
        transport=httpx.MockTransport(handler), base_url="http://test"
    ) as ap_client:
        side_chat.register_side_chat_forwarder(
            tmp_path, codex_client=codex_client, ap_client=ap_client, forwarder_state=state
        )
        try:
            if reference_boundary == "missing":
                with pytest.raises(RuntimeError, match="reference boundary is unavailable"):
                    await side_chat.resume_side_chat(tmp_path, "conv_side")
                assert state.session_for_child_thread(thread_id) is None
                assert len([method for method, _ in calls if method == "thread/resume"]) == 1
                return
            await side_chat.resume_side_chat(tmp_path, "conv_side")
            await side_chat.resume_side_chat(tmp_path, "conv_side")
        finally:
            side_chat.unregister_side_chat_forwarder(tmp_path, codex_client)

    resume_calls = [params for method, params in calls if method == "thread/resume"]
    assert len(resume_calls) == (2 if lost else 1)
    assert state.session_for_child_thread(thread_id) == "conv_side"
    assert not state.needs_child_thread_backfill(thread_id)
    expected_baseline = (0, 0, 0) if lost else (400, 200, 100)
    assert state.child_usage_baselines[thread_id] == expected_baseline
    assert read_child_usage_baselines(tmp_path)[thread_id] == expected_baseline
    if lost:
        params = resume_calls[-1]
        assert params["threadId"] == thread_id
        assert params["excludeTurns"] is True
        records = [json.loads(line) for line in Path(params["path"]).read_text().splitlines()]
        assert records[0]["payload"]["model_provider"] == "provider_override"
        assert records[0]["payload"]["cwd"] == str(tmp_path)
        payloads = [record["payload"] for record in records if record["type"] == "response_item"]
        texts = [block["text"] for payload in payloads for block in payload.get("content", [])]
        assert texts[-2:] == ["side-first", "side-second"]
        assert "parent-after" not in texts
        if reference_boundary:
            assert texts[:2] == ["parent-before", side_chat.SIDE_REFERENCE_ONLY_INSTRUCTIONS]
        else:
            assert len(texts) == 3
            assert texts[0].startswith(side_chat.SIDE_REFERENCE_ONLY_INSTRUCTIONS)
            assert ("unavailable" in texts[0]) == (reference_boundary is None)
        usage = [
            record["payload"]
            for record in records
            if record["type"] == "event_msg" and record["payload"]["type"] == "token_count"
        ]
        assert len(usage) == 1
        assert usage[0]["type"] == "token_count"
        input_tokens, cached_tokens, output_tokens = (137, 30, 20) if saved_usage else (0, 0, 0)
        assert usage[0]["info"]["total_token_usage"] == {
            "input_tokens": input_tokens,
            "cached_input_tokens": cached_tokens,
            "output_tokens": output_tokens,
            "reasoning_output_tokens": 0,
            "total_tokens": input_tokens + output_tokens,
        }
        assert records[-1]["payload"] == usage[0]
        context_tokens = usage[0]["info"]["last_token_usage"]["input_tokens"]
        assert context_tokens == codex_native._codex_rollout_context_tokens(records[:-1]) > 0
    else:
        assert history_requests == []


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "foreign_parent", [False, True], ids=["ordinary-subagent", "foreign-parent"]
)
async def test_resume_side_chat_rejects_sessions_outside_its_parent(
    tmp_path: Path, foreign_parent: bool
) -> None:
    child = {
        "kind": "sub_agent",
        "parent_session_id": "other-parent" if foreign_parent else "conv_parent",
        "labels": {
            "omnigent.wrapper": "codex-native-ui-subagent",
            "omnigent.codex_native.subagent_thread_id": "thread_side",
        },
    }
    if foreign_parent:
        child["labels"]["omnigent.codex_native.agent_nickname"] = "Side chat"
    codex_client = _FakeCodexClient({})
    async with httpx.AsyncClient(
        transport=httpx.MockTransport(lambda request: httpx.Response(200, json=child)),
        base_url="http://test",
    ) as ap_client:
        side_chat.register_side_chat_forwarder(
            tmp_path,
            codex_client=codex_client,
            ap_client=ap_client,
            forwarder_state=fwd._CodexForwarderState(parent_session_id="conv_parent"),
        )
        try:
            with pytest.raises(side_chat.SideChatValidationError, match="not a side chat"):
                await side_chat.resume_side_chat(tmp_path, "conv_side")
        finally:
            side_chat.unregister_side_chat_forwarder(tmp_path, codex_client)
    assert codex_client.calls == []


@pytest.mark.asyncio
async def test_resume_side_chat_failure_remains_retryable(tmp_path: Path) -> None:
    child = {
        "kind": "sub_agent",
        "parent_session_id": "conv_parent",
        "labels": {
            "omnigent.wrapper": "codex-native-ui-subagent",
            "omnigent.codex_native.subagent_thread_id": "thread_side",
            "omnigent.codex_native.agent_nickname": "Side chat",
        },
    }
    request = AsyncMock(
        side_effect=[
            CodexAppServerResponseError(
                {"code": -32600, "message": "already has an active writer"}
            ),
            {"result": {}},
        ]
    )
    codex_client = SimpleNamespace(request=request)
    state = fwd._CodexForwarderState(parent_session_id="conv_parent")
    async with httpx.AsyncClient(
        transport=httpx.MockTransport(lambda request: httpx.Response(200, json=child)),
        base_url="http://test",
    ) as ap_client:
        side_chat.register_side_chat_forwarder(
            tmp_path, codex_client=codex_client, ap_client=ap_client, forwarder_state=state
        )
        try:
            with pytest.raises(CodexAppServerResponseError, match="active writer"):
                await side_chat.resume_side_chat(tmp_path, "conv_side")
            assert state.session_for_child_thread("thread_side") is None
            await side_chat.resume_side_chat(tmp_path, "conv_side")
        finally:
            side_chat.unregister_side_chat_forwarder(tmp_path, codex_client)
    assert request.await_count == 2


def test_old_side_chat_forwarder_cannot_unregister_its_replacement(tmp_path: Path) -> None:
    old = _FakeCodexClient({})
    replacement = _FakeCodexClient({})
    for client in (old, replacement):
        side_chat.register_side_chat_forwarder(
            tmp_path,
            codex_client=client,
            ap_client=AsyncMock(),
            forwarder_state=fwd._CodexForwarderState(),
        )
    side_chat.unregister_side_chat_forwarder(tmp_path, old)
    assert side_chat._side_chat_forwarders[tmp_path].codex_client is replacement
    side_chat.unregister_side_chat_forwarder(tmp_path, replacement)


@pytest.mark.asyncio
async def test_side_chat_session_for_thread_maps_only_its_parents_side_chats(
    tmp_path: Path,
) -> None:
    labels = {
        "omnigent.wrapper": "codex-native-ui-subagent",
        "omnigent.codex_native.subagent_thread_id": "thread_side",
        "omnigent.codex_native.agent_nickname": "Side chat",
    }
    children = {
        "conv_side": {"kind": "sub_agent", "parent_session_id": "conv_parent", "labels": labels},
        "conv_worker": {
            "kind": "sub_agent",
            "parent_session_id": "conv_parent",
            "labels": {
                **labels,
                "omnigent.codex_native.subagent_thread_id": "thread_worker",
                "omnigent.codex_native.agent_nickname": "Worker",
            },
        },
    }
    reads: list[tuple[str, dict[str, str]]] = []

    def _child(request: httpx.Request) -> httpx.Response:
        session_id = request.url.path.rsplit("/", 1)[-1]
        reads.append((session_id, dict(request.url.params)))
        return httpx.Response(200, json=children[session_id])

    parent_state = fwd._CodexForwarderState(parent_session_id="conv_parent")
    parent_state.note_child_thread("thread_side", "conv_side")
    parent_state.note_child_thread("thread_worker", "conv_worker")
    other_state = fwd._CodexForwarderState(parent_session_id="conv_other")
    other_state.note_child_thread("thread_other_side", "conv_side")
    clients = (_FakeCodexClient({}), _FakeCodexClient({}))
    async with httpx.AsyncClient(
        transport=httpx.MockTransport(_child), base_url="http://test"
    ) as ap_client:
        for bridge_dir, codex_client, state in zip(
            (tmp_path / "other", tmp_path / "parent"),
            clients,
            (other_state, parent_state),
            strict=True,
        ):
            side_chat.register_side_chat_forwarder(
                bridge_dir, codex_client=codex_client, ap_client=ap_client, forwarder_state=state
            )
        try:
            resolved = [
                await side_chat.side_chat_session_for_thread(parent, thread_id)
                for parent, thread_id in (
                    ("conv_parent", "thread_side"),
                    ("conv_parent", "thread_worker"),
                    ("conv_parent", "thread_parent"),
                    ("conv_parent", "thread_other_side"),
                    ("conv_other", "thread_other_side"),
                )
            ]
        finally:
            side_chat.unregister_side_chat_forwarder(tmp_path / "other", clients[0])
            side_chat.unregister_side_chat_forwarder(tmp_path / "parent", clients[1])

    assert resolved == ["conv_side", None, None, None, None]
    metadata_only = {
        "include_items": "false",
        "include_liveness": "false",
        "include_usage": "false",
        "include_live_status": "false",
    }
    assert reads == [
        ("conv_side", metadata_only),
        ("conv_worker", metadata_only),
        ("conv_side", metadata_only),
    ]


@pytest.mark.asyncio
async def test_side_chat_session_for_thread_returns_none_when_metadata_read_fails(
    tmp_path: Path,
) -> None:
    """A failed metadata read must not fail the message; the caller keeps the parent."""
    state = fwd._CodexForwarderState(parent_session_id="conv_parent")
    state.note_child_thread("thread_side", "conv_side")
    async with httpx.AsyncClient(
        transport=httpx.MockTransport(lambda request: httpx.Response(500)),
        base_url="http://test",
    ) as ap_client:
        codex_client = _FakeCodexClient({})
        side_chat.register_side_chat_forwarder(
            tmp_path, codex_client=codex_client, ap_client=ap_client, forwarder_state=state
        )
        try:
            resolved = await side_chat.side_chat_session_for_thread("conv_parent", "thread_side")
        finally:
            side_chat.unregister_side_chat_forwarder(tmp_path, codex_client)
    assert resolved is None


@pytest.mark.asyncio
async def test_resume_side_chat_cannot_recover_without_new_provider(tmp_path: Path) -> None:
    effective_provider = "old_provider"
    thread_id = "019e96aa-0be2-7343-8d3b-6f914d60936b"
    path = codex_native._codex_resume_rollout_path(codex_home_for_bridge_dir(tmp_path), thread_id)
    path.parent.mkdir(parents=True, exist_ok=True)
    original = (
        json.dumps(
            {
                "type": "session_meta",
                "payload": {"id": thread_id, "model_provider": effective_provider},
            }
        )
        + "\n"
    )
    path.write_text(original)
    child = {
        "id": "conv_side",
        "kind": "sub_agent",
        "parent_session_id": "conv_parent",
        "labels": {
            "omnigent.wrapper": "codex-native-ui-subagent",
            "omnigent.codex_native.subagent_thread_id": thread_id,
            "omnigent.codex_native.agent_nickname": "Side chat",
        },
    }
    refusal = CodexAppServerResponseError(
        {
            "code": -32600,
            "message": "provider is no longer configured",
            "data": {"type": "modelProviderNotConfigured", "modelProvider": "old_provider"},
        }
    )
    request = AsyncMock(
        side_effect=[
            refusal,
            CodexAppServerResponseError({"code": -32603, "message": "config unavailable"}),
            refusal,
            {"result": {"config": {"model_provider": effective_provider}}},
        ]
    )
    codex_client: Any = SimpleNamespace(request=request)
    state = fwd._CodexForwarderState(
        parent_session_id="conv_parent", child_usage_baseline_dir=tmp_path
    )
    record_child_usage_baseline(tmp_path, thread_id, (4, 2, 1))

    def handler(request: httpx.Request) -> httpx.Response:
        assert "/items" not in request.url.path
        return httpx.Response(
            200,
            json=child if request.url.path.endswith("conv_side") else {"workspace": str(tmp_path)},
        )

    async with httpx.AsyncClient(
        transport=httpx.MockTransport(handler), base_url="http://test"
    ) as ap_client:
        side_chat.register_side_chat_forwarder(
            tmp_path, codex_client=codex_client, ap_client=ap_client, forwarder_state=state
        )
        try:
            # First config cannot be read; the next read still names the missing provider.
            for _ in range(2):
                with pytest.raises(CodexAppServerResponseError) as raised:
                    await side_chat.resume_side_chat(tmp_path, "conv_side")
                assert raised.value is refusal
                assert state.session_for_child_thread(thread_id) is None
                assert path.read_text() == original
        finally:
            side_chat.unregister_side_chat_forwarder(tmp_path, codex_client)
    assert read_child_usage_baselines(tmp_path)[thread_id] == (4, 2, 1)
    assert [call.args[0] for call in request.await_args_list] == [
        "thread/resume",
        "config/read",
        "thread/resume",
        "config/read",
    ]


@pytest.mark.asyncio
@pytest.mark.parametrize("refusal_kind", ["unconfigured", "mismatch"])
async def test_provider_refusal_preserves_existing_side_chat_rollout(
    tmp_path: Path, refusal_kind: str
) -> None:
    thread_id = "019e96aa-0be2-7343-8d3b-6f914d60936b"
    child = {
        "id": "conv_side",
        "kind": "sub_agent",
        "parent_session_id": "conv_parent",
        "labels": {
            "omnigent.wrapper": "codex-native-ui-subagent",
            "omnigent.codex_native.subagent_thread_id": thread_id,
            "omnigent.codex_native.agent_nickname": "Side chat",
            side_chat.PARENT_REFERENCE_ITEM_LABEL: "parent-reference",
        },
    }
    history = _SavedSideChatHistory(
        tmp_path,
        thread_id,
        parent_text="saved parent reference",
        side_texts=["saved side question"],
        model_provider="old_provider",
        usage=(137, 30, 20),
        baseline=(4, 2, 1),
    )
    path, records, usage = history.path, history.records, history.usage
    child_reads = 0
    history_requests: list[str] = []

    def handler(request: httpx.Request) -> httpx.Response:
        nonlocal child_reads
        if request.url.path == "/v1/sessions/conv_side":
            child_reads += 1
            return httpx.Response(200, json=child)
        if request.url.path == "/v1/sessions/conv_parent":
            return httpx.Response(200, json={"workspace": str(tmp_path)})
        history_requests.append(request.url.path)
        if request.url.path == "/v1/sessions/conv_parent/items":
            items = [history.message("parent-reference")]
        else:
            assert request.url.path == "/v1/sessions/conv_side/items"
            items = [history.message("saved side question")]
        return httpx.Response(200, json={"data": items, "has_more": False})

    error_data = (
        {"type": "modelProviderNotConfigured", "modelProvider": "old_provider"}
        if refusal_kind == "unconfigured"
        else {"type": "modelProviderMismatch", "currentModelProvider": "new_provider"}
    )
    refusal = CodexAppServerResponseError(
        {"code": -32600, "message": "provider refused", "data": error_data}
    )
    resume_calls: list[_JsonObject] = []
    config_reads: list[_JsonObject] = []

    async def request(method: str, params: _JsonObject) -> _JsonObject:
        if method == "config/read":
            config_reads.append(params)
            return {"result": {"config": {"model_provider": "new_provider"}}}
        assert method == "thread/resume"
        resume_calls.append(params)
        if len(resume_calls) == 1:
            raise refusal
        return {"result": {"thread": {"id": thread_id}}}

    codex_client: Any = SimpleNamespace(request=request)
    state = fwd._CodexForwarderState(
        parent_session_id="conv_parent", child_usage_baseline_dir=tmp_path
    )
    async with httpx.AsyncClient(
        transport=httpx.MockTransport(handler), base_url="http://test"
    ) as ap_client:
        side_chat.register_side_chat_forwarder(
            tmp_path, codex_client=codex_client, ap_client=ap_client, forwarder_state=state
        )
        try:
            await side_chat.resume_side_chat(tmp_path, "conv_side")
        finally:
            side_chat.unregister_side_chat_forwarder(tmp_path, codex_client)
        state = fwd._CodexForwarderState(
            parent_session_id="conv_parent", child_usage_baseline_dir=tmp_path
        )
        side_chat.register_side_chat_forwarder(
            tmp_path, codex_client=codex_client, ap_client=ap_client, forwarder_state=state
        )
        try:
            await side_chat.resume_side_chat(tmp_path, "conv_side")
        finally:
            side_chat.unregister_side_chat_forwarder(tmp_path, codex_client)

    actual = [json.loads(line) for line in path.read_text().splitlines()]
    assert actual[1:] == records[1:]
    assert actual[0] == {
        **records[0],
        "payload": {**records[0]["payload"], "model_provider": "new_provider"},
    }
    assert actual[-1]["payload"]["info"]["total_token_usage"] == usage
    assert child_reads == 2
    assert history_requests == []
    assert config_reads == (
        [{"includeLayers": False, "cwd": str(tmp_path)}] if refusal_kind == "unconfigured" else []
    )
    assert resume_calls == [
        {"threadId": thread_id, "excludeTurns": True},
        {"threadId": thread_id, "excludeTurns": True, "modelProvider": "new_provider"},
        {"threadId": thread_id, "excludeTurns": True},
    ]
    assert state.session_for_child_thread(thread_id) == "conv_side"
    assert read_child_usage_baselines(tmp_path)[thread_id] == (4, 2, 1)


@pytest.mark.asyncio
async def test_provider_refusal_without_local_rollout_preserves_original_error(
    tmp_path: Path,
) -> None:
    thread_id = "019e96aa-0be2-7343-8d3b-6f914d60936b"
    child = {
        "id": "conv_side",
        "kind": "sub_agent",
        "parent_session_id": "conv_parent",
        "labels": {
            "omnigent.wrapper": "codex-native-ui-subagent",
            "omnigent.codex_native.subagent_thread_id": thread_id,
            "omnigent.codex_native.agent_nickname": "Side chat",
            side_chat.PARENT_REFERENCE_ITEM_LABEL: "parent-reference",
        },
    }
    reads: list[str] = []

    def handler(request: httpx.Request) -> httpx.Response:
        reads.append(request.url.path)
        if request.url.path == "/v1/sessions/conv_side":
            return httpx.Response(200, json=child)
        if request.url.path == "/v1/sessions/conv_parent":
            return httpx.Response(200, json={"workspace": str(tmp_path)})
        text = (
            "parent-reference" if request.url.path.endswith("conv_parent/items") else "side-turn"
        )
        item = {
            "id": text,
            "type": "message",
            "role": "user",
            "content": [{"type": "input_text", "text": text}],
            "created_at": 20,
        }
        return httpx.Response(200, json={"data": [item], "has_more": False})

    refusal = CodexAppServerResponseError(
        {
            "code": -32600,
            "message": "provider refused",
            "data": {"type": "modelProviderMismatch", "currentModelProvider": "new_provider"},
        }
    )
    request = AsyncMock(side_effect=refusal)
    codex_client: Any = SimpleNamespace(request=request)
    state = fwd._CodexForwarderState(
        parent_session_id="conv_parent", child_usage_baseline_dir=tmp_path
    )
    async with httpx.AsyncClient(
        transport=httpx.MockTransport(handler), base_url="http://test"
    ) as ap_client:
        side_chat.register_side_chat_forwarder(
            tmp_path, codex_client=codex_client, ap_client=ap_client, forwarder_state=state
        )
        try:
            with pytest.raises(CodexAppServerResponseError) as raised:
                await side_chat.resume_side_chat(tmp_path, "conv_side")
            assert raised.value is refusal
        finally:
            side_chat.unregister_side_chat_forwarder(tmp_path, codex_client)
    assert request.await_count == 1
    assert reads == ["/v1/sessions/conv_side"]
    assert state.session_for_child_thread(thread_id) is None
    assert not codex_home_for_bridge_dir(tmp_path).exists()
    assert not (tmp_path / "child_usage_baselines.json").exists()
    assert thread_id not in state.child_usage_baselines


@pytest.mark.asyncio
@pytest.mark.parametrize("refusal_kind", ["unconfigured", "mismatch"])
async def test_provider_retry_refusal_preserves_history_and_allows_reopen(
    tmp_path: Path, refusal_kind: str
) -> None:
    thread_id = "019e96aa-0be2-7343-8d3b-6f914d60936b"
    child = {
        "id": "conv_side",
        "kind": "sub_agent",
        "parent_session_id": "conv_parent",
        "native_usage_baseline": {
            "cumulative_input_tokens": 137,
            "cumulative_cache_read_input_tokens": 30,
            "cumulative_output_tokens": 20,
        },
        "labels": {
            "omnigent.wrapper": "codex-native-ui-subagent",
            "omnigent.codex_native.subagent_thread_id": thread_id,
            "omnigent.codex_native.agent_nickname": "Side chat",
            side_chat.PARENT_REFERENCE_ITEM_LABEL: "parent-reference",
        },
    }

    history = _SavedSideChatHistory(
        tmp_path,
        thread_id,
        parent_text="parent-reference",
        side_texts=["side-first", "side-second"],
        model_provider="old_provider",
        usage=(137, 30, 20),
        baseline=(400, 200, 100),
    )
    path, saved_records, usage = history.path, history.records, history.usage
    state = fwd._CodexForwarderState(
        parent_session_id="conv_parent", child_usage_baseline_dir=tmp_path
    )
    history_reads: list[str] = []
    parent_reads = 0

    def handler(request: httpx.Request) -> httpx.Response:
        nonlocal parent_reads
        if request.url.path == "/v1/sessions/conv_side":
            return httpx.Response(200, json=child)
        if request.url.path == "/v1/sessions/conv_parent":
            parent_reads += 1
            return httpx.Response(200, json={"workspace": str(tmp_path)})
        history_reads.append(request.url.path)
        if request.url.path == "/v1/sessions/conv_parent/items":
            items = [history.message("parent-reference"), history.message("parent-after")]
        else:
            assert request.url.path == "/v1/sessions/conv_side/items"
            items = [history.message("side-first"), history.message("side-second")]
        return httpx.Response(200, json={"data": items, "has_more": False})

    refusal = CodexAppServerResponseError(
        {
            "code": -32600,
            "message": "provider refused",
            "data": (
                {"type": "modelProviderNotConfigured", "modelProvider": "old_provider"}
                if refusal_kind == "unconfigured"
                else {"type": "modelProviderMismatch", "currentModelProvider": "new_provider"}
            ),
        }
    )
    retry_error = CodexAppServerResponseError({"code": -32600, "message": "retry refused"})
    resume_calls: list[_JsonObject] = []

    async def request(method: str, params: _JsonObject) -> _JsonObject:
        if method == "config/read":
            return {"result": {"config": {"model_provider": "new_provider"}}}
        assert method == "thread/resume"
        resume_calls.append(params)
        if len(resume_calls) == 1:
            raise refusal
        if len(resume_calls) == 2:
            raise retry_error
        return {"result": {"thread": {"id": thread_id}}}

    codex_client: Any = SimpleNamespace(request=request)
    async with httpx.AsyncClient(
        transport=httpx.MockTransport(handler), base_url="http://test"
    ) as ap_client:
        side_chat.register_side_chat_forwarder(
            tmp_path, codex_client=codex_client, ap_client=ap_client, forwarder_state=state
        )
        try:
            with pytest.raises(CodexAppServerResponseError) as raised:
                await side_chat.resume_side_chat(tmp_path, "conv_side")
            assert raised.value is retry_error
            assert state.session_for_child_thread(thread_id) is None
            assert len(resume_calls) == 2
            assert resume_calls[-1] == {
                "threadId": thread_id,
                "excludeTurns": True,
                "modelProvider": "new_provider",
            }
            actual = [json.loads(line) for line in path.read_text().splitlines()]
            assert actual[0]["payload"]["model_provider"] == "new_provider"
            assert actual[0] == {
                **saved_records[0],
                "payload": {**saved_records[0]["payload"], "model_provider": "new_provider"},
            }
            assert actual[1:] == saved_records[1:]
            payloads = [
                record["payload"] for record in actual if record["type"] == "response_item"
            ]
            texts = [block["text"] for payload in payloads for block in payload.get("content", [])]
            assert texts == [
                "parent-reference",
                side_chat.SIDE_REFERENCE_ONLY_INSTRUCTIONS,
                "side-first",
                "side-second",
            ]
            assert actual[-1]["payload"]["info"]["total_token_usage"] == usage
            expected_baseline = (400, 200, 100)
            assert state.child_usage_baselines[thread_id] == expected_baseline
            assert read_child_usage_baselines(tmp_path)[thread_id] == expected_baseline
            assert history_reads == []
            assert parent_reads == (1 if refusal_kind == "unconfigured" else 0)
            saved_file = path.read_text()

            side_chat.unregister_side_chat_forwarder(tmp_path, codex_client)
            state = fwd._CodexForwarderState(
                parent_session_id="conv_parent", child_usage_baseline_dir=tmp_path
            )
            assert state.child_usage_baselines[thread_id] == expected_baseline
            side_chat.register_side_chat_forwarder(
                tmp_path, codex_client=codex_client, ap_client=ap_client, forwarder_state=state
            )
            await side_chat.resume_side_chat(tmp_path, "conv_side")
            assert state.session_for_child_thread(thread_id) == "conv_side"
            assert not state.needs_child_thread_backfill(thread_id)
            assert path.read_text() == saved_file
            assert history_reads == []
        finally:
            side_chat.unregister_side_chat_forwarder(tmp_path, codex_client)
    assert resume_calls[0] == {"threadId": thread_id, "excludeTurns": True}
    assert resume_calls[-1] == {"threadId": thread_id, "excludeTurns": True}
    assert len(resume_calls) == 3


@pytest.mark.asyncio
async def test_cancelled_resume_joins_restamp_before_next_recovery(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    thread_id = "019e96aa-0be2-7343-8d3b-6f914d60936b"
    child = {
        "id": "conv_side",
        "kind": "sub_agent",
        "parent_session_id": "conv_parent",
        "labels": {
            "omnigent.wrapper": "codex-native-ui-subagent",
            "omnigent.codex_native.subagent_thread_id": thread_id,
            "omnigent.codex_native.agent_nickname": "Side chat",
            side_chat.PARENT_REFERENCE_ITEM_LABEL: "parent-reference",
        },
    }
    local_path = codex_native._codex_resume_rollout_path(
        codex_home_for_bridge_dir(tmp_path), thread_id
    )
    local_path.parent.mkdir(parents=True, exist_ok=True)
    local_records = [
        {
            "timestamp": "2026-01-01T00:00:00Z",
            "type": "session_meta",
            "payload": {"id": thread_id, "model_provider": "old_provider"},
        },
        {
            "timestamp": "2026-01-01T00:00:00Z",
            "type": "response_item",
            "payload": {
                "type": "message",
                "role": "developer",
                "content": [
                    {"type": "input_text", "text": side_chat.SIDE_REFERENCE_ONLY_INSTRUCTIONS}
                ],
            },
        },
        {
            "timestamp": "2026-01-01T00:00:00Z",
            "type": "response_item",
            "payload": {
                "type": "message",
                "role": "user",
                "content": [{"type": "input_text", "text": "saved side question"}],
            },
        },
    ]
    usage = codex_native._codex_token_usage(
        input_tokens=137, cached_input_tokens=30, output_tokens=20
    )
    local_records.append(
        codex_native._codex_token_count_record(local_records, total_token_usage=usage)
    )
    original = "".join(json.dumps(record) + "\n" for record in local_records)
    local_path.write_text(original)
    record_child_usage_baseline(tmp_path, thread_id, (4, 2, 1))

    loop = asyncio.get_running_loop()
    entered, finished, second_started = asyncio.Event(), asyncio.Event(), asyncio.Event()
    release = threading.Event()
    original_os = codex_app_server.os
    writes = 0
    write_targets: list[Path] = []

    class PausedReplace:
        def __getattr__(self, name: str) -> Any:
            return getattr(original_os, name)

        def replace(self, source: Any, target: Any) -> None:
            nonlocal writes
            writes += 1
            if writes == 1:
                # The prepared file already contains the first recovery's snapshot.
                write_targets.append(Path(target))
                loop.call_soon_threadsafe(entered.set)
                try:
                    if not release.wait(timeout=10):
                        raise TimeoutError("The test did not release the filesystem write")
                    original_os.replace(source, target)
                finally:
                    loop.call_soon_threadsafe(finished.set)
            else:
                original_os.replace(source, target)

    monkeypatch.setattr(codex_app_server, "os", PausedReplace())
    child_reads = 0

    def handler(request: httpx.Request) -> httpx.Response:
        nonlocal child_reads
        assert request.url.path == "/v1/sessions/conv_side"
        child_reads += 1
        return httpx.Response(200, json=child)

    resume_calls: list[_JsonObject] = []

    async def request(method: str, params: _JsonObject) -> _JsonObject:
        assert method == "thread/resume"
        resume_calls.append(params)
        if "modelProvider" not in params:
            raise CodexAppServerResponseError(
                {
                    "code": -32600,
                    "message": "provider mismatch",
                    "data": {
                        "type": "modelProviderMismatch",
                        "currentModelProvider": "new_provider",
                    },
                }
            )
        return {"result": {"thread": {"id": thread_id}}}

    codex_client: Any = SimpleNamespace(request=request)
    state = fwd._CodexForwarderState(
        parent_session_id="conv_parent", child_usage_baseline_dir=tmp_path
    )
    async with httpx.AsyncClient(
        transport=httpx.MockTransport(handler), base_url="http://test"
    ) as ap_client:
        side_chat.register_side_chat_forwarder(
            tmp_path, codex_client=codex_client, ap_client=ap_client, forwarder_state=state
        )
        first = asyncio.create_task(side_chat.resume_side_chat(tmp_path, "conv_side"))
        second: asyncio.Task[None] | None = None

        async def recover_again() -> None:
            second_started.set()
            await side_chat.resume_side_chat(tmp_path, "conv_side")

        try:
            await asyncio.wait_for(entered.wait(), timeout=10)
            assert write_targets == [local_path]
            reads_before = child_reads
            first.cancel()
            await asyncio.sleep(0)
            second = asyncio.create_task(recover_again())
            await asyncio.wait_for(second_started.wait(), timeout=10)
            assert not first.done()
            assert not second.done()
            assert not finished.is_set()
            assert child_reads == reads_before
            assert len(resume_calls) == 1
            assert local_path.read_text() == original
            release.set()
            with pytest.raises(asyncio.CancelledError):
                await asyncio.wait_for(first, timeout=10)
            await asyncio.wait_for(second, timeout=10)
        finally:
            release.set()
            tasks = [first] + ([second] if second is not None else [])
            try:
                await asyncio.wait_for(asyncio.gather(*tasks, return_exceptions=True), timeout=10)
                if entered.is_set():
                    await asyncio.wait_for(finished.wait(), timeout=10)
            finally:
                side_chat.unregister_side_chat_forwarder(tmp_path, codex_client)

    assert len(resume_calls) == 3
    assert resume_calls[-1] == {
        "threadId": thread_id,
        "excludeTurns": True,
        "modelProvider": "new_provider",
    }
    assert state.session_for_child_thread(thread_id) == "conv_side"
    records = [json.loads(line) for line in local_path.read_text().splitlines()]
    assert records[0]["payload"]["model_provider"] == "new_provider"
    assert records[1:] == local_records[1:]
    assert records[-1]["payload"]["info"]["total_token_usage"] == usage
    assert read_child_usage_baselines(tmp_path)[thread_id] == (4, 2, 1)
