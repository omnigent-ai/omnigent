"""Unit tests for the shared native-harness policy hook converters."""

from __future__ import annotations

import asyncio
import contextlib
import io
import json
import socket
import subprocess
import sys
import threading
import time
from collections.abc import Iterator
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from types import SimpleNamespace

import httpx
import pytest

from omnigent.native import native_policy_hook
from omnigent.native.native_policy_hook import (
    _MAX_ARGUMENT_NESTING_DEPTH,
    REQUEST_ENCODING_FAILED_ERROR,
    TOOL_FAILED_PAYLOAD_KEY,
    _is_login_redirect_or_unauthorized,
    evaluation_response_to_hook_output,
    fail_ask_hook_output,
    fail_closed_hook_output,
    hook_payload_to_evaluation_request,
    post_evaluate_with_retry,
)
from tests.native_hook_helpers import route_policy_client_to

# Valid JSON nested deeper than the decoder's recursion limit.
_DEEPLY_NESTED_JSON = '{"path": ' + "[" * 10_000 + "]" * 10_000 + "}"


def _object_nested(levels: int) -> str:
    return '{"a":' * levels + "1" + "}" * levels


_AT_DEPTH_LIMIT_JSON = _object_nested(_MAX_ARGUMENT_NESTING_DEPTH)
_PAST_DEPTH_LIMIT_JSON = _object_nested(_MAX_ARGUMENT_NESTING_DEPTH + 1)


@pytest.mark.parametrize(
    ("tool_input", "expected"),
    [
        ('{"command": "ls"}', {"command": "ls"}),
        ('{"changes": [{"path": "a.py"}]}', {"changes": [{"path": "a.py"}]}),
        (_AT_DEPTH_LIMIT_JSON, json.loads(_AT_DEPTH_LIMIT_JSON)),
        ("*** Begin Patch\n*** End Patch\n", "*** Begin Patch\n*** End Patch\n"),
        ('["not", "an", "object"]', '["not", "an", "object"]'),
        ('"just a string"', '"just a string"'),
        (_PAST_DEPTH_LIMIT_JSON, _PAST_DEPTH_LIMIT_JSON),
        (_DEEPLY_NESTED_JSON, _DEEPLY_NESTED_JSON),
    ],
    ids=[
        "json-object-decodes",
        "nested-json-object-decodes",
        "nesting-at-the-limit-decodes",
        "freeform-text-stays-a-string",
        "json-array-stays-a-string",
        "json-string-stays-a-string",
        "nesting-past-the-limit-stays-a-string",
        "deep-nesting-stays-a-string",
    ],
)
def test_pre_tool_use_decodes_only_bounded_json_object_arguments(
    tool_input: str, expected: object
) -> None:
    """The producer sends a JSON-object argument decoded, and every other input as its text."""
    request = hook_payload_to_evaluation_request(
        "PreToolUse", {"tool_name": "apply_patch", "tool_input": tool_input}
    )
    assert request is not None
    assert request["event"]["data"]["arguments"] == expected  # type: ignore[index]


