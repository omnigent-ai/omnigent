"""Shared conversion between native-harness hooks and Omnigent policy events.

Both Claude Code and Codex expose a command-hook system whose
``PreToolUse`` / ``PostToolUse`` payloads use the same field names
(``hook_event_name``, ``tool_name``, ``tool_input``, ``tool_response``)
and whose ``UserPromptSubmit`` payload carries the user prompt under
``prompt``. This module owns the harness-neutral translation between
that hook shape and the server's proto-compatible ``EvaluationRequest``
/ ``EvaluationResponse`` schema served by
``POST /v1/sessions/{id}/policies/evaluate``, so the per-harness hook
entrypoints (:mod:`omnigent.harnesses.claude_native.hook`,
:mod:`omnigent.harnesses.codex_native.hook`) share one implementation.

The output contract differs by hook event: ``PreToolUse`` enforces via
``hookSpecificOutput.permissionDecision``, while ``UserPromptSubmit``
enforces via the top-level ``decision`` / ``reason`` fields (both
harnesses parse ``decision: "block"`` to drop the prompt before the
model sees it).
"""

from __future__ import annotations

import ipaddress
import json
import math
import os
import secrets
import shlex
import sys
import threading
import time
from collections.abc import Callable, Mapping
from concurrent.futures import Future
from functools import partial
from typing import Literal, NotRequired, TypedDict
from urllib.parse import urlsplit

import anyio
import httpx

from omnigent.util.http_retry import bounded_retry_after_seconds
from omnigent.util.json_serialization import json_value_transport_safe

# How long to keep retrying transient 429 / 499 / 5xx / connect errors on the
# policy evaluate POST before asking a person or blocking the request.
# A gateway-severed held poll resets this continuous-outage budget; see
# :func:`post_evaluate_with_retry`.
_EVALUATE_POLICY_RETRY_BUDGET_S = 180.0
_EVALUATE_POLICY_RETRY_INITIAL_BACKOFF_S = 1.0
_EVALUATE_POLICY_RETRY_MAX_BACKOFF_S = 10.0
_EVALUATE_POLICY_MAX_RETRY_AFTER_S = 10.0
# Fast connect budget so an unreachable server fails into the retry
# loop quickly rather than blocking on the day-long read timeout.
_EVALUATE_POLICY_CONNECT_TIMEOUT_S = 5.0
# A 5xx or torn connection that arrives only after the POST was held at
# least this long is a gateway severing a parked ASK long-poll (the
# Databricks front door caps any request at 300s and answers 504), not a
# sick server: it re-POSTs the same id at once and spends no budget.
# Mirrors the PermissionRequest hook's held-poll floor.
_EVALUATE_POLICY_HELD_POLL_FLOOR_S = 10.0
# Transport errors that mean an established connection was torn down
# mid-poll. A timeout is deliberately absent: a ReadTimeout fires only
# after the server held the poll for the whole read budget.
_HELD_POLL_SEVER_ERRORS = (httpx.RemoteProtocolError, httpx.ReadError)
# A restart or network interruption can tear down an established connection.
_UNREACHABLE_OR_TORN_ERRORS = (
    httpx.ConnectError,
    httpx.ConnectTimeout,
    # ProxyError is a failed proxy handshake; no origin request has been sent.
    httpx.ProxyError,
    httpx.ReadError,
    httpx.WriteError,
    httpx.RemoteProtocolError,
)

# Hook event names that gate tool execution and therefore carry policy
# meaning. ``PreToolUse`` fires before the tool runs (can block);
# ``PostToolUse`` fires after (observational — can only warn).
_PRE_TOOL_USE = "PreToolUse"
_POST_TOOL_USE = "PostToolUse"
# Claude Code fires this instead of ``PostToolUse`` when the tool fails
# (e.g. Bash exiting non-zero).
_POST_TOOL_USE_FAILURE = "PostToolUseFailure"
# A harness adapter sets this on a ``PostToolUse`` payload when its harness
# reported that the call failed, since its own field names differ.
TOOL_FAILED_PAYLOAD_KEY = "omnigent_tool_failed"
# ``UserPromptSubmit`` fires when a new user prompt reaches the harness —
# for native sessions this is the request-phase gate (the server-level
# ``_evaluate_input_policy`` is bypassed for native message events, so
# this hook is the sole REQUEST gate and covers both web-UI-injected and
# direct-terminal prompts). It can block the prompt before the model runs.
_USER_PROMPT_SUBMIT = "UserPromptSubmit"

# Reason surfaced when a tool call is denied because its policy verdict
# could not be obtained (server unreachable / non-2xx / empty or malformed
# body). Mirrors the runner-side fail-closed default in
# ``omnigent.runner.policy_proxy._evaluate_policy_via_omnigent``.
_EVAL_UNAVAILABLE_REASON = (
    "Omnigent policy evaluation unavailable (could not reach or authenticate to the "
    "Omnigent server); failing closed for this tool call."
)
_EVAL_UNAVAILABLE_REQUEST_REASON = (
    "Omnigent policy evaluation unavailable (could not reach or authenticate to the "
    "Omnigent server); failing closed for this request."
)


# Env var carrying the one-shot auth + workspace-routing headers from the
# executor (which writes the hook wrapper) to the hook subprocess. The hook
# is import-free of the runner, so the headers are passed in rather than
# resolved in-process — the same reason ``ap_auth_headers`` is baked for the
# claude/codex/kimi hooks.
_AUTH_HEADERS_ENV = "_OMNIGENT_AUTH_HEADERS"

# Relay env vars for harnesses that deliver auth via env (hermes, cursor).
_RELAY_URL_ENV = "_OMNIGENT_RELAY_URL"
_RELAY_TOKEN_ENV = "_OMNIGENT_RELAY_TOKEN"

_TOOL_RELAY_FILE = "tool_relay.json"


class _EvaluationEvent(TypedDict):
    type: str
    target: str
    data: dict[str, object]
    context: dict[str, object]
    request_data: NotRequired[dict[str, object]]


