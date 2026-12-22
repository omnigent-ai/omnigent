"""Tests for native terminal message dispatch helpers."""

from __future__ import annotations

from dataclasses import replace

import httpx
import pytest

from omnigent.entities.conversation import Conversation
from omnigent.server.schemas import SessionEventInput


def _conversation_with_wrapper(wrapper: str) -> Conversation:
    """
    Build a conversation row carrying one wrapper label.

    :param wrapper: Wrapper label value, e.g. ``"codex-native-ui"``.
    :returns: Conversation with that label and a bound agent_id.
    """
    return Conversation(
        id="e1f7c651c9f97fac088ea70ef633409d",
        created_at=0,
        updated_at=0,
        root_conversation_id="e1f7c651c9f97fac088ea70ef633409d",
        agent_id="d5de5cef9504e12d06e729f3071d4f48",
        labels={"omnigent.wrapper": wrapper},
    )


def _message_event() -> SessionEventInput:
    """
    Build one user message event for native dispatch tests.

    :returns: Sessions API message input.
    """
    return SessionEventInput(
        type="message",
        data={
            "role": "user",
            "content": [{"type": "input_text", "text": "hello"}],
        },
    )


def test_codex_native_session_uses_codex_harness_for_web_messages() -> None:
    """
    Codex-native sessions use the native bypass and dispatch web
    messages into the ``codex-native`` harness instead of the normal
    Omnigent persistence path.
    """
    from omnigent.server.routes import sessions as sessions_routes

    conv = _conversation_with_wrapper("codex-native-ui")

    assert sessions_routes._is_native_terminal_session(conv) is True
    # agent_id must be forwarded so the runner can resolve the harness
    # spec on the first message, before POST /v1/sessions caches it —
    # otherwise the turn falls back to "runner-test-default" and drops.
    assert sessions_routes._build_native_terminal_message_event(conv, _message_event()) == {
        "type": "message",
        "role": "user",
        "content": [{"type": "input_text", "text": "hello"}],
        "model": "codex-native-ui",
        "harness": "codex-native",
        "agent_id": "d5de5cef9504e12d06e729f3071d4f48",
    }