def test_an_unencodable_request_body_returns_an_error_without_raising(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A body httpx cannot encode is reported as a failure, never raised to the hook."""

    def never_reached(request: httpx.Request) -> httpx.Response:
        raise AssertionError("an unencodable body must not reach the transport")

    route_policy_client_to(monkeypatch, never_reached)
    response, error = post_evaluate_with_retry(
        "http://127.0.0.1:8787/v1/sessions/conv_x/policies/evaluate",
        {},
        {"event": {"data": {"arguments": object()}}},
        read_timeout=1.0,
        hook_label="test hook",
    )
    assert response is None
    assert error is not None
    assert error.startswith(REQUEST_ENCODING_FAILED_ERROR)


def test_pre_tool_use_maps_to_phase_tool_call() -> None:
    """
    A PreToolUse payload becomes a PHASE_TOOL_CALL EvaluationRequest.

    The tool name and arguments must land in ``event.data`` so the
    server's policy engine can match on them. A failure here means the
    server would evaluate an empty/garbled tool call and likely ALLOW
    everything.
    """
    result = hook_payload_to_evaluation_request(
        "PreToolUse",
        {"tool_name": "Bash", "tool_input": {"command": "rm -rf /"}},
    )
    assert result is not None
    event = result["event"]
    assert event["type"] == "PHASE_TOOL_CALL"
    # The command must survive into args, or the policy can't inspect it.
    assert event["data"] == {"name": "Bash", "arguments": {"command": "rm -rf /"}}


def test_post_tool_use_maps_to_phase_tool_result() -> None:
    """
    A PostToolUse payload becomes a PHASE_TOOL_RESULT EvaluationRequest.

    The result text goes in ``event.data.result`` and the originating
    tool name/args ride along in ``request_data`` so a TOOL_RESULT
    policy can correlate output to the call that produced it. A failure
    means output-inspection policies would see no result or no tool.
    """
    result = hook_payload_to_evaluation_request(
        "PostToolUse",
        {
            "tool_name": "Bash",
            "tool_input": {"command": "cat /etc/passwd"},
            "tool_output": "root:x:0:0:...",
        },
    )
    assert result is not None
    event = result["event"]
    assert event["type"] == "PHASE_TOOL_RESULT"
    assert event["data"]["result"] == "root:x:0:0:..."
    # Success is never asserted, so result policies still read the text.
    assert "is_error" not in event["data"]
    # request_data carries the originating call so result policies can
    # correlate output back to the tool + args that produced it.
    assert event["request_data"] == {
        "name": "Bash",
        "arguments": {"command": "cat /etc/passwd"},
    }


def test_post_tool_use_failure_maps_to_phase_tool_result_error() -> None:
    """
    A failed tool call reaches TOOL_RESULT policies as an error result.

    Claude Code fires PostToolUseFailure, not PostToolUse, when e.g. Bash
    exits non-zero, and carries the failure text under ``error``. The text
    is wrapped as ``{"error": ...}`` for policies that read it, and
    ``is_error`` marks the failure so ``detect_thrashing`` counts it
    whatever the text says.
    """
    result = hook_payload_to_evaluation_request(
        "PostToolUseFailure",
        {
            "hook_event_name": "PostToolUseFailure",
            "tool_name": "Bash",
            "tool_input": {"command": "cat /nonexistent/t1"},
            "tool_use_id": "toolu_1",
            "error": "Exit code 1\ncat: /nonexistent/t1: No such file or directory",
            "is_interrupt": False,
        },
    )
    assert result is not None
    event = result["event"]
    assert event["type"] == "PHASE_TOOL_RESULT"
    assert event["data"] == {
        "result": {"error": "Exit code 1\ncat: /nonexistent/t1: No such file or directory"},
        "is_error": True,
    }
    assert event["request_data"] == {
        "name": "Bash",
        "arguments": {"command": "cat /nonexistent/t1"},
    }


def test_post_tool_use_reported_failure_sets_is_error() -> None:
    """An adapter's failure flag reaches result policies as ``is_error``.

    Some harnesses report a failed call through ``PostToolUse`` with output
    text that doesn't look like an error (Devin's ``"success": false``), so
    the adapter's flag is the only reliable signal.
    """
    result = hook_payload_to_evaluation_request(
        "PostToolUse",
        {
            "tool_name": "exec",
            "tool_input": {"command": "cat /nonexistent/t1"},
            "tool_output": "cat: /nonexistent/t1: No such file or directory",
            TOOL_FAILED_PAYLOAD_KEY: True,
        },
    )
    assert result is not None
    assert result["event"]["data"] == {
        "result": "cat: /nonexistent/t1: No such file or directory",
        "is_error": True,
    }


def test_interrupted_tool_call_is_not_evaluated() -> None:
    """A user interrupt is not a tool error, so result policies never count it."""
    assert (
        hook_payload_to_evaluation_request(
            "PostToolUseFailure",
            {
                "hook_event_name": "PostToolUseFailure",
                "tool_name": "Bash",
                "tool_input": {"command": "sleep 30"},
                "tool_use_id": "toolu_1",
                "error": "Interrupted by user",
                "is_interrupt": True,
            },
        )
        is None
    )


@pytest.mark.parametrize("hook_event", ["PreToolUse", "PostToolUse", "PostToolUseFailure"])
def test_omnigent_mcp_tools_are_skipped(hook_event: str) -> None:
    """
    Omnigent MCP tools return None and are never sent to /policies/evaluate.

    Omnigent MCP tool calls are already policy-checked by the relay path
    (ProxyMcpManager → Omnigent /mcp endpoint → _evaluate_tool_call_policy).
    If this guard regressed, every MCP tool call would be evaluated
    twice — once via the relay, once via this hook.
    """
    result = hook_payload_to_evaluation_request(
        hook_event,
        {"tool_name": "mcp__omnigent__list_comments", "tool_input": {}, "tool_output": "x"},
    )
    # None signals the caller to skip the POST entirely.
    assert result is None


@pytest.mark.parametrize(
    "hook_event,expected_type",
    [("PreToolUse", "PHASE_TOOL_CALL"), ("PostToolUse", "PHASE_TOOL_RESULT")],
)
def test_connector_native_mcp_tools_are_evaluated(hook_event: str, expected_type: str) -> None:
    """
    Connector-native MCP tools must not be skipped by the native pre-call hook.

    Tools such as ``mcp__github__*`` are injected by the connector layer and
    do not round-trip through Omnigent's MCP proxy, so this hook is their
    TOOL_CALL/TOOL_RESULT policy enforcement site.
    """
    result = hook_payload_to_evaluation_request(
        hook_event,
        {
            "tool_name": "mcp__github__create_issue",
            "tool_input": {"title": "blocked?"},
            "tool_output": "created",
        },
    )
    assert result is not None
    event = result["event"]
    assert event["type"] == expected_type
    if hook_event == "PreToolUse":
        assert event["data"] == {
            "name": "mcp__github__create_issue",
            "arguments": {"title": "blocked?"},
        }
    else:
        assert event["request_data"] == {
            "name": "mcp__github__create_issue",
            "arguments": {"title": "blocked?"},
        }


def test_unknown_hook_event_returns_none() -> None:
    """
    A non-tool hook event (e.g. SessionStart) is not policy-relevant.

    Returning None makes the hook a no-op for events that carry no tool
    call. A failure (returning a request) would POST garbage to the
    server for every lifecycle event.
    """
    assert hook_payload_to_evaluation_request("SessionStart", {"tool_name": "Bash"}) is None


@pytest.mark.parametrize(
    "action,expected_decision",
    [
        ("POLICY_ACTION_DENY", "deny"),
        ("POLICY_ACTION_ASK", "deny"),
    ],
)
def test_pre_tool_use_response_maps_action_to_permission_decision(
    action: str, expected_decision: str
) -> None:
    """
    A constraining proto action maps to the matching permissionDecision.

    DENY→deny. ASK→deny too: ASK is resolved server-side now (URL-based
    elicitation — ``POST /policies/evaluate`` holds the gate and returns
    a hard ALLOW/DENY), so the hook should never see ASK; if it does, it
    must fail closed with ``deny`` rather than the old ``defer`` (which
    handed control to a possibly-permissive harness permission_mode,
    re-opening the bypass). ALLOW is deliberately NOT here — it returns
    None (see test_pre_tool_use_allow_returns_none). A wrong mapping here
    would, e.g., let a DENY verdict run the tool, defeating enforcement.
    """
    output = evaluation_response_to_hook_output("PreToolUse", {"result": action})
    assert output is not None
    hook_specific = output["hookSpecificOutput"]
    assert hook_specific["hookEventName"] == "PreToolUse"
    assert hook_specific["permissionDecision"] == expected_decision


def test_pre_tool_use_allow_returns_none() -> None:
    """
    A PreToolUse ALLOW yields no opinion (None), not ``"allow"``.

    ALLOW is the policy engine's default verdict when no policy matches a
    tool call. Emitting ``permissionDecision: "allow"`` would auto-approve
    the tool in the native harness, suppressing its own permission prompt
    — and, for Claude Code, the ``PermissionRequest`` hook that routes
    that prompt to the web UI. Returning None keeps the policy gate and
    the user's own consent gate independent: the policy layer may block
    (DENY) or demand approval (ASK), but must never silence the harness's
    native prompt. Regression guard for "claude-native elicitations stop
    showing in the web UI" once a PreToolUse policy hook was wired in.
    """
    output = evaluation_response_to_hook_output("PreToolUse", {"result": "POLICY_ACTION_ALLOW"})
    assert output is None


def test_pre_tool_use_deny_includes_reason() -> None:
    """
    A DENY verdict surfaces the policy reason as permissionDecisionReason.

    The reason is what the user/agent sees explaining the block. A
    failure (missing reason) would block tools with no explanation.
    """
    output = evaluation_response_to_hook_output(
        "PreToolUse",
        {"result": "POLICY_ACTION_DENY", "reason": "rm blocked by admin policy"},
    )
    assert output is not None
    hook_specific = output["hookSpecificOutput"]
    assert hook_specific["permissionDecision"] == "deny"
    assert hook_specific["permissionDecisionReason"] == "rm blocked by admin policy"


def test_pre_tool_use_unknown_action_returns_none() -> None:
    """
    An unrecognized/unspecified action yields no opinion (None).

    POLICY_ACTION_UNSPECIFIED (e.g. no agent / no policies) must not be
    coerced into allow or deny — returning None lets the harness apply
    its own default. A failure would fabricate a verdict from no policy.
    """
    output = evaluation_response_to_hook_output(
        "PreToolUse", {"result": "POLICY_ACTION_UNSPECIFIED"}
    )
    assert output is None


@pytest.mark.parametrize("hook_event", ["PostToolUse", "PostToolUseFailure"])
def test_post_tool_use_deny_maps_to_additional_context(hook_event: str) -> None:
    """
    A tool-result DENY becomes an additionalContext warning, not a block.

    These hooks fire after the tool ran, so they cannot block — the
    verdict is surfaced to the model as context. A failure would either
    drop the warning or wrongly attempt to block an already-run tool.
    """
    output = evaluation_response_to_hook_output(
        hook_event,
        {"result": "POLICY_ACTION_DENY", "reason": "Sensitive data in output"},
    )
    assert output is not None
    hook_specific = output["hookSpecificOutput"]
    assert hook_specific["hookEventName"] == hook_event
    # The warning text must carry the reason so the model sees why.
    assert hook_specific["additionalContext"] == "[Policy violation] Sensitive data in output"


def test_post_tool_use_allow_returns_none() -> None:
    """
    A PostToolUse ALLOW produces no output (nothing to inject).

    Only DENY warrants an additionalContext warning. A failure
    (emitting output on ALLOW) would spam the model with empty context
    on every successful tool result.
    """
    output = evaluation_response_to_hook_output("PostToolUse", {"result": "POLICY_ACTION_ALLOW"})
    assert output is None


def test_user_prompt_submit_maps_to_phase_request() -> None:
    """
    A UserPromptSubmit payload becomes a PHASE_REQUEST EvaluationRequest.

    The prompt text must land in ``event.data.text`` because the server's
    ``_build_evaluation_context`` reads REQUEST content from ``data.text``
    (falling back to ``data.content``). If the prompt were dropped, the
    request-phase gate would evaluate empty content and ALLOW everything.
    """
    result = hook_payload_to_evaluation_request(
        "UserPromptSubmit",
        {"prompt": "delete the prod database"},
    )
    assert result is not None
    event = result["event"]
    assert event["type"] == "PHASE_REQUEST"
    assert event["data"] == {"text": "delete the prod database"}
    # A context dict must exist so the per-harness hook can stamp model/harness.
    assert event["context"] == {}


def test_user_prompt_submit_missing_prompt_yields_empty_text() -> None:
    """
    A UserPromptSubmit payload with no ``prompt`` still produces a request.

    The text falls back to an empty string rather than ``None`` so the
    server always receives a well-formed REQUEST event.
    """
    result = hook_payload_to_evaluation_request("UserPromptSubmit", {})
    assert result is not None
    assert result["event"]["data"] == {"text": ""}


@pytest.mark.parametrize("action", ["POLICY_ACTION_DENY", "POLICY_ACTION_ASK"])
def test_user_prompt_submit_blocking_actions_emit_decision_block(action: str) -> None:
    """
    DENY (and a stray ASK) block the prompt via top-level ``decision``.

    UserPromptSubmit uses the top-level ``decision`` / ``reason`` contract
    (NOT ``permissionDecision``) — both harnesses parse ``decision: "block"``
    to drop the prompt before the model sees it. ASK is meant to be resolved
    server-side (``_hold_native_ask_gate``), so if the hook ever sees it, it
    must fail closed by blocking rather than letting the prompt through.
    """
    output = evaluation_response_to_hook_output(
        "UserPromptSubmit",
        {"result": action, "reason": "no prod mutations"},
    )
    assert output is not None
    # Top-level decision/reason, not hookSpecificOutput.permissionDecision.
    assert output == {"decision": "block", "reason": "no prod mutations"}


def test_user_prompt_submit_block_defaults_reason() -> None:
    """
    A block with no reason still carries a non-empty reason.

    Both harnesses drop a block whose reason is empty (the block is treated
    as invalid), so a missing reason must be defaulted or the gate would
    silently fail open.
    """
    output = evaluation_response_to_hook_output(
        "UserPromptSubmit", {"result": "POLICY_ACTION_DENY"}
    )
    assert output == {"decision": "block", "reason": "Denied by policy"}


@pytest.mark.parametrize("action", ["POLICY_ACTION_ALLOW", "POLICY_ACTION_UNSPECIFIED"])
def test_user_prompt_submit_non_blocking_actions_return_none(action: str) -> None:
    """
    ALLOW and the no-match default proceed with no output.

    Returning None lets the prompt reach the model. Unlike PreToolUse there
    is no separate user-consent gate on a prompt to preserve, so ALLOW need
    not emit anything.
    """
    output = evaluation_response_to_hook_output("UserPromptSubmit", {"result": action})
    assert output is None


def test_fail_closed_pre_tool_use_denies() -> None:
    """
    An unobtainable verdict on PreToolUse fails CLOSED with ``deny``.

    PreToolUse is the authoritative pre-execution gate for native tools —
    the sole enforcement point for connector-native ``mcp__*`` tools and
    native Bash/Write/Edit — so a verdict that cannot be fetched must deny
    rather than silently let the call through (issue #536).
    """
    output = fail_closed_hook_output("PreToolUse")
    assert output is not None
    hook_specific = output["hookSpecificOutput"]
    assert hook_specific["hookEventName"] == "PreToolUse"
    assert hook_specific["permissionDecision"] == "deny"
    # A deny is inert without a reason on the consuming harnesses, so one
    # must always be present.
    assert hook_specific["permissionDecisionReason"]


def test_fail_closed_user_prompt_submit_fails_closed() -> None:
    """
    ``UserPromptSubmit`` (``PHASE_REQUEST``) fails CLOSED on an unobtainable verdict.

    The request gate is the sole pre-turn enforcement point for native
    sessions — a server hiccup must not let an over-budget or otherwise-
    blocked request proceed. The output must be a top-level
    ``decision: "block"`` with a non-empty reason (both Claude Code and
    Codex drop a block with an empty reason).
    """
    output = fail_closed_hook_output("UserPromptSubmit")
    assert output is not None
    assert output["decision"] == "block"
    assert output["reason"]


def test_fail_closed_post_tool_use_fails_open() -> None:
    """
    ``PostToolUse`` (``PHASE_TOOL_RESULT``) fails OPEN (``None``).

    The tool has already executed by this point, so denying would only
    block an already-incurred side effect. Mirrors the runner-side
    ``FAIL_CLOSED_PHASES``.
    """
    assert fail_closed_hook_output("PostToolUse") is None


def test_fail_closed_unknown_event_fails_open() -> None:
    """
    An unrecognized hook event fails OPEN (``None``), not closed.

    Only the exact ``PreToolUse`` event denies; any novel event name added
    by a future harness must fall through to "no opinion" rather than
    accidentally blocking — the conservative default for an unknown gate.
    """
    assert fail_closed_hook_output("SomeNewEvent") is None


def test_fail_ask_pre_tool_use_returns_ask(monkeypatch: pytest.MonkeyPatch) -> None:
    """
    ``fail_ask_hook_output`` returns ``permissionDecision: "ask"`` for ``PreToolUse``.

    Using ``"ask"`` explicitly prompts the user regardless of permission mode
    (unlike ``None``, which fails open in ``bypassPermissions``/``acceptEdits``).
    """
    monkeypatch.delenv("OMNIGENT_POLICY_UNAVAILABLE_ACTION", raising=False)
    output = fail_ask_hook_output("PreToolUse")
    assert output is not None
    hook = output["hookSpecificOutput"]
    assert hook["hookEventName"] == "PreToolUse"
    assert hook["permissionDecision"] == "ask"
    assert hook["permissionDecisionReason"]


@pytest.mark.parametrize("raw", ["", "ask", "ASK", " ask "])
def test_fail_ask_pre_tool_use_respects_explicit_ask_override(
    monkeypatch: pytest.MonkeyPatch, raw: str
) -> None:
    """Empty or explicit ``ask`` override preserves interactive approval."""
    monkeypatch.setenv("OMNIGENT_POLICY_UNAVAILABLE_ACTION", raw)
    output = fail_ask_hook_output("PreToolUse")
    assert output is not None
    assert output["hookSpecificOutput"]["permissionDecision"] == "ask"


@pytest.mark.parametrize("raw", ["deny", "DENY", " deny ", "allow", "unknown"])
def test_fail_ask_pre_tool_use_fails_closed_when_deny_or_invalid(
    monkeypatch: pytest.MonkeyPatch, raw: str
) -> None:
    """``deny`` (and any unrecognized non-empty value) denies ``PreToolUse`` instead of asking."""
    monkeypatch.setenv("OMNIGENT_POLICY_UNAVAILABLE_ACTION", raw)
    output = fail_ask_hook_output("PreToolUse", "server connection refused")
    assert output is not None
    hook = output["hookSpecificOutput"]
    assert hook["hookEventName"] == "PreToolUse"
    assert hook["permissionDecision"] == "deny"
    assert "server connection refused" in hook["permissionDecisionReason"]


def test_fail_ask_deny_override_preserves_other_hook_events(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """With ``deny`` configured, ``UserPromptSubmit`` still blocks and result hooks fail open."""
    monkeypatch.setenv("OMNIGENT_POLICY_UNAVAILABLE_ACTION", "deny")
    prompt_out = fail_ask_hook_output("UserPromptSubmit")
    assert prompt_out is not None
    assert prompt_out["decision"] == "block"
    assert fail_ask_hook_output("PostToolUse") is None
    assert fail_ask_hook_output("PostToolUseFailure") is None


def test_fail_ask_pre_tool_use_with_detail_includes_detail() -> None:
    """Detail string is appended to the ask reason."""
    output = fail_ask_hook_output("PreToolUse", "server connection refused")
    assert output is not None
    assert "server connection refused" in output["hookSpecificOutput"]["permissionDecisionReason"]


def test_fail_ask_user_prompt_submit_still_fails_closed() -> None:
    """
    ``fail_ask_hook_output`` still blocks ``UserPromptSubmit``.

    The request gate is the sole pre-turn enforcement point; a server
    hiccup must not silently allow an over-budget or blocked request.
    """
    output = fail_ask_hook_output("UserPromptSubmit")
    assert output is not None
    assert output["decision"] == "block"
    assert output["reason"]


@pytest.mark.parametrize("hook_event", ["PostToolUse", "PostToolUseFailure"])
def test_fail_ask_post_tool_use_fails_open(hook_event: str) -> None:
    """Tool-result hooks fail open under fail-ask, same as fail-closed."""
    assert fail_ask_hook_output(hook_event) is None


def test_fail_ask_unknown_event_fails_open() -> None:
    """Unknown events fail open under fail-ask."""
    assert fail_ask_hook_output("SomeNewEvent") is None


def _resp(status: int, location: str | None = None) -> httpx.Response:
    """Build a fake response for re-auth classification tests."""
    headers = {"Location": location} if location else {}
    return httpx.Response(status, headers=headers, request=httpx.Request("POST", "https://ap/x"))


@pytest.mark.parametrize(
    ("response", "expected"),
    [
        (_resp(401), True),
        # Databricks Apps returns 403 "Invalid Token" for an expired bearer.
        (_resp(403), True),
        (_resp(302, "https://w.example.com/oidc/oauth2/v2.0/authorize"), True),
        (_resp(302, "https://omnigents.example.databricksapps.com/.auth/callback"), True),
        # Unrelated redirect / success must NOT trigger a wasted token round-trip.
        (_resp(302, "https://w.example.com/some/other/page"), False),
        (_resp(302, None), False),
        (_resp(200), False),
        (_resp(503), False),
    ],
)
def test_is_login_redirect_or_unauthorized_classifies_reauth_signals(
    response: httpx.Response, expected: bool
) -> None:
    """
    401 and an Apps OAuth-login 302 are re-auth signals; nothing else is.

    The Databricks Apps front door bounces an *expired* bearer with a
    ``302 → /oidc/`` (or ``/.auth/``), NOT a ``401`` — so a hook that only
    checked ``401`` silently failed closed once the one-shot token lapsed.
    This is the classifier that lets the hook re-mint instead.
    """
    assert _is_login_redirect_or_unauthorized(response) is expected


def _make_redirect_then_ok_client(
    seen_headers: list[dict[str, str]],
    *,
    redirect: httpx.Response,
    ok: httpx.Response,
) -> type:
    """Build an httpx.Client stub: redirect on attempt 1, ``ok`` thereafter."""

    class _Client:
        def __init__(self, *, headers: dict[str, str], timeout: object, **_kwargs: object) -> None:
            del timeout
            self._headers = headers

        def __enter__(self) -> _Client:
            return self

        def __exit__(self, *args: object) -> None:
            del args

        def post(self, url: str, *, json: dict[str, object]) -> httpx.Response:
            del url, json
            seen_headers.append(dict(self._headers))
            return redirect if len(seen_headers) == 1 else ok

    return _Client


def _make_sequence_client(
    responses: list[httpx.Response],
    request_bodies: list[dict[str, object]],
) -> type:
    """Build an httpx.Client stub that returns responses in order."""

    class _Client:
        def __init__(self, *, headers: dict[str, str], timeout: object, **_kwargs: object) -> None:
            del headers, timeout

        def __enter__(self) -> _Client:
            return self

        def __exit__(self, *args: object) -> None:
            del args

        def post(self, url: str, *, json: dict[str, object]) -> httpx.Response:
            del url
            request_bodies.append(dict(json))
            index = min(len(request_bodies) - 1, len(responses) - 1)
            return responses[index]

    return _Client


def test_post_evaluate_with_retry_recovers_from_429_with_stable_elicitation_id(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A transient 429 retries the same logical policy evaluation."""
    request = httpx.Request("POST", "https://ap/x")
    responses = [
        httpx.Response(429, text="rate limited", request=request),
        httpx.Response(200, json={"result": "POLICY_ACTION_ALLOW"}, request=request),
    ]
    request_bodies: list[dict[str, object]] = []
    sleeps: list[float] = []
    monkeypatch.setattr(
        native_policy_hook.httpx,
        "Client",
        _make_sequence_client(responses, request_bodies),
    )
    monkeypatch.setattr(native_policy_hook.time, "sleep", sleeps.append)

    resp, error = post_evaluate_with_retry(
        "https://ap/x", {}, {"event": {"type": "PHASE_REQUEST"}}, 5.0, "policy hook"
    )

    assert resp is responses[1]
    assert error is None
    assert sleeps == [1.0]
    assert len(request_bodies) == 2
    elicitation_id = request_bodies[0]["_omnigent_elicitation_id"]
    assert isinstance(elicitation_id, str)
    assert elicitation_id.startswith("elicit_evaluate_")
    assert all(body["_omnigent_elicitation_id"] == elicitation_id for body in request_bodies)


def test_post_evaluate_with_retry_bounds_retry_after(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A 429 honors ``Retry-After`` without exceeding the delay cap."""
    request = httpx.Request("POST", "https://ap/x")
    responses = [
        httpx.Response(429, headers={"Retry-After": "30"}, request=request),
        httpx.Response(200, json={"result": "POLICY_ACTION_ALLOW"}, request=request),
    ]
    request_bodies: list[dict[str, object]] = []
    sleeps: list[float] = []
    monkeypatch.setattr(
        native_policy_hook.httpx,
        "Client",
        _make_sequence_client(responses, request_bodies),
    )
    monkeypatch.setattr(native_policy_hook.time, "sleep", sleeps.append)

    resp, error = post_evaluate_with_retry("https://ap/x", {}, {"event": {}}, 5.0, "hook")

    assert resp is responses[1]
    assert error is None
    assert sleeps == [10.0]


def test_post_evaluate_with_retry_honors_retry_after_on_503(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A 503's ``Retry-After`` paces the retry, as a 429's does."""
    request = httpx.Request("POST", "https://ap/x")
    responses = [
        httpx.Response(503, headers={"Retry-After": "5"}, request=request),
        httpx.Response(200, json={"result": "POLICY_ACTION_ALLOW"}, request=request),
    ]
    sleeps: list[float] = []
    monkeypatch.setattr(native_policy_hook.httpx, "Client", _make_sequence_client(responses, []))
    monkeypatch.setattr(native_policy_hook.time, "sleep", sleeps.append)

    resp, error = post_evaluate_with_retry("https://ap/x", {}, {"event": {}}, 5.0, "hook")

    assert resp is responses[1]
    assert error is None
    assert sleeps == [5.0]


def test_post_evaluate_with_retry_keeps_backoff_over_a_shorter_503_hint(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A 503's short ``Retry-After`` is a floor, so it can't undercut the grown backoff."""
    request = httpx.Request("POST", "https://ap/x")
    responses = [
        *(httpx.Response(503, request=request) for _ in range(3)),
        httpx.Response(503, headers={"Retry-After": "1"}, request=request),
        httpx.Response(200, json={"result": "POLICY_ACTION_ALLOW"}, request=request),
    ]
    sleeps: list[float] = []
    monkeypatch.setattr(native_policy_hook.httpx, "Client", _make_sequence_client(responses, []))
    monkeypatch.setattr(native_policy_hook.time, "sleep", sleeps.append)

    resp, error = post_evaluate_with_retry("https://ap/x", {}, {"event": {}}, 5.0, "hook")

    assert resp is responses[-1]
    assert error is None
    assert sleeps == [1.0, 2.0, 4.0, 8.0]


def test_post_evaluate_with_retry_fails_closed_after_repeated_429(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Repeated 429s stop at the existing retry budget and fail closed."""
    request = httpx.Request("POST", "https://ap/x")
    responses = [httpx.Response(429, text="rate limited", request=request)]
    request_bodies: list[dict[str, object]] = []
    now = 0.0
    sleeps: list[float] = []

    def _sleep(delay: float) -> None:
        nonlocal now
        sleeps.append(delay)
        now += delay

    monkeypatch.setattr(
        native_policy_hook.httpx,
        "Client",
        _make_sequence_client(responses, request_bodies),
    )
    monkeypatch.setattr(native_policy_hook.time, "monotonic", lambda: now)
    monkeypatch.setattr(native_policy_hook.time, "sleep", _sleep)

    resp, error = post_evaluate_with_retry("https://ap/x", {}, {"event": {}}, 5.0, "hook")

    assert resp is None
    assert error is not None
    assert "retry budget exhausted" in error
    assert "server returned 429" in error
    assert sleeps[:5] == [1.0, 2.0, 4.0, 8.0, 10.0]
    assert 170.0 <= now <= 180.0
    assert len(request_bodies) == len(sleeps) + 1
    assert len({body["_omnigent_elicitation_id"] for body in request_bodies}) == 1


def test_post_evaluate_with_retry_keeps_non_429_4xx_single_attempt(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A non-rate-limit 4xx remains final without sleeping or retrying."""
    request = httpx.Request("POST", "https://ap/x")
    responses = [httpx.Response(422, text="invalid request", request=request)]
    request_bodies: list[dict[str, object]] = []
    sleeps: list[float] = []
    monkeypatch.setattr(
        native_policy_hook.httpx,
        "Client",
        _make_sequence_client(responses, request_bodies),
    )
    monkeypatch.setattr(native_policy_hook.time, "sleep", sleeps.append)

    resp, error = post_evaluate_with_retry("https://ap/x", {}, {"event": {}}, 5.0, "hook")

    assert resp is None
    assert error == "server returned 422: invalid request"
    assert sleeps == []
    assert len(request_bodies) == 1


@pytest.mark.parametrize(
    ("url", "expected_trust_env"),
    [
        ("http://127.0.0.1:6767/v1/sessions/s/policies/evaluate", False),
        ("https://omnigent.example.com/v1/sessions/s/policies/evaluate", True),
    ],
)
def test_post_evaluate_with_retry_bypasses_proxies_only_for_loopback_targets(
    monkeypatch: pytest.MonkeyPatch,
    url: str,
    expected_trust_env: bool,
) -> None:
    """Local policy callbacks bypass proxies; remote deployments retain them."""
    captured_trust_env: list[bool] = []

    class _Client:
        def __init__(
            self,
            *,
            headers: dict[str, str],
            timeout: object,
            trust_env: bool,
        ) -> None:
            del headers, timeout
            captured_trust_env.append(trust_env)

        def __enter__(self) -> _Client:
            return self

        def __exit__(self, *args: object) -> None:
            del args

        def post(self, request_url: str, *, json: dict[str, object]) -> httpx.Response:
            del json
            return httpx.Response(
                200,
                text='{"result":"POLICY_ACTION_ALLOW"}',
                request=httpx.Request("POST", request_url),
            )

    monkeypatch.setattr(native_policy_hook.httpx, "Client", _Client)

    response, error = post_evaluate_with_retry(url, {}, {"event": {}}, 5.0, "evaluate-policy hook")

    assert response is not None
    assert error is None
    assert captured_trust_env == [expected_trust_env]


_ALLOW_BODY = b'{"result":"POLICY_ACTION_ALLOW"}'


@contextlib.contextmanager
def _http_endpoint(status: int, body: bytes) -> Iterator[tuple[str, list[str]]]:
    """
    Serve *status*/*body* to every POST on a loopback port, recording request targets.

    Doubles as a forward-proxy stand-in: a proxied request arrives with the
    absolute URL as its target, a direct one with just the path.

    :param status: HTTP status to answer with.
    :param body: Response body.
    :returns: ``(base_url, targets)`` -- the targets list fills as requests land.
    """
    targets: list[str] = []

    class _Handler(BaseHTTPRequestHandler):
        protocol_version = "HTTP/1.1"

        def log_message(self, *args: object) -> None:
            del args

        def do_POST(self) -> None:
            self.rfile.read(int(self.headers.get("Content-Length") or 0))
            targets.append(self.path)
            self.send_response(status)
            self.send_header("Content-Type", "application/json")
            self.send_header("Content-Length", str(len(body)))
            self.end_headers()
            self.wfile.write(body)

    server = ThreadingHTTPServer(("127.0.0.1", 0), _Handler)
    thread = threading.Thread(target=server.serve_forever, daemon=True)
    thread.start()
    try:
        yield f"http://127.0.0.1:{server.server_address[1]}", targets
    finally:
        server.shutdown()
        server.server_close()
        thread.join(timeout=5)


def _point_proxy_env_at(monkeypatch: pytest.MonkeyPatch, proxy_url: str) -> None:
    """Export *proxy_url* the way a proxied host does: every scheme, no loopback exemption."""
    for name in ("HTTP_PROXY", "HTTPS_PROXY", "ALL_PROXY"):
        monkeypatch.setenv(name, proxy_url)
        monkeypatch.setenv(name.lower(), proxy_url)
    for name in ("NO_PROXY", "no_proxy"):
        monkeypatch.delenv(name, raising=False)


def test_post_evaluate_with_retry_loopback_callback_ignores_ambient_proxy(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """
    A loopback callback reaches the local server even when the host exports a proxy.

    On a proxied host the runner-local relay is ``127.0.0.1``, which the proxy
    resolves against itself and refuses. Sending that callback through the
    proxy made every prompt fail closed; it must connect directly and never
    consult the proxy at all.
    """
    # Keep the fail-closed retry loop short so the buggy path fails in seconds.
    monkeypatch.setattr(native_policy_hook, "_EVALUATE_POLICY_RETRY_BUDGET_S", 3.0)
    with (
        _http_endpoint(200, _ALLOW_BODY) as (relay_url, relay_targets),
        _http_endpoint(502, b"proxy: connect to 127.0.0.1 refused") as (proxy_url, proxy_targets),
    ):
        _point_proxy_env_at(monkeypatch, proxy_url)
        resp, error = post_evaluate_with_retry(
            f"{relay_url}/policies/evaluate",
            {"Authorization": "Bearer relay-token"},
            {"event": {}},
            5.0,
            "evaluate-policy hook",
        )

    assert error is None, f"loopback callback failed: {error}; proxy saw {proxy_targets!r}"
    assert resp is not None and resp.json() == {"result": "POLICY_ACTION_ALLOW"}
    assert relay_targets == ["/policies/evaluate"]
    assert proxy_targets == []


def test_post_evaluate_with_retry_remote_callback_honours_ambient_proxy(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """
    A non-loopback callback still travels through the environment's proxy.

    Hosted deployments reach the Omnigent server only through a corporate
    proxy, so the bypass must stay limited to loopback targets. The server
    name here does not resolve; the request can only succeed via the proxy.
    """
    url = "http://omnigent-server.corp.invalid/v1/sessions/s/policies/evaluate"
    with _http_endpoint(200, _ALLOW_BODY) as (proxy_url, proxy_targets):
        _point_proxy_env_at(monkeypatch, proxy_url)
        resp, error = post_evaluate_with_retry(url, {}, {"event": {}}, 5.0, "evaluate-policy hook")

    assert error is None
    assert resp is not None and resp.json() == {"result": "POLICY_ACTION_ALLOW"}
    assert proxy_targets == [url]


@pytest.mark.parametrize(
    "url",
    [
        "http://127.0.0.1:28700/policies/evaluate",
        "http://127.8.9.10:1/x",
        "http://localhost:6767/x",
        "http://relay.localhost/x",
        "http://[::1]:6767/x",
        "https://omnigent.example.com/x",
        "http://10.0.0.7:6767/x",
        "http://[fe80::1]:6767/x",
        "not a url",
        "",
        "http://[bad",
        "http://[::1",
    ],
)
def test_is_loopback_url_matches_the_sdk_helper(url: str) -> None:
    """The hook's stdlib copy must classify URLs exactly like the SDK helper it mirrors."""
    from omnigent_client._http import is_loopback_url as sdk_is_loopback_url

    assert native_policy_hook.is_loopback_url(url) is sdk_is_loopback_url(url)


def test_policy_hook_import_does_not_load_the_sdk() -> None:
    """
    Importing the hook module must not pull in ``omnigent_client``.

    The hook runs as a fresh subprocess on every native tool call; the SDK
    package loads the server schemas and roughly triples that startup time.
    """
    probe = (
        "import sys; import omnigent.native.native_policy_hook; "
        "loaded = {name.partition('.')[0] for name in sys.modules}; "
        "sys.exit(1 if 'omnigent_client' in loaded else 0)"
    )
    result = subprocess.run(
        [sys.executable, "-c", probe],
        cwd=Path(__file__).resolve().parents[1],
        capture_output=True,
        text=True,
        check=False,
    )
    assert result.returncode == 0, (
        f"omnigent_client was imported by the hook module\n{result.stderr}"
    )


def test_post_evaluate_with_retry_reauths_on_login_redirect(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """
    A 302→/oidc/ re-mints the bearer and retries, returning the real verdict.

    Regression guard for the production bug where an "old" native session
    (token past the ~1h Databricks OAuth lifetime) failed CLOSED on every tool
    call. The first attempt carries the lapsed token (302), the retry carries
    the fresh token and gets the ALLOW verdict — exactly as the runner's
    refresh-capable ``_RunnerDatabricksAuth`` does for its own callbacks.
    """
    seen_headers: list[dict[str, str]] = []
    redirect = httpx.Response(
        302,
        headers={"Location": "https://w.example.com/oidc/oauth2/v2.0/authorize"},
        request=httpx.Request("POST", "https://ap/x"),
    )
    ok = httpx.Response(
        200,
        text='{"result":"POLICY_ACTION_ALLOW"}',
        request=httpx.Request("POST", "https://ap/x"),
    )
    monkeypatch.setattr(
        native_policy_hook.httpx,
        "Client",
        _make_redirect_then_ok_client(seen_headers, redirect=redirect, ok=ok),
    )
    reauth_calls: list[int] = []

    def _reauth() -> dict[str, str]:
        reauth_calls.append(1)
        return {"Authorization": "Bearer fresh", "X-Databricks-Org-Id": "o1"}

    resp, error = post_evaluate_with_retry(
        "https://ap/x",
        {"Authorization": "Bearer stale"},
        {"event": {}},
        5.0,
        "evaluate-policy hook",
        reauth=_reauth,
    )

    assert resp is ok
    assert error is None
    assert reauth_calls == [1]  # re-minted exactly once
    assert seen_headers[0]["Authorization"] == "Bearer stale"  # first attempt: lapsed token
    assert seen_headers[1]["Authorization"] == "Bearer fresh"  # retry: fresh token


@pytest.mark.parametrize("sever", ["504", "hinted-504", "torn"])
def test_post_evaluate_with_retry_reparks_a_held_ask_poll_the_gateway_severed(
    monkeypatch: pytest.MonkeyPatch,
    sever: str,
) -> None:
    """
    A held ASK poll the gateway severs re-POSTs the same id and spends no budget.

    The Databricks front door caps any request at 300s and answers 504 (or
    tears the connection down). The transient budget is 30s from the first
    attempt, so counting that 504 as a fault exhausted it at once and an
    unattended ASK gate failed closed after five minutes.
    """
    clock = {"t": 0.0}
    monkeypatch.setattr(native_policy_hook.time, "monotonic", lambda: clock["t"])
    sleeps: list[float] = []
    monkeypatch.setattr(native_policy_hook.time, "sleep", sleeps.append)
    held = native_policy_hook._EVALUATE_POLICY_HELD_POLL_FLOOR_S + 290.0
    bodies: list[dict[str, object]] = []
    ok = httpx.Response(
        200,
        text='{"result":"POLICY_ACTION_ALLOW"}',
        request=httpx.Request("POST", "https://ap/x"),
    )

    class _Client:
        def __init__(self, *, headers: dict[str, str], timeout: object, **_kwargs: object) -> None:
            del headers, timeout

        def __enter__(self) -> _Client:
            return self

        def __exit__(self, *args: object) -> None:
            del args

        def post(self, url: str, *, json: dict[str, object]) -> httpx.Response:
            bodies.append(json)
            if len(bodies) > 2:
                return ok
            clock["t"] += held  # the gateway held the poll for its full budget
            req = httpx.Request("POST", url)
            if sever == "504":
                return httpx.Response(504, request=req)
            if sever == "hinted-504":
                # A Retry-After on a severed held poll must not skip the re-park.
                return httpx.Response(504, headers={"Retry-After": "5"}, request=req)
            raise httpx.RemoteProtocolError("gateway severed the poll", request=req)

    monkeypatch.setattr(native_policy_hook.httpx, "Client", _Client)

    resp, error = post_evaluate_with_retry(
        "https://ap/x", {}, {"event": {}}, 86400.0, "evaluate-policy hook"
    )

    assert resp is ok
    assert error is None
    assert len(bodies) == 3
    assert len({body["_omnigent_elicitation_id"] for body in bodies}) == 1, (
        "every re-POST must re-park the same elicitation"
    )
    assert sleeps == [], "a severed held poll re-POSTs immediately"


def test_post_evaluate_with_retry_slow_429_spends_the_budget(
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    """A 429 after a held poll is a rate limit, not a gateway sever."""
    clock = {"t": 0.0}
    monkeypatch.setattr(native_policy_hook.time, "monotonic", lambda: clock["t"])
    sleeps: list[float] = []
    monkeypatch.setattr(native_policy_hook.time, "sleep", sleeps.append)
    held = native_policy_hook._EVALUATE_POLICY_HELD_POLL_FLOOR_S + 290.0
    bodies: list[dict[str, object]] = []
    ok = httpx.Response(
        200,
        text='{"result":"POLICY_ACTION_ALLOW"}',
        request=httpx.Request("POST", "https://ap/x"),
    )

    class _Client:
        def __init__(self, *, headers: dict[str, str], timeout: object, **_kwargs: object) -> None:
            del headers, timeout

        def __enter__(self) -> _Client:
            return self

        def __exit__(self, *args: object) -> None:
            del args

        def post(self, url: str, *, json: dict[str, object]) -> httpx.Response:
            bodies.append(json)
            if len(bodies) > 2:
                return ok
            clock["t"] += held
            return httpx.Response(429, request=httpx.Request("POST", url))

    monkeypatch.setattr(native_policy_hook.httpx, "Client", _Client)

    resp, error = post_evaluate_with_retry(
        "https://ap/x", {}, {"event": {}}, 86400.0, "evaluate-policy hook"
    )

    assert resp is None
    assert error is not None
    assert "retry budget exhausted" in error
    assert "server returned 429" in error
    assert len(bodies) == 1
    assert sleeps == []
    assert "re-parking" not in capsys.readouterr().err


def test_post_evaluate_with_retry_fast_5xx_still_exhausts_the_budget(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """
    A server answering 5xx at once is a fault bounded by the transient budget.

    Only a poll held past the floor is a gateway sever; a sick server that
    refuses quickly must still fail closed once the budget is spent.
    """
    clock = {"t": 0.0}
    monkeypatch.setattr(native_policy_hook.time, "monotonic", lambda: clock["t"])

    def _sleep(seconds: float) -> None:
        """
        Advance the fake clock instead of waiting.

        :param seconds: Backoff the loop asked for.
        :returns: None.
        """
        clock["t"] += seconds

    monkeypatch.setattr(native_policy_hook.time, "sleep", _sleep)
    posts: list[str] = []

    class _Client:
        def __init__(self, *, headers: dict[str, str], timeout: object, **_kwargs: object) -> None:
            del headers, timeout

        def __enter__(self) -> _Client:
            return self

        def __exit__(self, *args: object) -> None:
            del args

        def post(self, url: str, *, json: dict[str, object]) -> httpx.Response:
            del json
            posts.append(url)
            return httpx.Response(503, request=httpx.Request("POST", url))

    monkeypatch.setattr(native_policy_hook.httpx, "Client", _Client)

    resp, error = post_evaluate_with_retry(
        "https://ap/x", {}, {"event": {}}, 86400.0, "evaluate-policy hook"
    )

    assert resp is None
    assert error is not None and "retry budget exhausted" in error
    assert 170.0 <= clock["t"] <= 180.0, "retried within the budget, then gave up"


def test_post_evaluate_with_retry_reauths_on_403_invalid_token(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """
    A 403 "Invalid Token" re-mints the bearer and retries, returning the verdict.

    Databricks Apps returns 403 (not 401) for an expired bearer. Guards the fix
    that added 403 to the re-auth signal set alongside 401 and 302→/oidc/.
    """
    seen_headers: list[dict[str, str]] = []
    forbidden = httpx.Response(
        403,
        text="Invalid Token",
        request=httpx.Request("POST", "https://ap/x"),
    )
    ok = httpx.Response(
        200,
        text='{"result":"POLICY_ACTION_ALLOW"}',
        request=httpx.Request("POST", "https://ap/x"),
    )
    monkeypatch.setattr(
        native_policy_hook.httpx,
        "Client",
        _make_redirect_then_ok_client(seen_headers, redirect=forbidden, ok=ok),
    )
    reauth_calls: list[int] = []

    def _reauth() -> dict[str, str]:
        reauth_calls.append(1)
        return {"Authorization": "Bearer fresh"}

    resp, error = post_evaluate_with_retry(
        "https://ap/x",
        {"Authorization": "Bearer stale"},
        {"event": {}},
        5.0,
        "evaluate-policy hook",
        reauth=_reauth,
    )

    assert resp is ok
    assert error is None
    assert reauth_calls == [1]
    assert seen_headers[0]["Authorization"] == "Bearer stale"
    assert seen_headers[1]["Authorization"] == "Bearer fresh"


def test_post_evaluate_with_retry_no_reauth_fails_on_redirect(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """
    With no ``reauth`` callable, a login-redirect fails closed with a clear reason.

    Callers without a token source (e.g. codex/kimi today) still fail closed on
    a 302→/oidc bounce, but the helper rejects the redirect explicitly (rather
    than leaning on ``raise_for_status``'s version-dependent 3xx handling and a
    cryptic downstream "empty/malformed response"): it returns ``None`` with an
    error that names the login redirect, and does not retry.
    """
    seen_headers: list[dict[str, str]] = []
    redirect = httpx.Response(
        302,
        headers={"Location": "https://w.example.com/oidc/x"},
        request=httpx.Request("POST", "https://ap/x"),
    )
    monkeypatch.setattr(
        native_policy_hook.httpx,
        "Client",
        _make_redirect_then_ok_client(seen_headers, redirect=redirect, ok=redirect),
    )
    resp, error = post_evaluate_with_retry(
        "https://ap/x", {}, {"event": {}}, 5.0, "evaluate-policy hook"
    )
    assert resp is None
    assert error is not None
    assert "login redirect" in error and "302" in error
    assert len(seen_headers) == 1  # one attempt; a 302 is not retried without reauth


def test_post_evaluate_with_retry_reauth_unavailable_fails_closed(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """
    When re-mint yields no token, the helper returns ``None`` (caller fails closed).

    Re-auth is best-effort: a ``reauth`` that returns ``None`` (no creds /
    transient mint failure) must not loop — the redirect is rejected explicitly
    (returning ``None`` with a login-redirect error) so the caller keeps the
    fail-closed safety net.
    """
    seen_headers: list[dict[str, str]] = []
    redirect = httpx.Response(
        302,
        headers={"Location": "https://w.example.com/oidc/x"},
        request=httpx.Request("POST", "https://ap/x"),
    )
    monkeypatch.setattr(
        native_policy_hook.httpx,
        "Client",
        _make_redirect_then_ok_client(seen_headers, redirect=redirect, ok=redirect),
    )
    resp, error = post_evaluate_with_retry(
        "https://ap/x",
        {"Authorization": "Bearer stale"},
        {"event": {}},
        5.0,
        "evaluate-policy hook",
        reauth=lambda: None,
    )
    assert resp is None
    assert error is not None
    assert "login redirect" in error and "302" in error
    assert len(seen_headers) == 1  # one attempt only; no retry loop


# ── shared policy-hook header plumbing (writer + reader) ─────────────


def test_policy_hook_request_headers_merges_baked_auth(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """The reader merges the executor-baked auth + routing headers.

    The import-free hook subprocess can't resolve credentials in-process, so
    the executor bakes them into ``_OMNIGENT_AUTH_HEADERS``; the reader must
    fold them onto ``Content-Type`` for the policy POST.
    """
    monkeypatch.setenv(
        "_OMNIGENT_AUTH_HEADERS",
        '{"Authorization": "Bearer tok", "X-Databricks-Org-Id": "org123"}',
    )
    assert native_policy_hook.policy_hook_request_headers() == {
        "Content-Type": "application/json",
        "Authorization": "Bearer tok",
        "X-Databricks-Org-Id": "org123",
    }


@pytest.mark.parametrize("raw", ["", "not json", "[1,2]"])
def test_policy_hook_request_headers_tolerates_missing_or_bad_env(
    monkeypatch: pytest.MonkeyPatch, raw: str
) -> None:
    """Absent / malformed env → just ``Content-Type`` (local-unauth path).

    A bad value must not crash the hook nor inject garbage headers — the
    server simply decides without auth (a local unauthenticated server needs
    none).
    """
    if raw:
        monkeypatch.setenv("_OMNIGENT_AUTH_HEADERS", raw)
    else:
        monkeypatch.delenv("_OMNIGENT_AUTH_HEADERS", raising=False)
    assert native_policy_hook.policy_hook_request_headers() == {"Content-Type": "application/json"}


def test_policy_hook_wrapper_script_bakes_auth_and_routing(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """The writer bakes bearer + routing into the wrapper via the one builder.

    A new harness wiring up its hook through this helper gets auth AND
    workspace routing for free — the gap that left the cursor/hermes hooks
    posting unauthenticated and unrouted.
    """
    import omnigent.cli_auth as cli_auth
    import omnigent.runner._entry as entry

    monkeypatch.setattr(
        entry, "_make_auth_token_factory", lambda *, server_url=None: lambda: "tok"
    )
    monkeypatch.setattr(cli_auth, "load_databricks_org_id", lambda _url: "org123")

    script = native_policy_hook.policy_hook_wrapper_script(
        "https://acme.databricks.com/api/2.0/omnigent", "conv_x", "/path/hook.py"
    )

    assert script.startswith("#!/bin/sh\n")
    assert "_OMNIGENT_SERVER_URL=https://acme.databricks.com/api/2.0/omnigent" in script
    assert "_OMNIGENT_SESSION_ID=conv_x" in script
    # The baked headers carry BOTH the bearer and the routing header.
    line = next(
        ln for ln in script.splitlines() if ln.startswith("export _OMNIGENT_AUTH_HEADERS=")
    )
    assert "Bearer tok" in line
    assert "X-Databricks-Org-Id" in line and "org123" in line


def test_policy_hook_wrapper_script_omits_auth_when_unauthenticated(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """No token + no recorded selector → empty auth dict (local-unauth runs).

    The wrapper still exports the (empty) header dict, so the reader yields
    just ``Content-Type`` — non-workspace callers are unaffected.
    """
    import omnigent.cli_auth as cli_auth
    import omnigent.runner._entry as entry

    monkeypatch.setattr(entry, "_make_auth_token_factory", lambda *, server_url=None: None)
    monkeypatch.setattr(cli_auth, "load_databricks_org_id", lambda _url: None)

    script = native_policy_hook.policy_hook_wrapper_script(
        "http://127.0.0.1:6767", "conv_local", "/path/hook.py"
    )
    line = next(
        ln for ln in script.splitlines() if ln.startswith("export _OMNIGENT_AUTH_HEADERS=")
    )
    assert "Bearer" not in line
    assert "X-Databricks-Org-Id" not in line


def test_policy_hook_reauth_remints_and_preserves_routing_header(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """The shared reauth re-mints the bearer and keeps the routing header.

    When a baked one-shot token lapses, the four hooks (codex/kimi/cursor/
    hermes) that wire this builder must mint a fresh bearer through the same
    factory the refresh-capable runtime auth uses — without dropping the
    workspace-routing header that travels alongside it.
    """
    monkeypatch.setattr(
        "omnigent.runner._entry._make_auth_token_factory",
        lambda _server_url: lambda: "fresh-token",
    )
    reauth = native_policy_hook.policy_hook_reauth(
        "https://acme.databricks.com/api/2.0/omnigent",
        {"Authorization": "Bearer stale", "X-Databricks-Org-Id": "o9"},
    )
    assert reauth() == {"Authorization": "Bearer fresh-token", "X-Databricks-Org-Id": "o9"}


def test_policy_hook_reauth_returns_none_without_factory(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """No refresh mechanism (local/unauth) → ``None`` so the caller fails closed."""
    monkeypatch.setattr(
        "omnigent.runner._entry._make_auth_token_factory",
        lambda _server_url: None,
    )
    reauth = native_policy_hook.policy_hook_reauth(
        "http://127.0.0.1:6767", {"Content-Type": "application/json"}
    )
    assert reauth() is None


def test_documented_tool_response_takes_precedence() -> None:
    result = hook_payload_to_evaluation_request(
        "PostToolUse",
        {
            "tool_name": "Bash",
            "tool_input": {"command": "ls"},
            "tool_response": "actual result",
            "tool_output": "legacy",
        },
    )
    assert result is not None
    assert result["event"]["data"]["result"] == "actual result"


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("hook_kind", "scenario", "failure"),
    [
        (kind, scenario, fault)
        for kind, scenario in [
            ("policy", "short"),
            ("policy", "exhausted"),
            ("permission", "long"),
            ("policy", "held"),
            ("permission", "held"),
            ("relay", "short"),
            ("relay", "exhausted"),
            ("relay", "held"),
        ]
        for fault in ["drop", "503"]
        # Only a torn connection proves the relay had a healthy held poll.
        if (kind, scenario, fault) != ("relay", "held", "503")
    ]
    + [("policy", "exhausted", "proxy"), ("relay", "slow", "502")],
)
async def test_hook_outage_grid(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path, failure: str, hook_kind: str, scenario: str
) -> None:
    # Real HTTP faults guard retry timing and stable decisions that isolated client stubs miss.
    from omnigent.harnesses.claude_native import bridge as relay_bridge
    from omnigent.harnesses.claude_native import hook as permission_hook

    monkeypatch.delenv(native_policy_hook.POLICY_UNAVAILABLE_ACTION_ENV, raising=False)
    now = 0.0
    attempts: list[tuple[float, dict[str, object]]] = []
    sleeps: list[float] = []
    held_ended_at: float | None = None
    recovery_at = {
        "short": 60.0,
        "exhausted": 200.0,
        "long": 1800.0,
        "held": 120.0,
        "slow": 2000.0,
    }[scenario]

    def sleep(seconds: float) -> None:
        nonlocal now
        now += seconds
        sleeps.append(seconds)

    clock = SimpleNamespace(monotonic=lambda: now, sleep=sleep, time=time.time)
    monkeypatch.setattr(native_policy_hook, "time", clock)
    monkeypatch.setattr(permission_hook, "time", clock)
    monkeypatch.setattr(relay_bridge, "time", clock)
    verdict = (
        {"result": "POLICY_ACTION_DENY"}
        if hook_kind in {"policy", "relay"}
        else {
            "hookSpecificOutput": {
                "hookEventName": "PermissionRequest",
                "decision": {"behavior": "deny"},
            }
        }
    )

    class Handler(BaseHTTPRequestHandler):
        def log_message(self, *args: object) -> None:
            pass

        def do_CONNECT(self) -> None:
            attempts.append((now, {}))
            self.send_error(503)

        def do_POST(self) -> None:
            nonlocal now, held_ended_at, recovery_at
            body = json.loads(self.rfile.read(int(self.headers["Content-Length"])))
            attempts.append((now, body))
            if scenario == "held" and held_ended_at is None:
                # A healthy hold outlives the policy outage budget before the proxy cuts it.
                now += 300.0
                held_ended_at = now
                recovery_at += now
                failed = True
            else:
                failed = now < recovery_at
            if scenario == "slow":
                # A gateway can spend twenty seconds failing to connect upstream.
                now += 20.0
            if failed and failure == "drop":
                self.connection.shutdown(socket.SHUT_RDWR)
                self.connection.close()
                return
            encoded = json.dumps(verdict).encode() if not failed else b"unavailable"
            self.send_response((502 if failure == "502" else 503) if failed else 200)
            self.send_header("Content-Length", str(len(encoded)))
            self.end_headers()
            self.wfile.write(encoded)

    server = ThreadingHTTPServer(("127.0.0.1", 0), Handler)
    thread = threading.Thread(target=server.serve_forever, daemon=True)
    thread.start()
    try:
        url = f"http://127.0.0.1:{server.server_port}/hook"
        if failure == "proxy":
            _point_proxy_env_at(monkeypatch, url)
            url = "https://policy.example.test/hook"
        if hook_kind == "relay":
            from omnigent.harnesses.pi_native import bridge as pi_bridge

            monkeypatch.setattr(pi_bridge, "_BRIDGE_ROOT", tmp_path / "pi-native")
            bridge_dir = pi_bridge.prepare_bridge_dir("conv_outage")

            async def unused_executor(
                name: str, arguments: dict[str, object]
            ) -> dict[str, object]:
                raise AssertionError("the policy relay must not execute tools")

            async with httpx.AsyncClient(base_url=url, trust_env=False) as client:
                relay = relay_bridge.start_tool_relay(
                    bridge_dir=bridge_dir,
                    tools=[],
                    tool_executor=unused_executor,
                    loop=asyncio.get_running_loop(),
                    policy_client=client,
                    session_id="conv_outage",
                )
                try:
                    info = json.loads((bridge_dir / "tool_relay.json").read_text())
                    response = await asyncio.to_thread(
                        httpx.post,
                        info["url"] + "/hook/claude/evaluate-policy",
                        headers={"Authorization": "Bearer " + info["token"]},
                        json={
                            "hook_event_name": "PreToolUse",
                            "tool_name": "Read",
                            "tool_input": {},
                        },
                    )
                    error = None
                finally:
                    relay.close()
            if scenario != "exhausted":
                verdict = evaluation_response_to_hook_output("PreToolUse", verdict)
        elif hook_kind == "policy":
            response, error = post_evaluate_with_retry(url, {}, {"event": {}}, 86400.0, "policy")
        else:
            response = permission_hook._post_hook_with_reattach(
                url, {}, {"hook_event_name": "PermissionRequest"}, "permission"
            )
            error = None
    finally:
        server.shutdown()
        server.server_close()
        thread.join(timeout=5)

    if scenario == "slow":
        assert response is not None
        assert response.json()["hookSpecificOutput"]["permissionDecision"] == "ask"
        assert 140.0 <= now <= 200.0, "slow 502s must consume the continuous-outage budget"
        assert len(sleeps) >= 3 and sleeps[2] > sleeps[0], "failed connects must back off"
    elif scenario == "exhausted" and hook_kind == "relay":
        assert response is not None
        assert response.json()["hookSpecificOutput"]["permissionDecision"] == "ask"
        assert 170.0 <= now <= 180.0
    elif scenario == "exhausted":
        assert response is None
        assert error and "retry budget exhausted" in error
        assert 170.0 <= now <= 180.0
        output = fail_ask_hook_output("PreToolUse", error)
        assert output is not None
        assert output["hookSpecificOutput"]["permissionDecision"] == "ask"
    else:
        assert response is not None, "the hook lost the server's decision during the outage"
        assert response.json() == verdict
        assert error is None
        assert now >= recovery_at
    if failure == "proxy":
        assert len(attempts) > 1, "a refused CONNECT must retry within the outage budget"
    else:
        assert len({body["_omnigent_elicitation_id"] for _, body in attempts}) == 1
    if scenario == "held":
        assert attempts[1][0] == held_ended_at, "a healthy hold must reattach without a backoff"


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("fault", "kind"),
    [
        (fault, kind)
        for fault in ["held_504", "single_hold"]
        for kind in ["relay", "claude", "kimi"]
    ]
    + [(fault, kind) for fault in ["trickle", "refresh_lock"] for kind in ["claude", "kimi"]],
)
async def test_policy_hook_absolute_deadline(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
    kind: str,
    fault: str,
) -> None:
    # A healthy-hold reset must never let the harness kill an unanswered policy gate.
    from omnigent.harnesses.claude_native import bridge, hook
    from omnigent.harnesses.kimi_native import bridge as kimi_bridge
    from omnigent.harnesses.kimi_native import hook as kimi_hook
    from omnigent.harnesses.pi_native import bridge as pi_bridge

    monkeypatch.delenv(native_policy_hook.POLICY_UNAVAILABLE_ACTION_ENV, raising=False)
    now = 0.0
    bodies: list[dict[str, object]] = []
    disconnected = threading.Event()
    release_lock = threading.Event()
    lock_thread: threading.Thread | None = None
    if fault == "held_504":

        def sleep(seconds: float) -> None:
            nonlocal now
            now += seconds

        clock = SimpleNamespace(monotonic=lambda: now, time=lambda: 10000.0 + now, sleep=sleep)
        for module in (native_policy_hook, bridge, hook, kimi_hook):
            monkeypatch.setattr(module, "time", clock)
    else:
        # Scale the hook's answer window to 0.3 seconds; keep the real transport clock.
        monkeypatch.setattr(bridge, "_CLAUDE_POLICY_HOOK_TIMEOUT_S", 60.3, raising=False)
        monkeypatch.setattr(hook, "_CLAUDE_POLICY_HOOK_TIMEOUT_S", 60.3, raising=False)
        monkeypatch.setattr(kimi_hook, "_KIMI_HOOK_TIMEOUT_S", 60.3)

    class Handler(BaseHTTPRequestHandler):
        def log_message(self, *args: object) -> None:
            pass

        def do_POST(self) -> None:
            nonlocal now
            raw = self.rfile.read(int(self.headers["Content-Length"]))
            if fault == "refresh_lock":
                if self.path == "/oauth/token":
                    encoded = b'{"access_token":"fresh","expires_in":3600}'
                    self.send_response(200)
                    self.send_header("Content-Length", str(len(encoded)))
                    self.end_headers()
                    self.wfile.write(encoded)
                    return
                bodies.append(json.loads(raw))
                self.send_response(401)
                self.send_header("Content-Length", "0")
                self.end_headers()
                return
            bodies.append(json.loads(raw))
            if fault == "trickle":
                # Bytes arriving inside each read timeout must not extend the total deadline.
                encoded = b'{"result":"POLICY_ACTION_ALLOW","reason":"slow response"}'
                self.send_response(200)
                self.send_header("Content-Length", str(len(encoded)))
                self.end_headers()
                try:
                    for byte in encoded:
                        self.wfile.write(bytes([byte]))
                        self.wfile.flush()
                        time.sleep(0.025)
                except (BrokenPipeError, ConnectionResetError):
                    disconnected.set()
                return
            if fault == "single_hold":
                self.connection.settimeout(2.0)
                try:
                    if self.connection.recv(1) == b"":
                        disconnected.set()
                        return
                except TimeoutError:
                    pass
            elif len(bodies) <= 80:
                now += min(11.0, 540.0 - now) if now < 540.0 else 11.0
                self.send_response(504)
                self.send_header("Content-Length", "0")
                self.end_headers()
                return
            encoded = b'{"result":"POLICY_ACTION_DENY","reason":"server decision"}'
            self.send_response(200)
            self.send_header("Content-Length", str(len(encoded)))
            self.end_headers()
            self.wfile.write(encoded)

    server = ThreadingHTTPServer(("127.0.0.1", 0), Handler)
    server.daemon_threads = True
    threading.Thread(target=server.serve_forever, daemon=True).start()
    started = time.monotonic()
    try:
        url = f"http://127.0.0.1:{server.server_port}"
        if fault == "refresh_lock":
            # A real credential lock must not let reauthentication outlast the hook.
            fcntl = pytest.importorskip("fcntl")
            from omnigent import cli_auth

            monkeypatch.setenv("OMNIGENT_DATA_DIR", str(tmp_path / "auth"))
            monkeypatch.delenv("OMNIGENT_RUNNER_INITIAL_AUTH_TOKEN", raising=False)
            monkeypatch.delenv("OMNIGENT_RUNNER_DELEGATED_AUTH", raising=False)
            cli_auth.store_token(
                url,
                token="expired",
                user_id="user",
                expires_at=time.time() + 30,
                refresh_token="refresh",
            )
            lock_path = cli_auth._token_file_path().with_suffix(".lock")
            acquired = threading.Event()

            def hold_lock() -> None:
                with lock_path.open("w") as locked:
                    fcntl.flock(locked, fcntl.LOCK_EX)
                    acquired.set()
                    release_lock.wait(1.5)
                    fcntl.flock(locked, fcntl.LOCK_UN)

            lock_thread = threading.Thread(target=hold_lock, daemon=True)
            lock_thread.start()
            assert await asyncio.to_thread(acquired.wait, 1.0)
        if kind == "relay":
            monkeypatch.setattr(pi_bridge, "_BRIDGE_ROOT", tmp_path / "pi")
            root = pi_bridge.prepare_bridge_dir("conv_deadline")

            async def no_tools(name: str, arguments: dict[str, object]) -> dict[str, object]:
                raise AssertionError("policy checking cannot execute a tool")

            async with httpx.AsyncClient(base_url=url, trust_env=False) as client:
                relay = bridge.start_tool_relay(
                    bridge_dir=root,
                    tools=[],
                    tool_executor=no_tools,
                    loop=asyncio.get_running_loop(),
                    policy_client=client,
                    session_id="conv_deadline",
                )
                try:
                    info = json.loads((root / "tool_relay.json").read_text())
                    response = await asyncio.to_thread(
                        httpx.post,
                        info["url"] + "/hook/claude/evaluate-policy",
                        headers={"Authorization": "Bearer " + info["token"]},
                        json={
                            "hook_event_name": "PreToolUse",
                            "tool_name": "Read",
                            "tool_input": {},
                        },
                        timeout=4.0,
                    )
                    output = response.json()
                finally:
                    relay.close()
        else:
            if kind == "claude":
                monkeypatch.setattr(bridge, "_TRUSTED_PARENT", tmp_path)
                monkeypatch.setattr(bridge, "_BRIDGE_ROOT", tmp_path / "claude")
                root = bridge.prepare_bridge_dir(
                    "conv_deadline",
                    bridge_id="bridge_deadline",
                    workspace=tmp_path,
                )
                bridge.write_active_session_id(root, "conv_deadline")
                bridge.build_hook_settings(root, ap_server_url=url)
                entry = hook.main
            else:
                root = tmp_path / "kimi"
                root.mkdir()
                kimi_bridge.write_hook_config(
                    root, server_url=url, session_id="conv_deadline", headers={}
                )
                entry = kimi_hook.main
            monkeypatch.setattr(
                sys,
                "stdin",
                io.StringIO(
                    json.dumps(
                        {
                            "hook_event_name": "PreToolUse",
                            "tool_name": "Read",
                            "tool_input": {},
                        }
                    )
                ),
            )
            assert (
                await asyncio.to_thread(entry, ["evaluate-policy", "--bridge-dir", str(root)]) == 0
            )
            if fault == "refresh_lock":
                assert time.monotonic() - started < 0.8, (
                    "credential refresh missed the hook deadline"
                )
            output = json.loads(capsys.readouterr().out)
        decision = output["hookSpecificOutput"]
        assert decision["permissionDecision"] == ("deny" if kind == "kimi" else "ask")
        assert "server decision" not in decision["permissionDecisionReason"]
        if fault == "held_504":
            assert now <= 540.0
        elif fault != "refresh_lock":
            assert time.monotonic() - started < (0.8 if fault == "trickle" else 1.5)
            assert await asyncio.to_thread(disconnected.wait, 1.0), "the held HTTP call leaked"
        assert len({body["_omnigent_elicitation_id"] for body in bodies}) == 1
    finally:
        release_lock.set()
        if lock_thread is not None:
            lock_thread.join(timeout=2.0)
        server.shutdown()
        server.server_close()