class PolicyHookEvaluationRequest(TypedDict):
    event: _EvaluationEvent


def read_relay_policy_config(
    bridge_dir: os.PathLike[str],
) -> tuple[str, str, str] | None:
    """Return ``(relay_url, relay_token, session_id)`` from ``tool_relay.json``.

    Returns ``None`` when the relay file is absent or incomplete so callers
    can fall back to the direct-server path.
    """
    from pathlib import Path

    path = Path(bridge_dir) / _TOOL_RELAY_FILE
    try:
        data = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, json.JSONDecodeError):
        return None
    url = data.get("url")
    token = data.get("token")
    sid = data.get("session_id")
    if not isinstance(url, str) or not isinstance(token, str) or not isinstance(sid, str):
        return None
    return url, token, sid


def relay_policy_evaluate_url(relay_url: str) -> str:
    """Return the relay's ``/policies/evaluate`` endpoint URL."""
    return f"{relay_url.rstrip('/')}/policies/evaluate"


def policy_hook_request_headers() -> dict[str, str]:
    """Build the headers for a policy-hook subprocess's POST to the server.

    Always carries ``Content-Type``, and merges the one-shot auth +
    workspace-routing headers the executor baked into :data:`_AUTH_HEADERS_ENV`
    at launch (see :func:`policy_hook_wrapper_script`). Without them the POST
    is unauthenticated and unrouted — it 401s on an authenticated server and
    misroutes to the account on a unified-account workspace. Missing or
    malformed env → just ``Content-Type`` (a local unauthenticated server
    needs no auth).

    :returns: Request headers for ``post_evaluate_with_retry``.
    """
    headers = {"Content-Type": "application/json"}
    raw = os.environ.get(_AUTH_HEADERS_ENV, "")
    if raw:
        try:
            extra = json.loads(raw)
        except (json.JSONDecodeError, ValueError):
            extra = None
        if isinstance(extra, dict):
            headers.update({str(k): str(v) for k, v in extra.items()})
    return headers


def policy_hook_wrapper_script(server_url: str, session_id: str, hook_script_path: str) -> str:
    """Build the ``/bin/sh`` wrapper a native policy hook is launched as.

    Resolves a one-shot Omnigent-server token and bakes the auth +
    workspace-routing headers (via
    :func:`omnigent.cli_auth.databricks_request_headers`) into
    :data:`_AUTH_HEADERS_ENV`, so the hook's POST authenticates and routes to
    the workspace. The token is a secret, so callers MUST write the returned
    wrapper ``0o700`` (owner-only) — it is never world-readable.

    :param server_url: Omnigent server base URL the hook posts to.
    :param session_id: Session / conversation id for policy evaluation.
    :param hook_script_path: Absolute path to the hook's Python entrypoint.
    :returns: Shell-script text for the wrapper (write it ``0o700``).
    """
    from omnigent.cli_auth import databricks_request_headers
    from omnigent.runner._entry import _make_auth_token_factory

    factory = _make_auth_token_factory(server_url=server_url)
    token = factory() if factory is not None else None
    auth_headers = databricks_request_headers(server_url, bearer_token=token)
    return (
        "#!/bin/sh\n"
        f"export _OMNIGENT_SERVER_URL={shlex.quote(server_url)}\n"
        f"export _OMNIGENT_SESSION_ID={shlex.quote(session_id)}\n"
        f"export {_AUTH_HEADERS_ENV}={shlex.quote(json.dumps(auth_headers))}\n"
        f"exec {shlex.quote(sys.executable)} {shlex.quote(hook_script_path)}\n"
    )


class PolicyHookReauth:
    """Callable that re-mints the Omnigent bearer for a policy hook subprocess.

    The baked one-shot token dies with the ~1h Databricks OAuth lifetime; on a
    lapsed-token signal (401 or Apps ``302→/oidc/``) ``post_evaluate_with_retry``
    calls this once to mint a fresh bearer through the same factory the
    refresh-capable runtime auth uses, keeping the other headers (e.g.
    ``X-Databricks-Org-Id``) so routing survives.

    The ``failure_reason`` attribute is set to a short diagnostic string when
    the re-mint fails so callers can surface it in the fail-closed message shown
    to the user — stderr from hook subprocesses is discarded by the harness, so
    this is the only channel that reaches the UI.
    """

    failure_reason: str | None

    def __init__(self, server_url: str, headers: dict[str, str]) -> None:
        self._server_url = server_url
        self._headers = headers
        self.failure_reason = None

    def __call__(self, *, absolute_deadline: float | None = None) -> dict[str, str] | None:
        # Lazy import: paid only on the rare re-auth path, off the hot path.
        try:
            from omnigent.runner._entry import _make_auth_token_factory
        except Exception as exc:  # noqa: BLE001 — best-effort; fail closed if unavailable
            self.failure_reason = f"auth factory unavailable: {exc}"
            return None
        if absolute_deadline is None:
            factory = _make_auth_token_factory(self._server_url)
        else:
            factory = _make_auth_token_factory(
                self._server_url, credential_deadline=absolute_deadline
            )
        if factory is None:
            self.failure_reason = (
                "no credential resolved "
                f"(no stored token and no Databricks SDK auth for {self._server_url!r})"
            )
            return None
        try:
            token = factory()
        except Exception as exc:  # noqa: BLE001 — transient mint failure; fail closed
            self.failure_reason = f"token mint failed: {exc}"
            return None
        if not token:
            self.failure_reason = "auth factory returned empty token"
            return None
        self.failure_reason = None
        return {**self._headers, "Authorization": f"Bearer {token}"}


def policy_hook_reauth(server_url: str, headers: dict[str, str]) -> PolicyHookReauth:
    """Build a :class:`PolicyHookReauth` callable for *server_url*.

    :param server_url: Omnigent server base URL the hook POSTs to.
    :param headers: Current (lapsed) headers; the fresh bearer is merged over
        a copy so routing headers survive.
    :returns: A :class:`PolicyHookReauth` instance. Call it to attempt a
        re-mint; check ``.failure_reason`` afterwards when it returns ``None``.
    """
    return PolicyHookReauth(server_url, headers)