def test_each_native_message_carries_the_servers_host_chrome_answer_now(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    from omnigent.server import feature_flags
    from omnigent.server.feature_flags import Feature, FeatureFlags
    from omnigent.server.routes import sessions as sessions_routes

    enabled: set[Feature] = {Feature.CHROME_BROWSER}
    monkeypatch.setattr(
        feature_flags, "_serving_feature_flags", lambda: FeatureFlags(frozenset(enabled))
    )
    conv = _conversation_with_wrapper("codex-native-ui")

    def forwarded() -> object:
        event = sessions_routes._build_native_terminal_message_event(conv, _message_event())
        return event.get("chrome_browser_agent_tools")

    assert forwarded() is False
    # Turned on live: the session's next message says so, with no reconnect.
    enabled.add(Feature.CHROME_BROWSER_AGENT_TOOLS)
    assert forwarded() is True


def test_each_native_message_carries_the_servers_chrome_browser_answer_now(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    from omnigent.server import feature_flags
    from omnigent.server.feature_flags import Feature, FeatureFlags
    from omnigent.server.routes import sessions as sessions_routes

    enabled: set[Feature] = set()
    monkeypatch.setattr(
        feature_flags, "_serving_feature_flags", lambda: FeatureFlags(frozenset(enabled))
    )
    conv = _conversation_with_wrapper("codex-native-ui")

    def forwarded() -> dict[str, object]:
        event = sessions_routes._build_native_terminal_message_event(conv, _message_event())
        return {key: event.get(key) for key in ("chrome_browser", "chrome_browser_agent_tools")}

    assert forwarded() == {"chrome_browser": False, "chrome_browser_agent_tools": False}
    # chrome_browser alone, as the owner's Mac Chrome needs, reaches the runner too.
    enabled.add(Feature.CHROME_BROWSER)
    assert forwarded() == {"chrome_browser": True, "chrome_browser_agent_tools": False}


def test_kiro_native_session_uses_kiro_harness_for_web_messages() -> None:
    """Kiro-native web messages use the native bypass, like Codex."""
    from omnigent.server.routes import sessions as sessions_routes

    conv = _conversation_with_wrapper("kiro-native-ui")

    assert sessions_routes._is_native_terminal_session(conv) is True
    assert sessions_routes._build_native_terminal_message_event(conv, _message_event()) == {
        "type": "message",
        "role": "user",
        "content": [{"type": "input_text", "text": "hello"}],
        "model": "kiro-native-ui",
        "harness": "kiro-native",
        "agent_id": "d5de5cef9504e12d06e729f3071d4f48",
    }


def test_antigravity_native_session_uses_antigravity_harness_for_web_messages() -> None:
    """
    Antigravity-native sessions use the native bypass and dispatch web
    messages into the ``antigravity-native`` harness, mirroring the
    codex/claude native-terminal wrappers. Without this the web UI would
    persist the message itself instead of forwarding it to the agy terminal,
    and the runner would never see the turn.
    """
    from omnigent.server.routes import sessions as sessions_routes

    conv = _conversation_with_wrapper("antigravity-native-ui")

    assert sessions_routes._is_native_terminal_session(conv) is True
    assert sessions_routes._build_native_terminal_message_event(conv, _message_event()) == {
        "type": "message",
        "role": "user",
        "content": [{"type": "input_text", "text": "hello"}],
        "model": "antigravity-native-ui",
        "harness": "antigravity-native",
        "agent_id": "d5de5cef9504e12d06e729f3071d4f48",
    }


def test_native_message_event_carries_the_session_harness_override() -> None:
    """A cross-harness override session's native message carries the override.

    The runner resolves the turn's harness from its recorded session
    override; carrying the persisted override in-band keeps that resolution
    correct even when the runner's session cache is cold (fresh process,
    missed init), instead of dropping the turn onto the spec's harness and
    evicting the override harness.
    """
    from omnigent.server.routes import sessions as sessions_routes

    conv = Conversation(
        id="e1f7c651c9f97fac088ea70ef633409d",
        created_at=0,
        updated_at=0,
        root_conversation_id="e1f7c651c9f97fac088ea70ef633409d",
        agent_id="d5de5cef9504e12d06e729f3071d4f48",
        harness_override="codex-native",
    )

    assert sessions_routes._is_native_terminal_session(conv) is True
    event = sessions_routes._build_native_terminal_message_event(conv, _message_event())
    assert event["harness_override"] == "codex-native", (
        f"The native message event must carry the persisted session override; got {event!r}."
    )


def test_antigravity_native_runtime_maps_wrapper_to_agy_terminal() -> None:
    """
    The wrapper label resolves to the agy display name, model, harness, and
    the ``antigravity`` runner terminal resource name. The ensure-readiness
    probe (``_ensure_native_terminal_ready``) routes off exactly these two
    helpers, so a missing antigravity branch would 400 the first web message.
    """
    from omnigent.server.routes import sessions as sessions_routes

    conv = _conversation_with_wrapper("antigravity-native-ui")

    display_name, model, harness = sessions_routes._native_terminal_runtime(conv)
    assert (display_name, model, harness) == (
        "Antigravity",
        "antigravity-native-ui",
        "antigravity-native",
    )
    assert sessions_routes._native_terminal_name_for_harness(harness) == "antigravity"


def test_transcript_forwarded_native_sessions_use_native_bypass() -> None:
    """Transcript-forwarded native sessions skip AP-side message persistence."""
    from omnigent.server.routes import sessions as sessions_routes

    assert sessions_routes._is_native_terminal_session(
        _conversation_with_wrapper("claude-code-native-ui")
    )
    assert sessions_routes._is_native_terminal_session(
        _conversation_with_wrapper("codex-native-ui")
    )
    assert sessions_routes._is_native_terminal_session(
        _conversation_with_wrapper("kiro-native-ui")
    )


def test_unknown_wrapper_session_does_not_use_native_bypass() -> None:
    """
    Non-native wrapper labels must not enter the native terminal
    bypass, otherwise Omnigent would skip persistence for regular sessions.
    """
    from omnigent.server.routes import sessions as sessions_routes

    conv = _conversation_with_wrapper("regular-chat")

    assert sessions_routes._is_native_terminal_session(conv) is False


@pytest.mark.parametrize(
    "response,expected",
    [
        # Runner attached a degrade reason → it becomes the banner notice.
        (
            httpx.Response(200, json={"policy_hook_disabled_reason": "codex too old"}),
            "codex too old",
        ),
        # Healthy session: no key → no notice (enforcement active).
        (httpx.Response(200, json={"resource": "view"}), None),
        # Whitespace-only reason is treated as absent (would fail ErrorData).
        (httpx.Response(200, json={"policy_hook_disabled_reason": "   "}), None),
        # Non-dict body (defensive) → no notice.
        (httpx.Response(200, json=["not", "a", "dict"]), None),
        # Non-JSON 2xx body must not crash the readiness probe.
        (httpx.Response(200, text="<<not json>>"), None),
    ],
)
def test_policy_notice_from_ensure_response(
    response: httpx.Response, expected: str | None
) -> None:
    """
    The ensure-response parser fires a banner only for a real reason.

    This gate decides whether a non-fatal "policy not enforced" banner is
    posted. It must return the reason verbatim when present, and ``None``
    (no banner) for a healthy session, a blank reason, a non-dict body, or
    a non-JSON 2xx body — the last of which must not turn a successful
    readiness probe into a crash.
    """
    from omnigent.server.routes import sessions as sessions_routes

    assert sessions_routes._policy_notice_from_ensure_response(response) == expected


# ── native routing is harness-driven, not presentation-driven ────────


def test_custom_native_harness_session_without_wrapper_label_is_native(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A chat-first custom agent on a native harness is still single-writer.

    A user agent that declares ``executor.harness: codex-native`` but is not a
    built-in ``*-native-ui`` wrapper (e.g. a ``polly`` orchestrator) carries NO
    ``omnigent.wrapper`` label — it renders chat-first on purpose. Its runner
    still runs a native transcript forwarder, so the persist decision must
    treat it as native via the RESOLVED harness; otherwise the inbound user
    message is persisted AP-side AND mirrored by the forwarder (double input).
    """
    from omnigent.server.routes import sessions as sessions_routes

    conv = Conversation(
        id="0e877e3fab4a2d5f5e386ef9f791eec0",
        created_at=0,
        updated_at=0,
        root_conversation_id="0e877e3fab4a2d5f5e386ef9f791eec0",
        agent_id="61fc939de6af22c5349fa22ba6e62aca",
        labels={},  # chat-first: no wrapper / ui presentation labels
    )
    monkeypatch.setattr(sessions_routes, "_resolve_harness", lambda _c, **_kwargs: "codex-native")
    assert sessions_routes._is_native_terminal_session(conv) is True
    # The native dispatch branch resolves runtime strings from the SAME
    # resolver, so a label-less native session no longer raises
    # "Unsupported native terminal session".
    display_name, _model, harness = sessions_routes._native_terminal_runtime(conv)
    assert (display_name, harness) == ("Codex", "codex-native")


def test_custom_sdk_harness_session_is_not_native(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """An SDK-harness session keeps the normal persist-before-forward path.

    SDK harnesses have no transcript forwarder, so the server's single
    persisted copy is correct — the harness fallback must not over-fire.
    """
    from omnigent.server.routes import sessions as sessions_routes

    conv = Conversation(
        id="9842b654446e37e810871eba75f58608",
        created_at=0,
        updated_at=0,
        root_conversation_id="9842b654446e37e810871eba75f58608",
        agent_id="112e3284aa0a61b1b971de591fae1a26",
        labels={},
    )
    monkeypatch.setattr(sessions_routes, "_resolve_harness", lambda _c, **_kwargs: "claude-sdk")
    assert sessions_routes._is_native_terminal_session(conv) is False


def test_wrapper_label_session_is_native_without_resolving_harness(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """The wrapper-label path short-circuits before the harness fallback.

    Built-in terminal-first wrapper sessions are recognized by label alone, so
    the (spec-loading) harness resolution never runs for them.
    """
    from omnigent.server.routes import sessions as sessions_routes

    conv = _conversation_with_wrapper("codex-native-ui")

    def _must_not_run(_c: object) -> str:
        raise AssertionError("harness resolution must not run when the wrapper label matches")

    monkeypatch.setattr(sessions_routes, "_resolve_harness", _must_not_run)
    assert sessions_routes._is_native_terminal_session(conv) is True


def _chat_first_conversation(**fields: object) -> Conversation:
    """Build a label-less session bound to a custom agent, with field overrides."""
    return Conversation(
        id="5d0c1f0b6a2e4f8e9c3b7a1d2e4f6a8b",
        created_at=0,
        updated_at=0,
        root_conversation_id="5d0c1f0b6a2e4f8e9c3b7a1d2e4f6a8b",
        agent_id="7c1e2d3f4a5b6c7d8e9f0a1b2c3d4e5f",
        labels={},
        **fields,
    )


async def test_native_terminal_check_asks_again_after_a_failed_lookup(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A lookup that resolves no harness is not reused, so a recovered read routes natively."""
    from omnigent.server.routes import sessions as sessions_routes
    from omnigent.server.routes._sessions.orchestration import _NativeTerminalCheck

    answers = iter([None, "codex-native"])
    monkeypatch.setattr(sessions_routes, "_resolve_harness", lambda _c, **_kwargs: next(answers))
    check = _NativeTerminalCheck()
    conv = _chat_first_conversation()

    assert await check(conv) is False
    # The same row once the store answers again: dispatch takes the native path.
    assert await check(conv) is True


async def test_native_terminal_check_reuses_a_resolved_answer_until_the_selection_changes(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """One resolution per request unless the override, agent or sub-agent changes."""
    from omnigent.server.routes import sessions as sessions_routes
    from omnigent.server.routes._sessions.orchestration import _NativeTerminalCheck

    resolved: list[Conversation] = []

    def resolve(conv: Conversation, **_kwargs: object) -> str:
        resolved.append(conv)
        return conv.harness_override or "claude-sdk"

    monkeypatch.setattr(sessions_routes, "_resolve_harness", resolve)
    check = _NativeTerminalCheck()
    conv = _chat_first_conversation()

    assert await check(conv) is False
    assert await check(replace(conv)) is False
    assert len(resolved) == 1
    assert await check(replace(conv, harness_override="codex-native")) is True
    assert await check(replace(conv, agent_id="0f1e2d3c4b5a69788796a5b4c3d2e1f0")) is False
    assert await check(replace(conv, sub_agent_name="reviewer")) is False
    # An override answers from the row; the agent and sub-agent changes resolve again.
    assert len(resolved) == 3


async def test_native_terminal_check_trusts_the_wrapper_label_without_resolving(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A built-in wrapper session is native by label, with no store read or thread hop."""
    from omnigent.server.routes import sessions as sessions_routes
    from omnigent.server.routes._sessions.orchestration import _NativeTerminalCheck

    def _must_not_run(_c: object) -> str:
        raise AssertionError("harness resolution must not run when the wrapper label matches")

    monkeypatch.setattr(sessions_routes, "_resolve_harness", _must_not_run)
    assert await _NativeTerminalCheck()(_conversation_with_wrapper("codex-native-ui")) is True
