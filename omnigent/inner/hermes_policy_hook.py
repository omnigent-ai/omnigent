"""Hermes ``pre_tool_call`` shell hook for Omnigent policy enforcement.

Registered as a ``pre_tool_call`` hook in the per-session
``HERMES_HOME/config.yaml`` written by :func:`_populate_hermes_home`
in :mod:`hermes_executor`.

Hermes pipes a JSON payload to stdin before each tool execution:

.. code-block:: json

    {
        "hook_event_name": "pre_tool_call",
        "tool_name": "terminal",
        "tool_input": {"command": "rm -rf /"},
        "session_id": "...",
        "cwd": "..."
    }

The hook evaluates ``PHASE_TOOL_CALL`` policy via the Omnigent server.
To block, it writes to stdout::

    {"decision": "block", "reason": "..."}

Empty JSON or ``{}`` means allow.

Environment variables (set by the wrapper shell script):

    _OMNIGENT_SERVER_URL  : Base URL of the Omnigent server
                            (e.g. ``http://127.0.0.1:6767``).
    _OMNIGENT_SESSION_ID  : Session / conversation ID for policy
                            evaluation.
"""

from __future__ import annotations

import json
import os
import sys


def main() -> None:
    server_url = os.environ.get("_OMNIGENT_SERVER_URL", "")
    session_id = os.environ.get("_OMNIGENT_SESSION_ID", "")

    if not server_url or not session_id:
        # No server wired -- fail open (allow).
        json.dump({}, sys.stdout)
        return

    try:
        payload = json.load(sys.stdin)
    except (json.JSONDecodeError, EOFError, ValueError):
        json.dump({}, sys.stdout)
        return

    tool_name = payload.get("tool_name") or "unknown"
    tool_input = payload.get("tool_input") or {}

    # Omnigent relay tools are already gated when the relay dispatches them back
    # through the server's tool path; gating them here too parks a duplicate approval
    # card whose long-poll hangs. Hermes' own tools lack the prefix and stay gated.
    if tool_name.startswith(("mcp_omnigent_", "mcp__omnigent__")):
        json.dump({}, sys.stdout)
        return

    try:
        from omnigent.native.native_policy_hook import (
            _RELAY_TOKEN_ENV,
            _RELAY_URL_ENV,
            decode_json_object_arguments,
            policy_hook_reauth,
            policy_hook_request_headers,
            post_evaluate_with_retry,
            relay_policy_evaluate_url,
        )

        # Build the evaluation request matching the server's EvaluationRequest
        # schema; a JSON-object argument string is sent decoded.
        arguments = decode_json_object_arguments(tool_input)
        eval_body: dict[str, object] = {
            "event": {
                "type": "PHASE_TOOL_CALL",
                "target": "",
                "data": {
                    "name": tool_name,
                    "arguments": arguments if isinstance(arguments, dict) else {},
                },
                "context": {},
            },
        }

        relay_url = os.environ.get(_RELAY_URL_ENV, "")
        relay_token = os.environ.get(_RELAY_TOKEN_ENV, "")
        if relay_url and relay_token:
            url = relay_policy_evaluate_url(relay_url)
            headers: dict[str, str] = {
                "Content-Type": "application/json",
                "Authorization": f"Bearer {relay_token}",
            }
            reauth = None
        else:
            url = f"{server_url.rstrip('/')}/v1/sessions/{session_id}/policies/evaluate"
            headers = policy_hook_request_headers()
            reauth = policy_hook_reauth(server_url, headers)

        resp, api_error = post_evaluate_with_retry(
            url=url,
            headers=headers,
            eval_request=eval_body,
            read_timeout=86400.0,
            hook_label="hermes pre_tool_call",
            reauth=reauth,
        )
    except Exception as exc:  # noqa: BLE001
        # The session is governed, so a call the hook could not evaluate is blocked.
        json.dump(
            {"decision": "block", "reason": f"Policy evaluation failed: {type(exc).__name__}"},
            sys.stdout,
        )
        return

    if resp is None:
        detail = api_error or (reauth.failure_reason if reauth else None)
        json.dump(
            {
                "decision": "block",
                "reason": (
                    f"Policy evaluation unavailable: {detail}"
                    if detail
                    else "Policy evaluation unavailable"
                ),
            },
            sys.stdout,
        )
        return

    try:
        result = resp.json()
    except Exception:  # noqa: BLE001
        json.dump(
            {"decision": "block", "reason": "Malformed policy response"},
            sys.stdout,
        )
        return

    action = result.get("result", "POLICY_ACTION_ALLOW")
    reason = result.get("reason", "")

    if action == "POLICY_ACTION_DENY":
        out: dict[str, str] = {"decision": "block"}
        if reason:
            out["reason"] = f"Tool '{tool_name}' denied by Omnigent policy: {reason}"
        else:
            out["reason"] = f"Tool '{tool_name}' denied by Omnigent policy"
        json.dump(out, sys.stdout)
    elif action == "POLICY_ACTION_ASK":
        # The server resolves ASK by parking the HTTP request until the
        # human decides via the web-UI approval card and returning a hard
        # ALLOW/DENY.  Receiving ASK here means the gate was not held
        # — fail closed rather than granting unreviewed permission.
        out = {"decision": "block"}
        if reason:
            out["reason"] = f"Tool '{tool_name}' requires approval: {reason}"
        else:
            out["reason"] = f"Tool '{tool_name}' requires approval"
        json.dump(out, sys.stdout)
    else:
        # ALLOW or UNSPECIFIED — empty JSON means no objection.
        json.dump({}, sys.stdout)


if __name__ == "__main__":
    main()