def _is_login_redirect_or_unauthorized(response: httpx.Response) -> bool:
    """
    Return ``True`` when a response means "the bearer is no good — re-auth".

    Mirrors :func:`omnigent.runner._entry._is_login_redirect_or_unauthorized`,
    duplicated here so the dependency-light hook need not import the runner
    package. The Databricks Apps front door bounces an *expired* bearer with a
    ``302`` to the OAuth login flow (``/oidc/`` or ``/.auth/``) — **not** a
    ``401`` — so a hook that only treats ``401`` as auth failure silently fails
    closed once the one-shot ``ap_auth_headers`` token (snapshotted at launch by
    ``build_hook_settings``) lapses with the ~1h Databricks OAuth lifetime.
    Treat the 401, 403 "Invalid Token", and the OAuth-login redirect as
    re-auth signals.

    Unrelated 3xx (an application-level redirect to another resource) return
    ``False`` so the caller does not waste a token round-trip on every redirect.

    Note: Databricks Apps returns 403 (not 401) with body "Invalid Token"
    when a bearer has expired, in addition to the 302→``/oidc/`` bounce. A
    caller that only watches for 401 and the redirect silently fails closed
    on sessions older than ~1h.

    :param response: The hook's POST response to classify.
    :returns: ``True`` when the caller should re-mint a token and retry.
    """
    if response.status_code in (401, 403):
        return True
    if not response.is_redirect:
        return False
    location = response.headers.get("location", "")
    return "/oidc/" in location or "/.auth/" in location


# Deeper argument objects stay strings: httpx's JSON encoder can exhaust the stack on them.
_MAX_ARGUMENT_NESTING_DEPTH = 128


def _json_nesting_depth(value: object) -> int:
    """Count the container levels in a decoded JSON value, walking iteratively."""
    deepest = 0
    pending: list[tuple[object, int]] = [(value, 0)]
    while pending:
        node, depth = pending.pop()
        if isinstance(node, dict):
            children: list[object] = list(node.values())
        elif isinstance(node, list):
            children = node
        else:
            continue
        deepest = max(deepest, depth + 1)
        pending.extend((child, depth + 1) for child in children)
    return deepest


def decode_json_object_arguments(arguments: object) -> object:
    """
    Decode a JSON-object argument string; return anything else unchanged.

    Producers call this before posting a ``PHASE_TOOL_CALL`` so structured
    arguments travel as a dict in the body the server parses once. Free-form
    text (e.g. Codex's patch text), invalid or deeply nested JSON, and objects
    nested past :data:`_MAX_ARGUMENT_NESTING_DEPTH` stay strings.

    :param arguments: A tool call's ``arguments``, e.g. ``'{"command": "ls"}'``.
    :returns: The decoded dict, or ``arguments`` itself.
    """
    if not isinstance(arguments, str):
        return arguments
    try:
        decoded = json.loads(arguments)
    except (ValueError, RecursionError):
        return arguments
    if not isinstance(decoded, dict) or _json_nesting_depth(decoded) > _MAX_ARGUMENT_NESTING_DEPTH:
        return arguments
    return decoded


def hook_payload_to_evaluation_request(
    hook_event: str,
    payload: dict[str, object],
) -> PolicyHookEvaluationRequest | None:
    """
    Convert a native-harness tool-hook payload into a proto ``EvaluationRequest``.

    Maps ``PreToolUse`` to a ``PHASE_TOOL_CALL`` event, ``PostToolUse``
    and ``PostToolUseFailure`` to a ``PHASE_TOOL_RESULT`` event, and
    ``UserPromptSubmit`` to a ``PHASE_REQUEST`` event (the prompt text
    from the payload's ``prompt`` field becomes the request content). A
    failure's ``error`` text becomes the result ``{"error": ...}``, and
    the event data gets ``"is_error": True``, as does a ``PostToolUse``
    whose payload has :data:`TOOL_FAILED_PAYLOAD_KEY` set to ``True``.
    Result policies such as ``detect_thrashing`` then count the failure
    without parsing its text.
    Omnigent MCP tools (``mcp__omnigent__*``) are skipped because they
    are already policy-checked by the relay path (``ProxyMcpManager`` →
    Omnigent ``/mcp`` endpoint → ``_evaluate_tool_call_policy``);
    evaluating them here would double-count. Connector-native MCP tools
    (for example ``mcp__github__*``) still need this pre-call gate.

    :param hook_event: Hook event name from the payload's
        ``hook_event_name`` field, e.g. ``"PreToolUse"``,
        ``"PostToolUse"``, or ``"UserPromptSubmit"``.
    :param payload: Raw hook JSON from the harness, e.g.
        ``{"hook_event_name": "PreToolUse", "tool_name": "Bash",
        "tool_input": {"command": "rm -rf /"}}``.
    :returns: An ``EvaluationRequest`` dict suitable for POSTing to
        ``/policies/evaluate``, or ``None`` when the event is not
        policy-relevant (unknown event, an ``mcp__omnigent__*`` tool, or a
        failure the user caused by interrupting the tool).
    """
    if hook_event == _USER_PROMPT_SUBMIT:
        # Request-phase gate for native sessions. The server reads REQUEST
        # content from ``data.text`` (see ``_build_evaluation_context``).
        prompt = payload.get("prompt", "")
        return {
            "event": {
                "type": "PHASE_REQUEST",
                "target": "",
                "data": {
                    "text": prompt if isinstance(prompt, str) else json.dumps(prompt),
                },
                "context": {},
            },
        }
    tool_name = payload.get("tool_name", "")
    # Omnigent MCP tools are already policy-checked by the relay path
    # (ProxyMcpManager → Omnigent /mcp endpoint → _evaluate_tool_call_policy).
    # Skip only those here to avoid double evaluation; connector-native MCP
    # tools such as mcp__github__* must still go through this hook.
    if isinstance(tool_name, str) and tool_name.startswith("mcp__omnigent__"):
        return None
    tool_input = payload.get("tool_input") or {}
    if hook_event == _PRE_TOOL_USE:
        data: dict[str, object] = {
            "name": tool_name,
            "arguments": decode_json_object_arguments(tool_input),
        }
        # Codex's apply_patch names files by absolute path; the hook's cwd places them.
        cwd = payload.get("cwd")
        if isinstance(cwd, str):
            data["cwd"] = cwd
        return {
            "event": {
                "type": "PHASE_TOOL_CALL",
                "target": "",
                "data": data,
                "context": {},
            },
        }
    if hook_event == _POST_TOOL_USE_FAILURE and payload.get("is_interrupt") is True:
        # A user cancelling the tool is not a tool error.
        return None
    if hook_event in (_POST_TOOL_USE, _POST_TOOL_USE_FAILURE):
        if hook_event == _POST_TOOL_USE_FAILURE:
            tool_output: object = {"error": payload.get("error", "")}
            tool_failed = True
        else:
            tool_output = payload.get("tool_response", payload.get("tool_output", ""))
            tool_failed = payload.get(TOOL_FAILED_PAYLOAD_KEY) is True
        result_data: dict[str, object] = {"result": tool_output}
        if tool_failed:
            result_data["is_error"] = True
        return {
            "event": {
                "type": "PHASE_TOOL_RESULT",
                "target": "",
                "data": result_data,
                "context": {},
                "request_data": {
                    "name": tool_name,
                    "arguments": tool_input,
                },
            },
        }
    return None


def evaluation_response_to_hook_output(
    hook_event: str,
    eval_response: dict[str, object],
) -> dict[str, object] | None:
    """
    Convert an ``EvaluationResponse`` into native-harness hook output JSON.

    For ``PreToolUse`` the policy layer only *enforces* — it emits a
    ``hookSpecificOutput.permissionDecision`` solely for verdicts that
    constrain the tool: ``POLICY_ACTION_DENY`` → ``"deny"`` (with
    ``permissionDecisionReason``). ``POLICY_ACTION_ASK`` is resolved
    server-side now (URL-based elicitation: ``POST /policies/evaluate``
    holds the gate and returns a hard ALLOW/DENY), so the hook should
    never see ASK; if it does, it fails closed with ``"deny"`` rather
    than the old ``"defer"`` — ``defer`` handed control back to the
    harness's ``permission_mode``, which ``acceptEdits`` /
    ``bypassPermissions`` would auto-approve, bypassing the human.
    ``POLICY_ACTION_ALLOW`` — which is the engine's default verdict when
    no policy matches a tool call, not just an explicit author allow —
    returns ``None`` ("no opinion") so the harness's *own* permission
    system still runs. Emitting ``"allow"`` here would auto-approve the
    tool and suppress the harness's native permission prompt (and, for
    Claude Code, the ``PermissionRequest`` hook that routes that prompt
    to the web UI), collapsing two independent gates — the deployment's
    policy gate and the user's own consent gate — into one. The policy
    layer may block (DENY) or demand approval (ASK); it must not silence
    the user's consent. For ``PostToolUse`` and ``PostToolUseFailure``
    a ``DENY`` is surfaced as ``additionalContext`` because the tool
    result is already committed — these hooks cannot block.

    For ``UserPromptSubmit`` the output uses the top-level ``decision`` /
    ``reason`` contract (not ``permissionDecision``): ``DENY`` → ``{"decision":
    "block", "reason": ...}``, which drops the prompt before the model sees
    it. ASK is resolved server-side (``_hold_native_ask_gate`` collapses it
    to a hard ALLOW/DENY before the response reaches the hook), so the hook
    should never see ASK; if it somehow does, it fails closed by blocking.
    ALLOW (and the engine's no-match default) returns ``None`` so the prompt
    proceeds. Unlike ``PreToolUse``, there is no separate user-consent gate
    on a prompt, so ALLOW need not preserve one.

    Both Claude Code and Codex consume these exact output shapes, so the
    ``hookEventName`` echoed back is the harness-supplied ``hook_event``.

    :param hook_event: Hook event name, e.g. ``"PreToolUse"``,
        ``"PostToolUse"``, or ``"UserPromptSubmit"``.
    :param eval_response: Parsed ``EvaluationResponse`` from AP, e.g.
        ``{"result": "POLICY_ACTION_DENY", "reason": "blocked by policy"}``.
    :returns: Hook output dict for the harness to read on stdout, or
        ``None`` when there is no verdict to express (allow with no
        rewrite on PostToolUse, or an unknown action).
    """
    action = eval_response.get("result", "POLICY_ACTION_UNSPECIFIED")
    reason = eval_response.get("reason")

    if hook_event == _USER_PROMPT_SUBMIT:
        # DENY blocks the prompt; a stray ASK fails closed (also block) since
        # ASK is meant to be resolved server-side before reaching the hook.
        # ALLOW / no-match → None so the prompt proceeds. A non-empty reason
        # is required for the block to take effect (both harnesses drop a
        # block with an empty reason), so default one in.
        if action in ("POLICY_ACTION_DENY", "POLICY_ACTION_ASK"):
            return {
                "decision": "block",
                "reason": reason or "Denied by policy",
            }
        return None

    if hook_event == _PRE_TOOL_USE:
        # ALLOW (the engine default when no policy matches) is omitted → None,
        # so the harness's own permission prompt still fires; see docstring.
        decision_map = {
            "POLICY_ACTION_DENY": "deny",
            # ASK is resolved server-side now (URL-based elicitation:
            # POST /policies/evaluate holds the gate and returns a hard
            # ALLOW/DENY), so the hook should never see ASK here. If it
            # somehow does, fail closed with ``deny`` rather than the old
            # ``defer`` — ``defer`` returns control to the harness's
            # permission_mode, which acceptEdits / bypassPermissions would
            # auto-approve, re-opening the very bypass this closes.
            "POLICY_ACTION_ASK": "deny",
        }
        decision = decision_map.get(str(action))
        if decision is None:
            return None
        output: dict[str, object] = {
            "hookEventName": _PRE_TOOL_USE,
            "permissionDecision": decision,
        }
        if decision == "deny" and reason:
            output["permissionDecisionReason"] = reason
        return {"hookSpecificOutput": output}

    if hook_event in (_POST_TOOL_USE, _POST_TOOL_USE_FAILURE):
        if action == "POLICY_ACTION_DENY" and reason:
            return {
                "hookSpecificOutput": {
                    "hookEventName": hook_event,
                    "additionalContext": f"[Policy violation] {reason}",
                },
            }
        return None

    return None


def fail_closed_hook_output(
    hook_event: str, detail: str | None = None
) -> dict[str, object] | None:
    """
    Build the fail-closed hook output for an unobtainable policy verdict.

    Called by the per-harness hooks when the ``/policies/evaluate``
    round-trip cannot produce a usable verdict for an *already-governed*
    session — the server is unreachable, returns a non-2xx status, or
    returns an empty / malformed body. Without this the hooks emitted "no
    opinion" on those paths, silently letting the gated tool run: for
    native harnesses this hook is the sole enforcement point (it gates
    Bash / Write / Edit / the native Skill tool / connector-native
    ``mcp__*`` tools), so a transient outage disabled all DENY/ASK
    enforcement.

    The default is phase-aware, matching
    :data:`omnigent.policies.types.FAIL_CLOSED_PHASES` (the runner-side
    precedent from PR #163) — but expressed in hook-event terms so the
    lightweight hook subprocess need not import the policy package:

    - ``PreToolUse`` (``PHASE_TOOL_CALL``) fails CLOSED → ``deny``. This is
      the authoritative pre-execution gate; an unevaluable policy must not
      let the call through.
    - ``UserPromptSubmit`` (``PHASE_REQUEST``) fails CLOSED →
      ``{"decision": "block", ...}``. This is the sole pre-turn enforcement
      point for native sessions; a server hiccup must not let an over-budget
      or otherwise-blocked request proceed.
    - ``PostToolUse`` / ``PostToolUseFailure`` (``PHASE_TOOL_RESULT``) fail
      OPEN → ``None``. By the result phase the tool has already executed, so
      denying would only block an already-incurred side effect.

    :param hook_event: Hook event name, e.g. ``"PreToolUse"``.
    :param detail: Optional short diagnostic string appended to the reason
        shown in the UI, e.g. a reauth failure message from
        :attr:`PolicyHookReauth.failure_reason`. Omit when no detail is
        available.
    :returns: A ``permissionDecision: "deny"`` hook output for
        ``PreToolUse``; a ``decision: "block"`` output for
        ``UserPromptSubmit``; ``None`` for every other event (fail open).
    """
    tool_reason = (
        f"{_EVAL_UNAVAILABLE_REASON} Detail: {detail}" if detail else _EVAL_UNAVAILABLE_REASON
    )
    request_reason = (
        f"{_EVAL_UNAVAILABLE_REQUEST_REASON} Detail: {detail}"
        if detail
        else _EVAL_UNAVAILABLE_REQUEST_REASON
    )
    if hook_event == _PRE_TOOL_USE:
        return {
            "hookSpecificOutput": {
                "hookEventName": _PRE_TOOL_USE,
                "permissionDecision": "deny",
                "permissionDecisionReason": tool_reason,
            },
        }
    if hook_event == _USER_PROMPT_SUBMIT:
        return {
            "decision": "block",
            "reason": request_reason,
        }
    return None


_EVAL_UNAVAILABLE_ASK_REASON = (
    "Omnigent policy evaluation unavailable (could not reach or authenticate to the "
    "Omnigent server); please approve or deny this tool call manually."
)

# Controls the PreToolUse fallback when policy evaluation is unavailable.
POLICY_UNAVAILABLE_ACTION_ENV = "OMNIGENT_POLICY_UNAVAILABLE_ACTION"


def policy_unavailable_action() -> Literal["ask", "deny"]:
    """Return the configured ``PreToolUse`` fallback when policy evaluation is unavailable.

    Defaults to ``"ask"`` when :data:`POLICY_UNAVAILABLE_ACTION_ENV` is unset or
    empty. Returns ``"deny"`` when set to ``"deny"`` or any unrecognized non-empty
    value so a misconfigured override never weakens enforcement.

    Note: the host forwards this variable to spawned runners by default
    (it is on ``_RUNNER_ENV_ALLOWLIST`` in ``omnigent/host/connect.py``).
    """
    raw = os.environ.get(POLICY_UNAVAILABLE_ACTION_ENV, "").strip().lower()
    if raw in ("", "ask"):
        return "ask"
    return "deny"


def fail_ask_hook_output(hook_event: str, detail: str | None = None) -> dict[str, object] | None:
    """
    Build the unavailable-verdict hook output for interactive native harnesses.

    By default, for ``PreToolUse`` this returns ``permissionDecision: "ask"`` so
    the harness explicitly prompts the user for approval rather than blocking all
    tool calls during a transient outage. Unlike returning ``None`` (which fails
    open in ``bypassPermissions`` / ``acceptEdits`` modes), ``"ask"`` forces the
    approval dialog regardless of the current permission mode.

    When ``OMNIGENT_POLICY_UNAVAILABLE_ACTION=deny`` (or any unrecognized
    non-empty value, failing closed) is set in the environment, ``PreToolUse``
    delegates to :func:`fail_closed_hook_output` and returns
    ``permissionDecision: "deny"`` instead, suitable for unattended or
    strict-governance deployments where no human is monitoring the TUI.

    ``UserPromptSubmit`` still blocks (fail-closed) regardless of this setting
    because it is the sole pre-turn enforcement gate for native sessions; a
    server hiccup must not let an over-budget or otherwise-blocked request
    proceed silently.

    Use this for harnesses whose native TUI has an interactive approval UI
    (claude-native, codex-native). For headless harnesses where no approval
    UI is available, prefer :func:`fail_closed_hook_output`.

    :param hook_event: Hook event name, e.g. ``"PreToolUse"``.
    :param detail: Optional diagnostic string appended to the reason shown in
        the UI. Forwarded to :func:`fail_closed_hook_output` for non-PreToolUse
        events (or when fail-closed deny is configured).
    :returns: ``permissionDecision: "ask"`` (or ``"deny"`` when configured) for
        ``PreToolUse``; delegates to :func:`fail_closed_hook_output` for all
        other events.
    """
    if hook_event == _PRE_TOOL_USE:
        if policy_unavailable_action() == "deny":
            return fail_closed_hook_output(hook_event, detail)
        ask_reason = (
            f"{_EVAL_UNAVAILABLE_ASK_REASON} Detail: {detail}"
            if detail
            else _EVAL_UNAVAILABLE_ASK_REASON
        )
        return {
            "hookSpecificOutput": {
                "hookEventName": _PRE_TOOL_USE,
                "permissionDecision": "ask",
                "permissionDecisionReason": ask_reason,
            },
        }
    return fail_closed_hook_output(hook_event, detail)


def is_loopback_url(url: str) -> bool:
    """
    Report whether *url* addresses this machine's loopback interface.

    Mirrors :func:`omnigent_client._http.is_loopback_url`; duplicated here
    because importing the SDK package loads the server schemas and roughly
    triples this hook's startup on every tool call.

    :param url: Absolute URL to classify, e.g. ``"http://127.0.0.1:28700"``.
    :returns: ``True`` for ``localhost``, any ``.localhost`` name,
        ``127.0.0.0/8``, or ``::1``; ``False`` otherwise, including a URL
        with no host.
    """
    try:
        host = urlsplit(url).hostname
    except ValueError:
        # A malformed authority (e.g. an unterminated IPv6 bracket) is not loopback.
        return False
    if host is None:
        return False
    if host == "localhost" or host.endswith(".localhost"):
        return True
    try:
        return ipaddress.ip_address(host).is_loopback
    except ValueError:
        return False


POLICY_HOOK_DEADLINE_MARGIN_S = 60.0


def policy_hook_deadline(hook_timeout_s: float, started_at: float | str | None = None) -> float:
    """Return a monotonic deadline, preserving time already spent in a relay."""
    remaining = hook_timeout_s - POLICY_HOOK_DEADLINE_MARGIN_S
    if started_at is not None:
        try:
            elapsed = time.time() - float(started_at)
        except (TypeError, ValueError):
            return time.monotonic()
        if not math.isfinite(elapsed):
            return time.monotonic()
        remaining -= max(0.0, elapsed)
    return time.monotonic() + max(0.0, remaining)


def _post_evaluate_request(
    url: str,
    headers: dict[str, str],
    request_body: dict[str, object],
    timeout: httpx.Timeout,
    trust_env: bool,
    absolute_deadline: float | None,
) -> httpx.Response:
    """Close the request and its body stream when the harness deadline expires."""
    if absolute_deadline is None:
        with httpx.Client(headers=headers, timeout=timeout, trust_env=trust_env) as client:
            return client.post(url, json=request_body)

    async def post_before_deadline() -> httpx.Response:
        with anyio.fail_after(max(0.0, absolute_deadline - time.monotonic())):
            async with httpx.AsyncClient(
                headers=headers, timeout=timeout, trust_env=trust_env
            ) as client:
                return await client.post(url, json=request_body)

    return anyio.run(post_before_deadline)


def _reauth_before_deadline(
    reauth: Callable[[], dict[str, str] | None], absolute_deadline: float | None
) -> dict[str, str] | None:
    """Bound credential discovery and refresh without waiting for a blocked worker."""
    if absolute_deadline is None:
        return reauth()
    refresh = (
        partial(reauth, absolute_deadline=absolute_deadline)
        if isinstance(reauth, PolicyHookReauth)
        else reauth
    )

    if time.monotonic() >= absolute_deadline:
        raise TimeoutError("hook deadline exhausted")
    result: Future[dict[str, str] | None] = Future()

    def refresh_in_worker() -> None:
        try:
            result.set_result(refresh())
        except Exception as exc:  # noqa: BLE001 — propagate to the hook's fail-closed handling
            result.set_exception(exc)

    # A blocked credential provider must not keep the hook interpreter alive.
    threading.Thread(target=refresh_in_worker, name="policy-hook-reauth", daemon=True).start()
    return result.result(timeout=max(0.0, absolute_deadline - time.monotonic()))


# Prefix of the error returned when the request body cannot be encoded.
REQUEST_ENCODING_FAILED_ERROR = "policy request could not be encoded"


def evaluation_request_carries_tool_result(eval_request: object) -> bool:
    """
    Return whether *eval_request* evaluates a tool result.

    A tool result arrives after the tool ran, so a lone surrogate in it may be
    replaced to get the result evaluated. Every other phase decides whether
    something runs, so it is sent as it is or not at all.

    :param eval_request: ``EvaluationRequest`` JSON body,
        e.g. ``{"event": {"type": "PHASE_TOOL_RESULT", ...}}``.
    :returns: ``True`` when its event type is ``PHASE_TOOL_RESULT``.
    """
    if not isinstance(eval_request, Mapping):
        return False
    event = eval_request.get("event")
    return isinstance(event, Mapping) and event.get("type") == "PHASE_TOOL_RESULT"


def is_request_encoding_failure(api_error: str | None) -> bool:
    """Return True when ``post_evaluate_with_retry`` failed to encode the request body."""
    return api_error is not None and api_error.startswith(REQUEST_ENCODING_FAILED_ERROR)


def post_evaluate_with_retry(
    url: str,
    headers: dict[str, str],
    eval_request: Mapping[str, object],
    read_timeout: float,
    hook_label: str,
    reauth: Callable[[], dict[str, str] | None] | None = None,
    absolute_deadline: float | None = None,
) -> tuple[httpx.Response, None] | tuple[None, str]:
    """
    POST to the Omnigent policy evaluate endpoint, retrying on transient errors.

    Retries on explicit 429, 499 and 5xx HTTP responses and connection-level
    errors (:data:`_UNREACHABLE_OR_TORN_ERRORS`) within
    :data:`_EVALUATE_POLICY_RETRY_BUDGET_S`. Returns the successful response,
    or ``None`` if the budget is exhausted or a non-retryable error occurs.
    A ``Retry-After`` hint on a 429 or fast 5xx takes precedence over exponential
    backoff but is capped by :data:`_EVALUATE_POLICY_MAX_RETRY_AFTER_S`.

    A 5xx or torn connection that arrives only after the POST was held at
    least :data:`_EVALUATE_POLICY_HELD_POLL_FLOOR_S` is not a fault but a
    gateway severing a parked ASK long-poll (the Databricks front door caps
    any request at 300s and answers 504). It re-POSTs the same id immediately,
    inside the server's re-park grace, without spending the transient budget.
    A harness deadline, when supplied, still bounds the whole hook call.

    A stable ``_omnigent_elicitation_id`` is minted once and stamped on
    every attempt. When the server parks an ASK gate and the connection
    drops or rejects the request (429, 5xx, or :class:`httpx.ConnectError`),
    each retry re-POSTs the same id so the server re-attaches to the existing
    elicitation rather than minting a new one — mirroring the
    ``_post_hook_with_reattach``
    idiom used by the ``PermissionRequest`` hook. This prevents a
    second approval card from appearing when the first was already
    published before the error.

    A 499 is the server's retryable ``upstream_cancelled`` (a backing call
    cancelled mid-flight) and is handled like a 5xx. Other 4xx responses are
    final — a bad request won't succeed on retry. A
    :class:`httpx.ReadTimeout` is final too: it fires only after the server
    held the poll for the whole read budget, i.e. the ask itself timed out.
    The caller is responsible for fail-closed handling on ``None``.

    :param url: Absolute URL of the evaluate endpoint.
    :param headers: Auth headers for the Omnigent server.
    :param eval_request: ``EvaluationRequest`` JSON body to POST.
    :param read_timeout: Per-attempt read timeout in seconds. Should be
        large (e.g. one day) to accommodate long-polling ASK gates.
    :param hook_label: Diagnostic label used in stderr messages,
        e.g. ``"evaluate-policy hook"`` or ``"codex evaluate-policy hook"``.
    :param reauth: Optional callable that re-mints fresh auth headers when
        the server bounces the request to its OAuth login flow (the Apps
        front door 302→``/oidc/``) or returns ``401`` — i.e. the one-shot
        ``ap_auth_headers`` token lapsed. Called at most once; returning new
        headers triggers an immediate retry with them, mirroring the runner's
        refresh-capable :class:`~omnigent.runner._entry._RunnerDatabricksAuth`.
        ``None`` (the default) keeps the legacy behavior for callers that have
        no token source. Returning ``None`` from it falls through to the
        normal failure handling (the caller fails closed). A poll the server
        held past the floor re-arms the one-shot, so a wait longer than the
        token lifetime survives every lapse.
    :param absolute_deadline: Monotonic harness deadline, never reset by a healthy hold.
    :returns: ``(response, error)`` — on success, ``(response, None)``; on
        failure, ``(None, short_error_string)`` describing the last error so
        callers can surface it in the deny/block reason shown to the user.
    """
    # Mint one stable id for the whole retry sequence. Each retry re-sends
    # it so the server can re-park the SAME elicitation rather than opening
    # a second approval card. The ``elicit_evaluate_`` namespace is validated
    # server-side by ``_EVALUATE_HOOK_ELICITATION_ID_RE``.
    elicitation_id = f"elicit_evaluate_{secrets.token_hex(16)}"
    request_body: dict[str, object] = {**eval_request, "_omnigent_elicitation_id": elicitation_id}
    if evaluation_request_carries_tool_result(eval_request):
        try:
            # Once, not per attempt: a lone surrogate becomes U+FFFD so the result can be
            # sent. Other phases are sent unchanged, so one that cannot be encoded fails
            # below and the caller refuses it.
            request_body = json_value_transport_safe(request_body)
        except (RecursionError, TypeError, ValueError) as exc:
            return None, f"{REQUEST_ENCODING_FAILED_ERROR}: {type(exc).__name__}"
    deadline = time.monotonic() + _EVALUATE_POLICY_RETRY_BUDGET_S
    backoff_s = _EVALUATE_POLICY_RETRY_INITIAL_BACKOFF_S
    timeout = httpx.Timeout(read_timeout, connect=_EVALUATE_POLICY_CONNECT_TIMEOUT_S)
    reauthed = False
    last_error: str = "unknown error"
    # Loopback callbacks cannot traverse an environment-configured proxy.
    trust_env = not is_loopback_url(url)
    while True:
        if absolute_deadline is not None:
            remaining = absolute_deadline - time.monotonic()
            if remaining <= 0:
                return None, "hook deadline exhausted"
            # Reserve time for connect, pool and write as well as the held read.
            phase_budget = min(_EVALUATE_POLICY_CONNECT_TIMEOUT_S, remaining / 4)
            timeout = httpx.Timeout(
                min(read_timeout, remaining - 3 * phase_budget),
                connect=phase_budget,
                write=phase_budget,
                pool=phase_budget,
            )
        retry_delay_s = backoff_s
        attempt_started = time.monotonic()
        held_poll_severed = False
        try:
            try:
                resp = _post_evaluate_request(
                    url, headers, request_body, timeout, trust_env, absolute_deadline
                )
            except (RecursionError, TypeError, ValueError) as exc:
                # The body cannot be encoded; retrying the same request cannot succeed.
                return None, f"{REQUEST_ENCODING_FAILED_ERROR}: {type(exc).__name__}"
            if absolute_deadline is not None and time.monotonic() >= absolute_deadline:
                return None, "hook deadline exhausted"
            if reauth is not None and not reauthed and _is_login_redirect_or_unauthorized(resp):
                # The one-shot ``ap_auth_headers`` token lapsed (~1h
                # Databricks OAuth lifetime): the Apps front door bounces
                # an expired bearer with a 302→/oidc/ (or a 401). Re-mint
                # and retry once with the fresh token instead of failing
                # closed — exactly as ``_RunnerDatabricksAuth`` does for the
                # runner's own callbacks. Without this, every tool call on a
                # session older than the token lifetime fails CLOSED while
                # chat (refresh-capable) keeps working.
                refreshed = _reauth_before_deadline(reauth, absolute_deadline)
                if refreshed:
                    headers = refreshed
                    reauthed = True
                    print(
                        f"omnigent {hook_label}: Omnigent auth expired "
                        "(login redirect/401); re-minted token and retrying",
                        file=sys.stderr,
                    )
                    continue
            # A login redirect we could not re-mint through (no reauth,
            # already retried, or the factory returned nothing) must fail
            # closed with a clear reason. A 302→/oidc bounce is not a 4xx/5xx,
            # so leaning on raise_for_status() / downstream JSON parsing to
            # reject it is brittle across httpx versions and only surfaces a
            # cryptic "empty/malformed response".
            if resp.is_redirect:
                location = resp.headers.get("location", "")
                last_error = f"Omnigent auth expired: HTTP {resp.status_code} login redirect" + (
                    f" to {location}" if location else ""
                )
                print(
                    f"omnigent {hook_label}: {last_error}; failing closed",
                    file=sys.stderr,
                )
                return None, last_error
            resp.raise_for_status()
            return resp, None
        except TimeoutError:
            return None, "hook deadline exhausted"
        except httpx.HTTPStatusError as exc:
            status = exc.response.status_code
            body_preview = exc.response.text[:200] if exc.response.content else ""
            last_error = f"server returned {status}" + (
                f": {body_preview}" if body_preview else ""
            )
            held_s = time.monotonic() - attempt_started
            if status == 429 or (
                status >= 500
                and held_s < _EVALUATE_POLICY_HELD_POLL_FLOOR_S
                and "retry-after" in exc.response.headers
            ):
                # A refusal's Retry-After paces the retry, on a fast 503 as on a 429;
                # a severed held poll re-parks instead (below).
                retry_delay_s = bounded_retry_after_seconds(
                    exc.response,
                    fallback=backoff_s,
                    max_delay=_EVALUATE_POLICY_MAX_RETRY_AFTER_S,
                )
                if status != 429:
                    # On a 5xx the hint is a floor: a short one can't undercut the backoff.
                    retry_delay_s = max(retry_delay_s, backoff_s)
                print(
                    f"omnigent {hook_label}: Omnigent returned {status}; retrying",
                    file=sys.stderr,
                )
            elif status < 500 and status != 499:
                print(
                    f"omnigent {hook_label}: Omnigent returned {status}"
                    + (f": {body_preview}" if body_preview else ""),
                    file=sys.stderr,
                )
                return None, last_error
            else:
                held_poll_severed = held_s >= _EVALUATE_POLICY_HELD_POLL_FLOOR_S
                print(
                    f"omnigent {hook_label}: Omnigent returned {status}"
                    + (
                        " after a held poll (gateway sever); re-parking"
                        if held_poll_severed
                        else "; retrying"
                    ),
                    file=sys.stderr,
                )
        except (httpx.ConnectError, httpx.ConnectTimeout) as exc:
            last_error = f"connection error: {exc}"
            print(
                f"omnigent {hook_label}: Omnigent request failed; retrying: {exc}",
                file=sys.stderr,
            )
        except httpx.HTTPError as exc:
            last_error = f"request error: {exc}"
            # A held poll can be re-parked immediately; a fast drop spends the budget.
            held_poll_severed = (
                isinstance(exc, _HELD_POLL_SEVER_ERRORS)
                and time.monotonic() - attempt_started >= _EVALUATE_POLICY_HELD_POLL_FLOOR_S
            )
            if held_poll_severed:
                print(
                    f"omnigent {hook_label}: held poll severed by the gateway; re-parking: {exc}",
                    file=sys.stderr,
                )
            elif isinstance(exc, _UNREACHABLE_OR_TORN_ERRORS):
                print(
                    f"omnigent {hook_label}: Omnigent connection dropped; retrying: {exc}",
                    file=sys.stderr,
                )
            else:
                print(
                    f"omnigent {hook_label}: Omnigent request failed: {exc}",
                    file=sys.stderr,
                )
                return None, last_error
        if held_poll_severed:
            # The re-park mechanism working as intended, not a transient fault:
            # the budget and backoff are for fast failures, and the accepted
            # poll re-arms the one-shot re-mint for the next token lapse.
            deadline = time.monotonic() + _EVALUATE_POLICY_RETRY_BUDGET_S
            backoff_s = _EVALUATE_POLICY_RETRY_INITIAL_BACKOFF_S
            reauthed = False
            continue
        retry_by = min(deadline, absolute_deadline) if absolute_deadline is not None else deadline
        if time.monotonic() + retry_delay_s >= retry_by:
            print(
                f"omnigent {hook_label}: retry budget exhausted",
                file=sys.stderr,
            )
            return None, f"retry budget exhausted (last error: {last_error})"
        # Two-step backoff; not worth a retry library in this dependency-light hook.
        time.sleep(retry_delay_s)
        backoff_s = min(backoff_s * 2, _EVALUATE_POLICY_RETRY_MAX_BACKOFF_S)
