"""Claude Code hook recorder for the native Omnigent wrapper."""

from __future__ import annotations

import argparse
import atexit
import contextlib
import json
import math
import os
import secrets
import signal
import sys
import threading
import time
import types
from collections.abc import Callable, Mapping
from pathlib import Path
from typing import TYPE_CHECKING, NoReturn, TextIO

from omnigent.harnesses.claude_native.bridge import (
    _CLAUDE_POLICY_HOOK_TIMEOUT_S,
    BRIDGE_ID_LABEL_KEY,
    CLAUDE_FRAMEWORK_CONTEXT_FILE,
    CLAUDE_FRAMEWORK_CONTEXT_PROMPT_FILE,
    CLAUDE_INSTRUCTIONS_UPDATE_FILE,
    CLAUDE_STARTUP_CONTEXT_FILE,
    CLAUDE_STARTUP_INSTRUCTIONS_UPDATE_FILE,
    _offset_after_last_main_reply,
    approval_wait_marker_path,
    declined_project_mcp_warning,
    hold_approval_wait_marker,
    read_active_session_id,
    read_bridge_id,
    read_claude_session_id,
    read_claude_status_model,
    read_permission_hook_config,
    read_seen_claude_session_ids,
    record_hook_event,
    sandboxed_transcript_root,
    transcript_has_forked_from_marker,
    transcript_has_recent_local_command,
    url_component,
    write_active_session_id,
)
from omnigent.native.elicitation_reattach import (
    HELD_POLL_READ_TIMEOUT_S,
    PRE_RESOLVED_ELICITATION_TTL_S,
    RESOLVED_ELSEWHERE_HEADER,
)
from omnigent.util.json_serialization import json_value_is_unencodable

# The observer path (the default, most frequent invocation — Claude blocks
# on it per Stop/UserPromptSubmit/TaskCreated/...) must not pay the
# httpx/policy import cost; those are imported inside the subcommands and
# helpers that actually speak HTTP.
if TYPE_CHECKING:
    import httpx

# Client-side budget for the permission-request long-poll to AP. Held
# at one day so the hook subprocess waits ~indefinitely for a verdict
# from the web UI (or for Claude to close the connection when the user
# answers in the terminal). Kept in lockstep with the server-side
# ``_CLAUDE_NATIVE_PERMISSION_HOOK_TIMEOUT_S`` and Claude Code's own
# command-hook ``timeout`` so no single layer caps the wait early.
#
# Retries share this human-answer window, with backoff during outages.
_PERMISSION_TIMEOUT_S = 86400.0
# Every retry after a held-poll sever must land inside the server's
# re-park grace (proxies sever idle long-polls); only hard failures
# back off.
_PERMISSION_RETRY_INITIAL_BACKOFF_S = 1.0
_PERMISSION_RETRY_MAX_BACKOFF_S = 30.0
# Fail unreachable-server connects fast into the backoff loop instead
# of inheriting the day-long read budget.
_PERMISSION_CONNECT_TIMEOUT_S = 30.0
# Re-POST a silent held poll just past the gateway's 300s idle cut: after a
# host network outage the gateway's reply never arrives and the socket is dead.
_PERMISSION_POLL_READ_TIMEOUT_S = HELD_POLL_READ_TIMEOUT_S
# Claude starts its matching command-hook timeout before this process starts,
# so retrying stops early enough to still write a final decision.
_PERMISSION_DEADLINE_MARGIN_S = 60.0
# A question stops retrying a lost poll this long before the server drops an
# answer submitted meanwhile, leaving time for the last re-POST to claim it.
_QUESTION_ANSWER_WINDOW_MARGIN_S = 30.0
_TRAILING_RELAY_DETAIL = (
    "The policy relay serves a previous session and no direct policy route is configured."
)


def _env_float(name: str, default: float) -> float:
    """Read a float env override, ignoring a malformed value.

    A bad value logs and falls back to *default* rather than crashing the hook.

    :param name: Environment variable name.
    :param default: Value used when unset or unparseable.
    :returns: The parsed float, or *default*.
    """
    raw = os.environ.get(name)
    if raw is None:
        return default
    try:
        value = float(raw)
    except ValueError:
        value = math.nan
    # Reject non-finite too: ``float("inf"/"nan")`` parses without ValueError,
    # but an ``inf`` floor would classify every sever as a held poll (disabling
    # flap detection) and ``nan`` makes every ``held_s < floor`` comparison
    # False — both silent footguns, so treat them as malformed.
    if not math.isfinite(value):
        print(
            f"omnigent hook: ignoring non-finite {name}={raw!r}; using {default}",
            file=sys.stderr,
        )
        return default
    return value


def _never_connected_errors() -> tuple[type[Exception], ...]:
    """httpx errors meaning the request never reached a live server.

    No response was ever begun — unambiguous hard failures (the server is
    down / unreachable), not a held poll. Everything else under
    ``httpx.HTTPError`` that is not a 4xx/5xx status (RemoteProtocolError,
    ReadError, ReadTimeout, …) means the connection was established and
    then severed mid-poll. A function, not a module constant, so the
    hook's hot observer path never imports httpx.
    """
    import httpx

    return (httpx.ConnectError, httpx.ConnectTimeout, httpx.PoolTimeout, httpx.ProxyError)


# An established connection that drops in under this many seconds is treated as
# a flapping/crash-looping server (a hard failure), NOT a genuinely-parked poll
# a proxy severed. Comfortably below any real idle-proxy timeout (typically
# 30-60s+) but above an instant accept-then-reset crash drop, so it tells a
# legitimate long-poll sever from a tight establish-drop spin. Operators behind
# an unusually aggressive proxy/LB whose idle timeout is under 10s can lower
# this via OMNIGENT_HOOK_HELD_POLL_FLOOR_S so their legitimate slow-human severs
# reattach immediately instead of backing off; the default
# suits typical proxies. A positive floor keeps instant failures from spinning.
_PERMISSION_HELD_POLL_FLOOR_S = max(0.1, _env_float("OMNIGENT_HOOK_HELD_POLL_FLOOR_S", 10.0))
# Fail-fast budget for the synchronous ``/clear`` and ``/fork`` session
# rotations that run inside the SessionStart hook to gate Claude's
# welcome banner. Unlike the permission long-poll these are quick
# request/reply calls, so they must NOT inherit the day-long permission
# budget — an unresponsive Omnigent server would otherwise hang the banner.
# On timeout the rotation returns ``None`` and the background forwarder
# performs it from the recorded hook event instead.
_SESSION_ROTATION_TIMEOUT_S = 70.0
# Evaluate-policy hooks normally return immediately, but a TOOL_CALL
# ASK now parks server-side (URL-based elicitation) until a human
# resolves it via the approve URL — so the client must wait as long as
# the permission long-poll. Held at one day; the server caps the real
# wait via the deciding policy's ``ask_timeout``.
_EVALUATE_POLICY_TIMEOUT_S = 86400.0
# A question Omnigent can't show on the web is otherwise left in Claude's
# terminal picker, where a web-only user never sees it. Asking in chat text
# reaches both the web transcript and the terminal.
_ASK_USER_QUESTION_UNAVAILABLE_MESSAGE = (
    "Omnigent could not show this question in its web UI. Ask the same question, "
    "with its options, in a normal chat message instead, then wait for the user's reply."
)
_RESOLVE_POST_TIMEOUT_S = 2.0
_PARENT_WATCH_INTERVAL_S = 2.0
_FORK_COMMAND_NAMES = frozenset({"/branch", "/fork"})
_FORK_TRANSCRIPT_WAIT_S = 1.0
_FORK_TRANSCRIPT_POLL_S = 0.05


def main(argv: list[str] | None = None) -> int:
    """
    Record one Claude Code hook payload from stdin.

    :param argv: Optional argv override excluding program name.
        ``None`` reads :data:`sys.argv`.
    :returns: Process exit code. Returns ``0`` for malformed input
        after writing a diagnostic to stderr so Claude Code itself
        is not blocked by an observer failure.
    """
    raw_argv = sys.argv[1:] if argv is None else argv
    if raw_argv and raw_argv[0] == "observe-tool":
        from omnigent.native.tool_observer_hook import main as observe_main

        return observe_main(raw_argv[1:])
    if raw_argv and raw_argv[0] == "permission-request":
        return _main_permission_request(raw_argv[1:])
    if raw_argv and raw_argv[0] == "elicitation":
        return _main_mcp_elicitation(raw_argv[1:])
    if raw_argv and raw_argv[0] == "ask-user-question":
        # Retired PreToolUse forwarder: settings written before the upgrade
        # still name it until the terminal restarts. Exit 0 with no output so
        # Claude proceeds to the PermissionRequest hook. Remove in 0.16.0.
        sys.stdin.read()
        return 0
    if raw_argv and raw_argv[0] == "evaluate-policy":
        return _main_evaluate_policy(raw_argv[1:])
    if raw_argv and raw_argv[0] == "route-turn":
        return _main_route_turn(raw_argv[1:])
    if raw_argv and raw_argv[0] in ("framework-context", "startup-context", "instructions-update"):
        return _main_framework_context(
            raw_argv[1:],
            startup=raw_argv[0] == "startup-context",
            instructions_update=raw_argv[0] == "instructions-update",
        )
    # Backwards compat: older bridge dirs may still reference the
    # pre-tool-use subcommand before the terminal is restarted.
    if raw_argv and raw_argv[0] == "pre-tool-use":
        return _main_evaluate_policy(raw_argv[1:])
    args = _parse_args(raw_argv)
    raw = sys.stdin.read()
    try:
        payload = json.loads(raw or "{}")
    except json.JSONDecodeError as exc:
        print(f"omnigent claude hook: malformed JSON: {exc}", file=sys.stderr)
        return 0
    if not isinstance(payload, dict):
        print("omnigent claude hook: expected JSON object", file=sys.stderr)
        return 0
    output = record_hook_payload(
        Path(args.bridge_dir),
        payload,
        conversation_url=args.conversation_url,
        check_transcript_root=args.sandboxed_transcripts,
    )
    if output is not None:
        print(json.dumps(output))
    return 0


def record_hook_payload(
    bridge_dir: Path,
    payload: dict[str, object],
    *,
    conversation_url: str | None = None,
    env: Mapping[str, str] | None = None,
    diagnostics: TextIO | None = None,
    check_transcript_root: bool = True,
) -> dict[str, object] | None:
    """
    Record one Claude hook event for the forwarder.

    The Python hook runs this, and so does the runner's relay for the hook
    commands that post to it, passing the hook terminal's launch variables
    as *env* and the session's hook stderr file as *diagnostics*.

    :param bridge_dir: Native Claude bridge directory.
    :param payload: Hook payload from Claude Code, e.g.
        ``{"hook_event_name": "Stop", "session_id": "..."}``.
    :param conversation_url: Legacy URL from old hook settings, used when no
        active session URL can be built.
    :param env: The hook terminal's environment; ``None`` reads this process's.
    :param diagnostics: Where failure messages go; ``None`` is stderr.
    :param check_transcript_root: Whether to look up the root. Host relay calls
        always check; subprocesses check only for a sandboxed launch.
    :returns: The hook's output for Claude (the SessionStart banner), or ``None``.
    """
    from omnigent.harnesses.claude_native.lifecycle import record_hook_lifecycle
    from omnigent.native.input_completion import ARMED_MARKER

    transcript_path = payload.get("transcript_path")
    if payload.get("hook_event_name") == "Stop" and isinstance(transcript_path, str):
        try:
            (bridge_dir / ARMED_MARKER).stat()
            anchor = _offset_after_last_main_reply(
                transcript_path,
                sandboxed_transcript_root(bridge_dir) if check_transcript_root else None,
            )
        except Exception:  # noqa: BLE001 - instrumentation must not affect Claude.
            anchor = None
        if anchor is not None:
            payload["omnigent_completion_anchor"] = anchor
    record_hook_lifecycle(bridge_dir, payload, time.time(), env, diagnostics)
    if payload.get("hook_event_name") == "SessionEnd":
        # SessionEnd is diagnostic evidence, not a status or transcript change.
        return None
    _annotate_resume_session_context(bridge_dir, payload)
    if payload.get("hook_event_name") == "SessionStart" and payload.get("source") == "clear":
        rotated_session_id = _rotate_session_on_clear(bridge_dir)
        if rotated_session_id:
            payload["omnigent_clear_rotated_to"] = rotated_session_id
    elif _is_claude_branch_session_start(
        payload, sandboxed_transcript_root(bridge_dir) if check_transcript_root else None
    ):
        payload["omnigent_fork_detected"] = True
        rotated_session_id = _rotate_session_on_fork(bridge_dir)
        if rotated_session_id:
            payload["omnigent_fork_rotated_to"] = rotated_session_id
    try:
        record_hook_event(bridge_dir, payload, check_transcript_root=check_transcript_root)
    except Exception as exc:  # noqa: BLE001 - hook must not break Claude Code.
        print(
            f"omnigent claude hook: failed to record hook: {exc}",
            file=sys.stderr if diagnostics is None else diagnostics,
        )
    if payload.get("hook_event_name") != "SessionStart":
        return None
    # Claude Code shows a SessionStart systemMessage in the terminal, the only channel a daemon
    # launch has.
    notices: list[str] = []
    url = _conversation_url_for_active_session(bridge_dir, conversation_url)
    if url:
        notices.append(f"Open this session in Omnigent: {url}")
    declined = declined_project_mcp_warning(bridge_dir)
    if declined:
        notices.append(declined)
    if not notices:
        return None
    return {"systemMessage": "\n".join(notices)}


def _annotate_resume_session_context(bridge_dir: Path, payload: dict[str, object]) -> None:
    """
    Attach pre-recording Claude resume context to a hook payload.

    The hook updates bridge state only after this payload is recorded.
    Capturing the prior session id and seen-status here lets the
    background forwarder distinguish a new Claude branch from a later
    ordinary resume into an already-seen branch.

    :param bridge_dir: Native Claude bridge directory.
    :param payload: Hook payload read from Claude Code stdin, e.g.
        ``{"hook_event_name": "SessionStart", "source": "resume"}``.
    :returns: None.
    """
    if payload.get("hook_event_name") != "SessionStart" or payload.get("source") != "resume":
        return
    new_claude_session_id = payload.get("session_id")
    if not isinstance(new_claude_session_id, str) or not new_claude_session_id:
        return
    seen = read_seen_claude_session_ids(bridge_dir)
    current_claude_session_id = read_claude_session_id(bridge_dir)
    if (
        isinstance(current_claude_session_id, str)
        and current_claude_session_id
        and current_claude_session_id != new_claude_session_id
    ):
        payload["omnigent_previous_claude_session_id"] = current_claude_session_id
    payload["omnigent_claude_session_was_seen"] = new_claude_session_id in seen


def _is_claude_branch_session_start(
    payload: dict[str, object], transcript_root: Path | None = None
) -> bool:
    """
    Return whether a ``SessionStart`` payload represents Claude ``/fork``.

    Claude Code reports both ordinary resumes and branch/fork switches
    as ``SessionStart`` with ``source="resume"``. The branch path is
    identified by a transcript fork marker plus a new Claude session
    id that differs from the current bridge session and has not been
    seen by this wrapper.

    :param payload: Hook payload read from Claude Code stdin, e.g.
        ``{"hook_event_name": "SessionStart", "source": "resume"}``.
    :param transcript_root: A sandboxed session's transcript root, or ``None``
        when unsandboxed.
    :returns: ``True`` when the event should fork the active Omnigent session.
    """
    if payload.get("hook_event_name") != "SessionStart" or payload.get("source") != "resume":
        return False
    new_claude_session_id = payload.get("session_id")
    if not isinstance(new_claude_session_id, str) or not new_claude_session_id:
        return False
    current_claude_session_id = payload.get("omnigent_previous_claude_session_id")
    if not isinstance(current_claude_session_id, str) or not current_claude_session_id:
        return False
    if payload.get("omnigent_claude_session_was_seen") is True:
        return False
    return _payload_transcript_has_recent_branch_command(
        payload,
        time.time(),
        source_claude_session_id=current_claude_session_id,
        wait_timeout_s=_FORK_TRANSCRIPT_WAIT_S,
        transcript_root=transcript_root,
    )


def _payload_transcript_has_recent_branch_command(
    payload: dict[str, object],
    recorded_at: float,
    *,
    source_claude_session_id: str | None = None,
    wait_timeout_s: float = 0.0,
    transcript_root: Path | None = None,
) -> bool:
    """
    Return whether Claude's transcript reports a fork signal.

    This avoids using the conversation display title to infer
    ``/fork``. The primary signal is Claude's structured
    ``forkedFrom`` transcript metadata; local command records are kept
    as an extra signal for Claude versions that emit them.

    :param payload: Hook payload read from Claude Code stdin, e.g.
        ``{"transcript_path": "/tmp/claude.jsonl", "session_id": "..."}``.
    :param recorded_at: Unix timestamp for the current hook event,
        e.g. ``1779922393.222``.
    :param source_claude_session_id: Expected source Claude session
        uuid, e.g. ``"9abc..."``. ``None`` accepts any different
        non-empty source id.
    :param wait_timeout_s: Maximum seconds to wait for Claude to
        flush the fork marker, e.g. ``1.0``.
    :param transcript_root: A sandboxed session's transcript root, or ``None``
        when unsandboxed.
    :returns: ``True`` when the transcript contains a recent
        ``/branch`` or ``/fork`` signal for the hook session.
    """
    transcript_path = payload.get("transcript_path")
    claude_session_id = payload.get("session_id")
    if not isinstance(transcript_path, str) or not transcript_path:
        return False
    if not isinstance(claude_session_id, str) or not claude_session_id:
        return False
    path = Path(transcript_path)
    deadline = time.monotonic() + max(wait_timeout_s, 0.0)
    while True:
        if transcript_has_forked_from_marker(
            path,
            claude_session_id=claude_session_id,
            source_claude_session_id=source_claude_session_id,
            transcript_root=transcript_root,
        ) or transcript_has_recent_local_command(
            path,
            claude_session_id=claude_session_id,
            recorded_at=recorded_at,
            command_names=_FORK_COMMAND_NAMES,
            transcript_root=transcript_root,
        ):
            return True
        if time.monotonic() >= deadline:
            return False
        time.sleep(_FORK_TRANSCRIPT_POLL_S)


def _rotate_session_on_clear(bridge_dir: Path) -> str | None:
    """
    Rotate Omnigent sessions synchronously for a Claude ``/clear`` SessionStart.

    The SessionStart hook output is what Claude renders as the welcome
    banner. Rotating here lets the banner point at the new Omnigent session
    before Claude prints it. Failures return ``None`` so the background
    forwarder can still perform the rotation from the recorded hook event.

    :param bridge_dir: Native Claude bridge directory.
    :returns: New Omnigent session id, e.g. ``"conv_new"``, or ``None`` when
        rotation could not be completed from the hook.
    """
    old_session_id = read_active_session_id(bridge_dir)
    if not old_session_id:
        return None
    config = read_permission_hook_config(bridge_dir)
    ap_server_url = config.get("ap_server_url")
    if not isinstance(ap_server_url, str) or not ap_server_url:
        return None
    raw_headers = config.get("ap_auth_headers")
    headers = (
        {str(key): str(value) for key, value in raw_headers.items()}
        if isinstance(raw_headers, dict)
        else {}
    )
    import httpx

    # Route the whole rotation sequence (GET old, POST /v1/sessions or /fork,
    # PATCH new, DELETE old) to the replica holding this host's tunnel: a managed
    # create/fork notifies the host inline over its pod-local tunnel, so an
    # off-replica request can't reach it. This hook client carries no
    # _RunnerDatabricksAuth, so key the reused headers dict from the runner-env
    # host_id (databricks_request_headers reads OMNIGENT_RUNNER_SLICE_KEY when no
    # explicit host_id; emitted only on the workspace mount).
    _merge_identity_headers(headers, ap_server_url)
    from omnigent.native.native_policy_hook import is_loopback_url

    try:
        with httpx.Client(
            headers=headers,
            timeout=httpx.Timeout(_SESSION_ROTATION_TIMEOUT_S),
            trust_env=not is_loopback_url(ap_server_url),
        ) as client:
            new_session_id = _create_clear_replacement_session(
                client,
                ap_server_url.rstrip("/"),
                old_session_id,
                bridge_dir,
            )
    except httpx.HTTPError as exc:
        print(f"omnigent claude clear hook: Omnigent rotation failed: {exc}", file=sys.stderr)
        return None
    except RuntimeError as exc:
        print(f"omnigent claude clear hook: rotation failed: {exc}", file=sys.stderr)
        return None
    return new_session_id


def _rotate_session_on_fork(bridge_dir: Path) -> str | None:
    """
    Fork Omnigent sessions synchronously for a Claude ``/fork``/``/branch``.

    Claude renders ``SessionStart`` hook output as the welcome banner
    for the new branch. Forking here lets that banner point at the
    forked Omnigent session before Claude prints it. Failures return
    ``None`` so the background forwarder can perform the fork from the
    annotated hook record.

    :param bridge_dir: Native Claude bridge directory.
    :returns: New Omnigent session id, e.g. ``"conv_fork"``, or ``None``
        when rotation could not be completed from the hook.
    """
    old_session_id = read_active_session_id(bridge_dir)
    if not old_session_id:
        return None
    config = read_permission_hook_config(bridge_dir)
    ap_server_url = config.get("ap_server_url")
    if not isinstance(ap_server_url, str) or not ap_server_url:
        return None
    raw_headers = config.get("ap_auth_headers")
    headers = (
        {str(key): str(value) for key, value in raw_headers.items()}
        if isinstance(raw_headers, dict)
        else {}
    )
    import httpx

    # Route the whole rotation sequence (GET old, POST /v1/sessions or /fork,
    # PATCH new, DELETE old) to the replica holding this host's tunnel: a managed
    # create/fork notifies the host inline over its pod-local tunnel, so an
    # off-replica request can't reach it. This hook client carries no
    # _RunnerDatabricksAuth, so key the reused headers dict from the runner-env
    # host_id (databricks_request_headers reads OMNIGENT_RUNNER_SLICE_KEY when no
    # explicit host_id; emitted only on the workspace mount).
    _merge_identity_headers(headers, ap_server_url)
    from omnigent.native.native_policy_hook import is_loopback_url

    try:
        with httpx.Client(
            headers=headers,
            timeout=httpx.Timeout(_SESSION_ROTATION_TIMEOUT_S),
            trust_env=not is_loopback_url(ap_server_url),
        ) as client:
            new_session_id = _create_fork_replacement_session(
                client,
                ap_server_url.rstrip("/"),
                old_session_id,
                bridge_dir,
            )
    except httpx.HTTPError as exc:
        print(f"omnigent claude fork hook: Omnigent fork failed: {exc}", file=sys.stderr)
        return None
    except RuntimeError as exc:
        print(f"omnigent claude fork hook: fork failed: {exc}", file=sys.stderr)
        return None
    return new_session_id


def _create_clear_replacement_session(
    client: httpx.Client,
    ap_server_url: str,
    old_session_id: str,
    bridge_dir: Path,
) -> str:
    """
    Create and activate the fresh Omnigent session for ``/clear``.

    :param client: Sync Omnigent HTTP client.
    :param ap_server_url: Omnigent server base URL without a trailing slash,
        e.g. ``"http://127.0.0.1:8787"``.
    :param old_session_id: Session being rotated away from, e.g.
        ``"conv_old"``.
    :param bridge_dir: Native Claude bridge directory.
    :returns: New Omnigent session id, e.g. ``"conv_new"``.
    :raises httpx.HTTPError: If Omnigent rejects session creation,
        new-session binding, or terminal transfer.
    :raises RuntimeError: If Omnigent returns malformed session data.
    """
    old_resp = client.get(f"{ap_server_url}/v1/sessions/{url_component(old_session_id)}")
    old_resp.raise_for_status()
    old = old_resp.json()
    if not isinstance(old, dict):
        raise RuntimeError(f"session {old_session_id!r} snapshot was not an object")
    agent_id = old.get("agent_id")
    if not isinstance(agent_id, str) or not agent_id:
        raise RuntimeError(f"session {old_session_id!r} has no agent_id")
    runner_id = old.get("runner_id")
    raw_labels = old.get("labels")
    labels = (
        {str(key): str(value) for key, value in raw_labels.items()}
        if isinstance(raw_labels, dict)
        else {}
    )
    labels.setdefault(BRIDGE_ID_LABEL_KEY, read_bridge_id(bridge_dir) or old_session_id)

    from omnigent.native._native_supersession import (
        clear_replacement_create_body,
        unfiled_clear_replacement_body,
    )

    create_body = clear_replacement_create_body(old, agent_id=agent_id, labels=labels)
    create_resp = client.post(f"{ap_server_url}/v1/sessions", json=create_body)
    if (unfiled_body := unfiled_clear_replacement_body(create_body, create_resp)) is not None:
        create_resp = client.post(f"{ap_server_url}/v1/sessions", json=unfiled_body)
    create_resp.raise_for_status()
    created = create_resp.json()
    if not isinstance(created, dict):
        raise RuntimeError("clear replacement session response was not an object")
    new_session_id = created.get("id")
    if not isinstance(new_session_id, str) or not new_session_id:
        raise RuntimeError("clear replacement session response did not include id")

    if isinstance(runner_id, str) and runner_id:
        bind_resp = client.patch(
            f"{ap_server_url}/v1/sessions/{url_component(new_session_id)}",
            json={"runner_id": runner_id},
        )
        bind_resp.raise_for_status()

    from omnigent.entities.session_resources import terminal_resource_id

    terminal_id = terminal_resource_id("claude", "main")
    transfer_resp = client.post(
        (
            f"{ap_server_url}/v1/sessions/{url_component(old_session_id)}"
            f"/resources/terminals/{url_component(terminal_id)}/transfer"
        ),
        json={"target_session_id": new_session_id},
    )
    transfer_resp.raise_for_status()

    write_active_session_id(bridge_dir, new_session_id)
    clear_resp = client.patch(
        f"{ap_server_url}/v1/sessions/{url_component(old_session_id)}",
        json={
            "runner_id": "",
            # Re-key the superseded session onto a DISTINCT "-cleared" bridge id
            # so its later resume gets its own isolated dir instead of the new
            # session's live one (which would double-mirror the transcript and
            # trip the executor guard). Mirrors the async forwarder rotation;
            # ``_auto_create_claude_terminal`` recognises this marker.
            "labels": {BRIDGE_ID_LABEL_KEY: f"{old_session_id}-cleared"},
        },
    )
    if clear_resp.status_code >= 400:
        print(
            (
                "omnigent claude clear hook: failed to clear old runner binding: "
                f"{clear_resp.status_code} {clear_resp.text}"
            ),
            file=sys.stderr,
        )
    return new_session_id


def _create_fork_replacement_session(
    client: httpx.Client,
    ap_server_url: str,
    old_session_id: str,
    bridge_dir: Path,
) -> str:
    """
    Create and activate the forked Omnigent session for Claude ``/fork``.

    :param client: Sync Omnigent HTTP client.
    :param ap_server_url: Omnigent server base URL without a trailing slash,
        e.g. ``"http://127.0.0.1:8787"``.
    :param old_session_id: Session being forked away from, e.g.
        ``"conv_old"``.
    :param bridge_dir: Native Claude bridge directory.
    :returns: New Omnigent session id, e.g. ``"conv_fork"``.
    :raises httpx.HTTPError: If Omnigent rejects session fetch, fork,
        new-session binding, or terminal transfer.
    :raises RuntimeError: If Omnigent returns malformed session data.
    """
    old_resp = client.get(f"{ap_server_url}/v1/sessions/{url_component(old_session_id)}")
    old_resp.raise_for_status()
    old = old_resp.json()
    if not isinstance(old, dict):
        raise RuntimeError(f"session {old_session_id!r} snapshot was not an object")
    runner_id = old.get("runner_id")

    fork_resp = client.post(
        f"{ap_server_url}/v1/sessions/{url_component(old_session_id)}/fork",
        json={},
    )
    fork_resp.raise_for_status()
    forked = fork_resp.json()
    if not isinstance(forked, dict):
        raise RuntimeError("fork replacement session response was not an object")
    new_session_id = forked.get("id")
    if not isinstance(new_session_id, str) or not new_session_id:
        raise RuntimeError("fork replacement session response did not include id")

    # The fork may carry no bridge id; without the live terminal's, binding the
    # runner launches a second Claude beside it and the transfer is refused.
    from omnigent.server_rejection import send_waiting_out_rate_limits

    label_resp = send_waiting_out_rate_limits(
        lambda: client.patch(
            f"{ap_server_url}/v1/sessions/{url_component(new_session_id)}",
            json={"labels": {BRIDGE_ID_LABEL_KEY: read_bridge_id(bridge_dir) or old_session_id}},
        )
    )
    label_resp.raise_for_status()

    if isinstance(runner_id, str) and runner_id:
        bind_resp = client.patch(
            f"{ap_server_url}/v1/sessions/{url_component(new_session_id)}",
            json={"runner_id": runner_id},
        )
        bind_resp.raise_for_status()

    from omnigent.entities.session_resources import terminal_resource_id

    terminal_id = terminal_resource_id("claude", "main")
    transfer_resp = client.post(
        (
            f"{ap_server_url}/v1/sessions/{url_component(old_session_id)}"
            f"/resources/terminals/{url_component(terminal_id)}/transfer"
        ),
        json={"target_session_id": new_session_id},
    )
    transfer_resp.raise_for_status()

    write_active_session_id(bridge_dir, new_session_id)
    clear_resp = client.patch(
        f"{ap_server_url}/v1/sessions/{url_component(old_session_id)}",
        json={"runner_id": ""},
    )
    if clear_resp.status_code >= 400:
        print(
            (
                "omnigent claude fork hook: failed to clear old runner binding: "
                f"{clear_resp.status_code} {clear_resp.text}"
            ),
            file=sys.stderr,
        )
    return new_session_id


def _conversation_url_for_active_session(
    bridge_dir: Path,
    fallback_url: str | None,
) -> str | None:
    """
    Build the web URL for the bridge's current active Omnigent session.

    :param bridge_dir: Native Claude bridge directory.
    :param fallback_url: Legacy URL supplied by old hook settings, e.g.
        ``"http://127.0.0.1:8787/c/conv_old"``.
    :returns: Web URL for the active session, e.g.
        ``"http://127.0.0.1:8787/c/conv_new"``, or ``None`` when no
        URL can be constructed.
    """
    config = read_permission_hook_config(bridge_dir)
    ap_server_url = config.get("ap_server_url")
    session_id = read_active_session_id(bridge_dir)
    if isinstance(ap_server_url, str) and ap_server_url and session_id:
        # ``ap_server_url`` is the API base; route through the shared
        # builder so workspace-hosted servers land on the ``/omnigent``
        # SPA mount (with ``?o=<org>``) rather than the JSON API mount.
        from omnigent.conversation_browser import conversation_url

        return conversation_url(ap_server_url, session_id)
    return fallback_url


def _sleep_before_retry(backoff_s: float, retry_by: float) -> None:
    """
    Back off before the next re-POST, waking no later than *retry_by*.

    :param backoff_s: Current backoff, e.g. ``4.0``.
    :param retry_by: :func:`time.monotonic` time the next attempt must not
        start after, e.g. the retry deadline.
    """
    time.sleep(max(0.0, min(backoff_s, retry_by - time.monotonic())))


def _merge_identity_headers(headers: dict[str, str], server_url: str) -> None:
    """Merge this hook's routing and identity headers into *headers*, in place.

    *headers* is often a snapshot persisted by the CLI that launched Claude, whose
    ``user-agent`` names that CLI. The hook's own User-Agent replaces it in any casing,
    so the request carries exactly one.

    :param headers: Request headers, mutated in place.
    :param server_url: Omnigent server URL the request targets.
    """
    from omnigent.cli_auth import databricks_request_headers
    from omnigent.telemetry.request_headers import pop_client_user_agent

    headers.update(databricks_request_headers(server_url))
    headers["User-Agent"] = pop_client_user_agent(headers)


class _HookTerminated(BaseException):
    """Raised by the termination handler to unwind a parked permission hook."""


def _noop() -> None:
    """Do nothing; the default for an uninstalled handler or watchdog."""


def _install_termination_handlers() -> Callable[[], None]:
    """
    Turn SIGTERM/SIGINT/SIGHUP into :class:`_HookTerminated` on the main thread.

    Claude Code SIGTERMs a permission hook when the user answers ``No``/``Esc`` in
    the terminal or exits. The first signal restores the prior handlers, so a second
    one is handled normally even if the resolve post stalls.

    :returns: A callable that restores the prior handlers (idempotent).
    """
    if threading.current_thread() is not threading.main_thread():
        return _noop
    signums = [signal.SIGTERM, signal.SIGINT]
    if hasattr(signal, "SIGHUP"):
        signums.append(signal.SIGHUP)
    previous: dict[int, object] = {}

    def _restore() -> None:
        for signum, handler in list(previous.items()):
            with contextlib.suppress(OSError, ValueError, TypeError):
                signal.signal(signum, handler)  # type: ignore[arg-type]
        previous.clear()

    def _handle(_signum: int, _frame: types.FrameType | None) -> None:
        _restore()
        raise _HookTerminated()

    try:
        for signum in signums:
            with contextlib.suppress(OSError, ValueError):
                previous[signum] = signal.signal(signum, _handle)
    except BaseException:
        _restore()
        raise
    return _restore


def _start_parent_death_watchdog() -> Callable[[], None]:
    """
    SIGTERM this process once its parent (Claude Code) is gone.

    A hook orphaned by a killed Claude would otherwise sit on its long-poll with a
    live approval-wait marker. The SIGTERM runs the same cleanup as Claude's own.

    :returns: A callable that stops the watchdog (idempotent).
    """
    initial_ppid = os.getppid()
    if threading.current_thread() is not threading.main_thread() or initial_ppid <= 1:
        return _noop
    stop = threading.Event()

    def _watch() -> None:
        while not stop.wait(_PARENT_WATCH_INTERVAL_S):
            if os.getppid() != initial_ppid:
                with contextlib.suppress(OSError):
                    os.kill(os.getpid(), signal.SIGTERM)
                return

    thread = threading.Thread(target=_watch, name="omnigent-hook-parent-watch", daemon=True)
    thread.start()

    def _stop() -> None:
        stop.set()
        # Gone before the caller restores the default handlers, which would let a late
        # SIGTERM from it kill the process mid-report.
        if thread is not threading.current_thread():
            thread.join(timeout=0.5)

    return _stop


def _post_external_elicitation_resolved(
    resolved_url: str,
    headers: dict[str, str],
    elicitation_id: str,
    hook_label: str,
    *,
    trust_env: bool,
    reauth: Callable[[], dict[str, str] | None] | None,
) -> None:
    """
    Best-effort tell the server this hook's elicitation was resolved elsewhere.

    :param resolved_url: Session events URL.
    :param headers: Outbound auth headers.
    :param elicitation_id: The elicitation the hook was parked on.
    :param hook_label: Diagnostic prefix for stderr lines.
    :param trust_env: Whether httpx honors proxy env vars.
    :param reauth: Optional re-mint callable, tried once on a login redirect/401.
    :returns: None. Every failure is swallowed.
    """
    try:
        import httpx

        from omnigent.native.native_policy_hook import _is_login_redirect_or_unauthorized

        event = {
            "type": "external_elicitation_resolved",
            "data": {"elicitation_id": elicitation_id},
        }
        current = headers
        for attempt in range(2):
            with httpx.Client(
                headers=current,
                timeout=httpx.Timeout(_RESOLVE_POST_TIMEOUT_S),
                trust_env=trust_env,
            ) as client:
                resp = client.post(resolved_url, json=event)
            if attempt == 0 and reauth is not None and _is_login_redirect_or_unauthorized(resp):
                # Retire the rejected bearer, as the main wait does, so reauth mints anew.
                reject_headers = getattr(reauth, "reject_headers", None)
                if callable(reject_headers):
                    reject_headers(current)
                refreshed = reauth()
                if refreshed:
                    current = refreshed
                    continue
            return
    except Exception as exc:  # noqa: BLE001 — cleanup must not prevent a clean hook exit
        print(
            f"omnigent {hook_label} hook: could not report the closed prompt: {exc}",
            file=sys.stderr,
        )


def _post_hook_with_reattach(
    url: str,
    headers: dict[str, str],
    payload: dict[str, object],
    hook_label: str,
    reauth: Callable[[], dict[str, str] | None] | None = None,
    wait_marker: Path | None = None,
    answer_window_s: float | None = None,
    elicitation_id: str | None = None,
    resolved_url: str | None = None,
    wait_kind: str | None = None,
) -> httpx.Response | None:
    """
    POST a permission-style hook payload (see :func:`_post_hook_attempts`), reporting its end.

    :param resolved_url: Session events URL. When set, SIGTERM/SIGINT/SIGHUP or the death
        of the parent Claude process after the first POST posts one best-effort
        ``external_elicitation_resolved`` for this wait and exits 0, so the web card closes
        when Claude drops the hook (the user answered ``No``/``Esc`` in the terminal). A
        normal verdict or failure never posts it.
    :param elicitation_id: Stable id for every POST of this wait; minted when ``None``.
    :param wait_kind: Approval-wait kind recorded on the marker, e.g. ``"permission"``.
    :returns: Whatever :func:`_post_hook_attempts` returns.
    """
    if elicitation_id is None:
        elicitation_id = f"elicit_claude_{secrets.token_hex(16)}"
    posted = False
    latest_headers = headers

    def _note_post(current_headers: dict[str, str]) -> None:
        # Kept so the closing report uses a token the wait renewed, not the launch snapshot.
        nonlocal posted, latest_headers
        posted = True
        latest_headers = current_headers

    def _attempts() -> httpx.Response | None:
        return _post_hook_attempts(
            url,
            headers,
            payload,
            hook_label,
            reauth,
            wait_marker,
            answer_window_s,
            elicitation_id=elicitation_id,
            wait_kind=wait_kind,
            on_post=_note_post,
        )

    if resolved_url is None:
        return _attempts()
    from omnigent.native.native_policy_hook import is_loopback_url

    restore_signals: Callable[[], None] = _noop
    stop_watchdog: Callable[[], None] = _noop
    try:
        restore_signals = _install_termination_handlers()
        stop_watchdog = _start_parent_death_watchdog()
        return _attempts()
    except _HookTerminated:
        # First: a watchdog that outlives the handlers would SIGTERM the default action.
        stop_watchdog()
        restore_signals()
        if posted:
            _post_external_elicitation_resolved(
                resolved_url,
                latest_headers,
                elicitation_id,
                hook_label,
                trust_env=not is_loopback_url(url),
                reauth=reauth,
            )
        # The wait's marker was cleared as the exception unwound through it.
        raise SystemExit(0) from None
    finally:
        stop_watchdog()
        restore_signals()


def _post_hook_attempts(
    url: str,
    headers: dict[str, str],
    payload: dict[str, object],
    hook_label: str,
    reauth: Callable[[], dict[str, str] | None] | None = None,
    wait_marker: Path | None = None,
    answer_window_s: float | None = None,
    *,
    elicitation_id: str,
    wait_kind: str | None = None,
    on_post: Callable[[dict[str, str]], None] | None = None,
) -> httpx.Response | None:
    """
    POST one permission-style hook payload, surviving severed long-polls.

    Proxies cut the day-long poll and the server can restart mid-wait;
    a single failed POST used to fail-ask into a terminal prompt no one
    watches on a headless sub-agent. Re-POSTs with one stable
    ``_omnigent_elicitation_id`` so the server re-parks the SAME
    elicitation and can hand back a gap verdict via its pre-resolved
    tombstone. Retries transport errors, 429 and 5xx; any other 4xx is final.

    Transient transport errors, 429 and 5xx responses back off within the
    request's day-long human-answer window; a 429 waits at least its
    ``Retry-After``, and one that outlasts the time left ends the wait. A
    connection held for at least the healthy
    poll floor and then severed re-POSTs immediately, resetting the backoff.
    Every retry carries the same elicitation id. A hard 4xx is final.

    The absolute :data:`_PERMISSION_TIMEOUT_S` ceiling, matching the day-long
    human-answer window, ends retries on every path. It falls
    :data:`_PERMISSION_DEADLINE_MARGIN_S` short: no request or backoff starts
    past it, and each request's connect and read timeouts are clipped to the
    time left. The margin leaves room for that last connect and read before
    Claude's own hook timeout; it does not bound a slow token renewal or a
    response that keeps trickling data.

    :param url: Absolute hook endpoint URL, e.g.
        ``"http://127.0.0.1:8787/v1/sessions/conv_x/hooks/permission-request"``.
    :param headers: Outbound auth headers for the Omnigent server.
    :param payload: Hook payload to POST. Not mutated; the re-attach id
        rides on a copy.
    :param hook_label: Diagnostic prefix for stderr lines, e.g.
        ``"claude permission"``.
    :param reauth: Optional callable that re-mints fresh auth headers when the
        server bounces the POST to its OAuth login flow (Apps 302→``/oidc/``)
        or returns ``401`` — i.e. the one-shot ``ap_auth_headers`` token lapsed.
        Called at most once per accepted poll: new headers trigger an immediate
        retry, and a poll the server then held past the floor re-arms it, so a
        wait longer than the token lifetime survives every lapse. Two rejections
        in a row fail-ask until a poll has been held; after that, the hook keeps
        retrying until the deadline. ``None`` keeps the legacy behavior.
    :param wait_marker: Approval-wait marker held fresh for the life of the
        wait (see :func:`hold_approval_wait_marker`), from
        :func:`approval_wait_marker_path`, so the idle pane reaper spares a
        pane parked on this prompt. ``None`` skips the marker (non-approval
        callers).
    :param answer_window_s: For prompts with no useful terminal-only fallback:
        after a held poll is lost, keep retrying failures for
        this many seconds, while the server can still hand back an answer
        submitted meanwhile. After it, a failure from a reachable server or an
        auth lapse that can't be renewed ends retries, while a
        parked wait still rides out an unreachable server. ``None`` keeps the
        day-long deadline alone.
    :param elicitation_id: Stable id carried by every POST of this wait.
    :param wait_kind: Approval-wait kind recorded on the marker, e.g. ``"permission"``.
    :param on_post: Called with the headers in use just before each POST is sent, so a
        caller knows the server may hold a card for this wait and how to reach it.
    :returns: The successful (2xx) response, or ``None`` when the server
        rejects the request (a 4xx other than 429, including an auth rejection
        that can't be re-minted before any held poll), or when the answer
        window or deadline runs out, or a rate limit outlasts it.
    """
    body = {
        **payload,
        "_omnigent_elicitation_id": elicitation_id,
    }
    backoff_s = _PERMISSION_RETRY_INITIAL_BACKOFF_S
    import httpx

    from omnigent.native.native_policy_hook import (
        _is_login_redirect_or_unauthorized,
        is_loopback_url,
    )
    from omnigent.util.http_retry import parse_retry_after, retry_wait_seconds

    # The request deadline also bounds outages and repeated proxy severs.
    deadline = time.monotonic() + _PERMISSION_TIMEOUT_S - _PERMISSION_DEADLINE_MARGIN_S
    reauthed = False
    # Once the server has held a poll, the card is live: ride out a network
    # outage until the deadline so the re-POST re-publishes it on reconnect.
    parked = False
    answer_window_ends_at: float | None = None
    marker_scope = (
        hold_approval_wait_marker(wait_marker, elicitation_id=elicitation_id, kind=wait_kind)
        if wait_marker is not None
        else contextlib.nullcontext()
    )
    with marker_scope:
        trust_env = not is_loopback_url(url)
        while True:
            attempt_started = time.monotonic()
            remaining_s = deadline - attempt_started
            if remaining_s <= 0.0:
                print(
                    f"omnigent {hook_label} hook: retry budget exhausted "
                    f"({_PERMISSION_TIMEOUT_S - _PERMISSION_DEADLINE_MARGIN_S:.0f}s) "
                    "— failing ask",
                    file=sys.stderr,
                )
                return None
            timeout = httpx.Timeout(
                remaining_s,
                connect=min(_PERMISSION_CONNECT_TIMEOUT_S, remaining_s),
                read=min(_PERMISSION_POLL_READ_TIMEOUT_S, remaining_s),
            )
            never_connected = False
            rate_limited: httpx.Response | None = None
            try:
                with httpx.Client(
                    headers=headers,
                    timeout=timeout,
                    trust_env=trust_env,
                ) as client:
                    if on_post is not None:
                        on_post(headers)
                    resp = client.post(url, json=body)
                    if (
                        reauth is not None
                        and not reauthed
                        and _is_login_redirect_or_unauthorized(resp)
                    ):
                        # One-shot ``ap_auth_headers`` token lapsed (~1h OAuth
                        # lifetime): re-mint and retry once rather than fail-asking
                        # into a terminal prompt no one watches. Mirrors the
                        # evaluate-policy hook and ``_RunnerDatabricksAuth``.
                        refreshed = reauth()
                        if refreshed:
                            headers = refreshed
                            reauthed = True
                            print(
                                f"omnigent {hook_label} hook: Omnigent auth expired "
                                "(login redirect/401); re-minted token and retrying",
                                file=sys.stderr,
                            )
                            continue
                    resp.raise_for_status()
                    return resp
            except httpx.HTTPStatusError as exc:
                if (
                    reauth is not None
                    and parked
                    and _is_login_redirect_or_unauthorized(exc.response)
                ):
                    # A parked prompt may outlive login; retry reauth until its deadline.
                    retry_by = deadline
                    if answer_window_ends_at is not None:
                        if time.monotonic() >= answer_window_ends_at:
                            print(
                                f"omnigent {hook_label} hook: Omnigent auth could not "
                                f"be renewed within the answer window — failing ask: {exc}",
                                file=sys.stderr,
                            )
                            return None
                        retry_by = min(deadline, answer_window_ends_at)
                    print(
                        f"omnigent {hook_label} hook: Omnigent auth lapsed and "
                        f"could not be renewed; retrying: {exc}",
                        file=sys.stderr,
                    )
                    reauthed = False
                    _sleep_before_retry(backoff_s, retry_by)
                    backoff_s = min(backoff_s * 2, _PERMISSION_RETRY_MAX_BACKOFF_S)
                    continue
                if exc.response.status_code == 429:
                    # A rate limiter turned the request away before the server took it:
                    # re-POST the same elicitation once its Retry-After allows.
                    rate_limited = exc.response
                    is_hard_failure = True
                elif exc.response.status_code < 500:
                    print(
                        f"omnigent {hook_label} hook: Omnigent request rejected: {exc}",
                        file=sys.stderr,
                    )
                    return None
                else:
                    # A fast 5xx is a sick server (the spin). One that arrives only
                    # after the poll was held past the floor is a gateway timing out
                    # an idle long-poll (a 504 at 300s) — a held-poll sever.
                    held_s = time.monotonic() - attempt_started
                    is_hard_failure = held_s < _PERMISSION_HELD_POLL_FLOOR_S
                    kind = "sick" if is_hard_failure else "held-poll severed by gateway"
                    print(
                        f"omnigent {hook_label} hook: Omnigent request failed "
                        f"({kind}); retrying: {exc}",
                        file=sys.stderr,
                    )
            except httpx.HTTPError as exc:
                # Classify by HOW it failed, not by elapsed time (a proxy severs a
                # legitimately-held poll in seconds-to-minutes, so wall-clock can't
                # tell it from a down server — #1782 Polly review).
                never_connected = isinstance(exc, _never_connected_errors())
                held_s = time.monotonic() - attempt_started
                # Hard failure iff the server was never reached, OR an established
                # connection dropped so fast it's a flap rather than a parked poll.
                is_hard_failure = never_connected or held_s < _PERMISSION_HELD_POLL_FLOOR_S
                kind = (
                    "unreachable"
                    if never_connected
                    else ("flapping" if is_hard_failure else "held-poll severed")
                )
                print(
                    f"omnigent {hook_label} hook: Omnigent request failed "
                    f"({kind}); retrying: {exc}",
                    file=sys.stderr,
                )
            if not is_hard_failure:
                parked = True
                # Reattach a healthy held poll immediately, keeping its card alive.
                backoff_s = _PERMISSION_RETRY_INITIAL_BACKOFF_S
                # The held poll proves this token was accepted, so the one-shot
                # re-mint is armed again: a wait longer than the token lifetime
                # lapses once an hour, and each lapse must be re-mintable.
                reauthed = False
                if answer_window_s is not None:
                    answer_window_ends_at = time.monotonic() + answer_window_s
                continue
            retry_by = deadline
            if answer_window_ends_at is not None and time.monotonic() < answer_window_ends_at:
                # Retry while the server can still hand back a stored answer.
                retry_by = min(deadline, answer_window_ends_at)
            elif answer_window_ends_at is not None and not never_connected:
                # That answer has expired, so further retries cannot recover it.
                print(
                    f"omnigent {hook_label} hook: Omnigent still failing after the "
                    "answer window — failing ask",
                    file=sys.stderr,
                )
                return None
            retry_delay_s = backoff_s
            if rate_limited is not None:
                # Never re-POST before the limit's Retry-After. One that outlasts the
                # time left to answer ends the wait, as an exhausted retry budget does.
                time_left_s = retry_by - time.monotonic()
                if (
                    parse_retry_after(rate_limited.headers.get("retry-after")) or 0.0
                ) > time_left_s:
                    print(
                        f"omnigent {hook_label} hook: Omnigent rate limit outlasts the time "
                        "left to answer — failing ask",
                        file=sys.stderr,
                    )
                    return None
                retry_delay_s = retry_wait_seconds(
                    rate_limited, backoff=backoff_s, max_hint=time_left_s
                )
                print(
                    f"omnigent {hook_label} hook: Omnigent rate limited the request; "
                    f"retrying in {retry_delay_s:.0f}s",
                    file=sys.stderr,
                )
            # Two-line backoff; not worth a retry lib in this dependency-light hook.
            _sleep_before_retry(retry_delay_s, retry_by)
            backoff_s = min(backoff_s * 2, _PERMISSION_RETRY_MAX_BACKOFF_S)


def _permission_hook_reauth(
    bridge_dir: Path, server_url: str, headers: dict[str, str], started_from: object
) -> Callable[[], dict[str, str] | None]:
    """
    Renew the permission hook's auth from the runner's refreshed header snapshot.

    The hook cannot mint a token itself (the runner keeps its credential from
    child processes), so a prompt parked past its token's lifetime takes the
    headers the runner last wrote to ``permission_hook.json``. It mints instead
    when the hook did not start from that snapshot, the snapshot is for another
    server, or it has not changed.

    :param bridge_dir: Bridge directory holding ``permission_hook.json``.
    :param server_url: Omnigent server URL the hook POSTs to.
    :param headers: Headers the hook started with.
    :param started_from: The snapshot those headers came from, or ``None`` when
        they did not come from ``permission_hook.json``; ``None`` always mints.
    :returns: A reauth callable for :func:`_post_hook_with_reattach`.
    """
    from omnigent.native.native_policy_hook import policy_hook_reauth

    mint = policy_hook_reauth(server_url, headers)
    seen = [started_from]

    def reauth() -> dict[str, str] | None:
        if started_from is None:
            return mint()
        config = read_permission_hook_config(bridge_dir)
        snapshot = config.get("ap_auth_headers")
        if (
            config.get("ap_server_url") == server_url
            and isinstance(snapshot, dict)
            and snapshot
            and snapshot != seen[0]
        ):
            seen[0] = snapshot
            fresh = {str(key): str(value) for key, value in snapshot.items()}
            _merge_identity_headers(fresh, server_url)
            return fresh
        return mint()

    return reauth


def _main_mcp_elicitation(argv: list[str]) -> int:
    """Forward an MCP elicitation to the session and return its verdict to Claude."""
    args = _parse_permission_args(argv)
    try:
        payload = json.loads(sys.stdin.read() or "{}")
    except json.JSONDecodeError:
        return 0
    if not isinstance(payload, dict):
        return 0
    if _payload_is_unencodable(payload):
        # Decline rather than raise: an encoding failure must not strand the
        # elicitation without a verdict.
        print(
            "omnigent claude elicitation hook: payload cannot be encoded; declining",
            file=sys.stderr,
        )
        sys.stdout.write(
            json.dumps(
                {"hookSpecificOutput": {"hookEventName": "Elicitation", "action": "decline"}}
            )
        )
        return 0
    bridge_dir = Path(args.bridge_dir)
    session_id = read_active_session_id(bridge_dir)
    config = read_permission_hook_config(bridge_dir)
    server_url = args.omnigent_server_url or config.get("ap_server_url")
    if not session_id or not isinstance(server_url, str) or not server_url:
        return 0
    headers = _parse_headers(args.omnigent_auth_headers_json)
    started_from: object = None
    if not headers:
        raw_headers = config.get("ap_auth_headers")
        if isinstance(raw_headers, dict):
            headers = {str(key): str(value) for key, value in raw_headers.items()}
            started_from = raw_headers
    _merge_identity_headers(headers, server_url)
    url = (
        f"{server_url.rstrip('/')}/v1/sessions/"
        f"{url_component(session_id)}/hooks/claude-elicitation"
    )
    response = _post_hook_with_reattach(
        url,
        headers,
        payload,
        "claude elicitation",
        reauth=_permission_hook_reauth(bridge_dir, server_url, headers, started_from),
        wait_marker=approval_wait_marker_path(session_id, bridge_dir=bridge_dir),
        resolved_url=f"{server_url.rstrip('/')}/v1/sessions/{url_component(session_id)}/events",
        wait_kind="mcp_elicitation",
    )
    if response is not None and response.content:
        sys.stdout.write(response.text)
    return 0


# A payload UTF-8 can't carry (a lone surrogate) makes the HTTP client raise before anything is
# sent, so the hook must deny instead of ending without a verdict.
_UNENCODABLE_TOOL_INPUT_MESSAGE = (
    "Omnigent denied this tool call: its input holds characters that cannot be sent for approval."
)


def _payload_is_unencodable(payload: object) -> bool:
    """
    Return whether httpx could not send a hook payload as a JSON body.

    Mirrors httpx's ``encode_json`` (``allow_nan=False``, UTF-8), so anything
    the POST would fail on is caught here and denied.

    :param payload: The parsed hook JSON, e.g. ``{"tool_input": {"command": "ls"}}``.
    :returns: ``True`` for a lone surrogate such as ``"\\ud800"`` or a
        non-finite number such as ``NaN`` anywhere in it.
    """
    # Shared with the relay, so both routes refuse the same pre-execution input.
    return json_value_is_unencodable(payload)


def _main_permission_request(argv: list[str]) -> int:
    """
    Forward one Claude ``PermissionRequest`` hook to the active Omnigent session.

    :param argv: CLI argv after the ``permission-request`` subcommand,
        e.g. ``["--bridge-dir", "/tmp/x", "--omnigent-server-url",
        "http://127.0.0.1:8787"]``.
    :returns: Process exit code. Returns ``0`` without a decision when no
        web verdict arrives (Omnigent rejected the request, was unreachable
        past the retry budget, or its wait expired), so Claude Code falls back
        to its terminal prompt; an ``AskUserQuestion`` is denied instead so
        Claude asks it in chat text.
    """
    args = _parse_permission_args(argv)
    raw = sys.stdin.read()
    try:
        payload = json.loads(raw or "{}")
    except json.JSONDecodeError as exc:
        print(f"omnigent claude permission hook: malformed JSON: {exc}", file=sys.stderr)
        return 0
    if not isinstance(payload, dict):
        print("omnigent claude permission hook: expected JSON object", file=sys.stderr)
        return 0
    bridge_dir = Path(args.bridge_dir)
    session_id = read_active_session_id(bridge_dir)
    if not session_id:
        print("omnigent claude permission hook: active session missing", file=sys.stderr)
        return 0
    config = read_permission_hook_config(bridge_dir)
    ap_server_url = args.omnigent_server_url or config.get("ap_server_url")
    if not isinstance(ap_server_url, str) or not ap_server_url:
        print("omnigent claude permission hook: Omnigent server URL missing", file=sys.stderr)
        return 0
    headers = _parse_headers(args.omnigent_auth_headers_json)
    started_from: object = None
    if not headers:
        raw_headers = config.get("ap_auth_headers")
        if isinstance(raw_headers, dict):
            headers = {str(key): str(value) for key, value in raw_headers.items()}
            started_from = raw_headers
    # A permission request raises a web elicitation that parks in the pod-local
    # registry on the replica holding this session's runner tunnel; an unkeyed
    # POST lands elsewhere and the approval is silently lost. Key from the
    # runner-env host_id (reads OMNIGENT_RUNNER_SLICE_KEY; workspace mount only).
    _merge_identity_headers(headers, ap_server_url)
    url = (
        f"{ap_server_url.rstrip('/')}/v1/sessions/"
        f"{url_component(session_id)}/hooks/permission-request"
    )
    if _payload_is_unencodable(payload):
        print(
            "omnigent claude permission hook: tool input cannot be encoded; denying",
            file=sys.stderr,
        )
        decision = {"behavior": "deny", "message": _UNENCODABLE_TOOL_INPUT_MESSAGE}
        sys.stdout.write(
            json.dumps(
                {
                    "hookSpecificOutput": {
                        "hookEventName": "PermissionRequest",
                        "decision": decision,
                    }
                }
            )
        )
        return 0
    is_question = payload.get("tool_name") == "AskUserQuestion"
    resp = _post_hook_with_reattach(
        url,
        headers,
        payload,
        "claude permission",
        reauth=_permission_hook_reauth(bridge_dir, ap_server_url, headers, started_from),
        wait_marker=approval_wait_marker_path(session_id, bridge_dir=bridge_dir),
        answer_window_s=(
            PRE_RESOLVED_ELICITATION_TTL_S - _QUESTION_ANSWER_WINDOW_MARGIN_S
            if is_question
            else None
        ),
        resolved_url=(
            f"{ap_server_url.rstrip('/')}/v1/sessions/{url_component(session_id)}/events"
        ),
        wait_kind="permission",
    )
    # Settled by the terminal's own answer: Claude is already past this prompt, so no decision.
    if resp is not None and resp.headers.get(RESOLVED_ELSEWHERE_HEADER):
        return 0
    # The server returns an empty 200 when the question wait expires.
    if resp is None or not resp.content:
        if is_question:
            decision = {"behavior": "deny", "message": _ASK_USER_QUESTION_UNAVAILABLE_MESSAGE}
            sys.stdout.write(
                json.dumps(
                    {
                        "hookSpecificOutput": {
                            "hookEventName": "PermissionRequest",
                            "decision": decision,
                        }
                    }
                )
            )
        return 0
    sys.stdout.write(resp.text)
    return 0


def _skip_httpx_cli_import() -> None:
    """
    Keep httpx from importing its command-line client, and with it rich and click.

    httpx imports ``httpx._main`` inside ``try/except ImportError``, so a
    placeholder without ``main`` gives it the fallback stub. The policy hook
    never runs that client, and Claude Code waits on the hook's imports.

    :returns: None.
    """
    if "httpx" not in sys.modules:
        sys.modules.setdefault("httpx._main", types.ModuleType("httpx._main"))


def _main_evaluate_policy(argv: list[str]) -> int:
    """
    Evaluate a Claude Code ``PreToolUse`` / ``PostToolUse`` /
    ``PostToolUseFailure`` / ``UserPromptSubmit`` hook against Omnigent
    policies.

    Reads the hook JSON payload from stdin, converts it into the
    proto-compatible ``EvaluationRequest`` schema (``PHASE_TOOL_CALL``
    for PreToolUse, ``PHASE_TOOL_RESULT`` for PostToolUse and
    PostToolUseFailure, ``PHASE_REQUEST`` for UserPromptSubmit), POSTs to
    ``/v1/sessions/{id}/policies/evaluate``, and converts the
    ``EvaluationResponse`` back into Claude Code's hook output format.

    For ``PreToolUse``, only the constraining ``POLICY_ACTION_DENY``
    verdict maps to a ``permissionDecision`` (``"deny"``); ASK is
    resolved server-side (the endpoint parks via ``_hold_native_ask_gate``
    and returns a hard ALLOW/DENY). ``POLICY_ACTION_ALLOW`` (the engine's
    default when no policy matches) emits no output — "no opinion" — so
    Claude's own permission prompt still fires and the
    ``PermissionRequest`` hook can route it to the web UI. See
    :func:`omnigent.native.native_policy_hook.evaluation_response_to_hook_output`.

    For ``UserPromptSubmit``, this is the request-phase gate for native
    sessions (the server-level ``_evaluate_input_policy`` skips native
    message events). A DENY emits top-level ``decision: "block"``, which
    drops the prompt before the model sees it; ASK is resolved
    server-side; ALLOW proceeds with no output.

    For ``PostToolUse`` and ``PostToolUseFailure``, policy denials are
    surfaced as ``additionalContext`` (Claude sees the warning but the
    tool result is already committed — these hooks are observational).

    Failure handling is phase-aware (mirroring the runner-side default
    from PR #163). Once the session is known to be governed (an active
    session id and a configured ``ap_server_url``) and the round-trip to
    ``/policies/evaluate`` cannot yield a usable verdict — the server is
    unreachable, returns non-2xx, or returns an empty / malformed body —
    a ``PreToolUse`` (``PHASE_TOOL_CALL``) call fails CLOSED with a
    ``deny`` (this hook is the sole enforcement point for native tools, so
    a transient outage must not silently let a gated call through), while
    ``UserPromptSubmit`` blocks and the tool-result hooks fail OPEN. Pre-evaluation
    conditions that mean the session simply is not governed — no active
    session, no ``ap_server_url``, an unparseable hook payload, or an
    ``mcp__omnigent__*`` tool already gated on the relay path — still
    return exit 0 with no output ("no opinion") so non-Omnigent tool
    calls are never blocked.

    :param argv: CLI argv after the ``evaluate-policy`` subcommand,
        e.g. ``["--bridge-dir", "/tmp/x"]``.
    :returns: Process exit code. Always ``0`` — blocking verdicts
        are expressed via the JSON output, not exit codes.
    """
    _skip_httpx_cli_import()
    from omnigent.native.native_policy_hook import (
        evaluation_response_to_hook_output,
        fail_ask_hook_output,
        fail_closed_hook_output,
        hook_payload_to_evaluation_request,
        is_request_encoding_failure,
        policy_hook_deadline,
        policy_hook_reauth,
        post_evaluate_with_retry,
        read_relay_policy_config,
        relay_policy_evaluate_url,
    )

    hook_started_at = time.time()
    args = _parse_evaluate_policy_args(argv)
    if args.hook_started_at is not None:
        hook_started_at = args.hook_started_at
    raw = sys.stdin.read()
    try:
        payload = json.loads(raw or "{}")
    except json.JSONDecodeError as exc:
        print(f"omnigent evaluate-policy hook: malformed JSON: {exc}", file=sys.stderr)
        return 0
    if not isinstance(payload, dict):
        print("omnigent evaluate-policy hook: expected JSON object", file=sys.stderr)
        return 0
    bridge_dir = Path(args.bridge_dir)
    from omnigent.native import policy_allow_cache

    # Read before the session identity: a session switch picks a new
    # generation, so an answer for the previous session opens no window.
    cache_generation = policy_allow_cache.generation(bridge_dir)
    session_id = read_active_session_id(bridge_dir)
    if not session_id:
        return 0

    hook_event = payload.get("hook_event_name", "")
    eval_request = hook_payload_to_evaluation_request(hook_event, payload)
    if eval_request is None:
        # Unrecognized hook event — no policy to evaluate.
        return 0

    # Stamp the live model from this session's statusLine capture.
    context = eval_request["event"]["context"]
    context["harness"] = "claude-native"
    status_model = read_claude_status_model(bridge_dir)
    if status_model:
        context["model"] = status_model

    def _fail_closed(detail: str | None = None) -> int:
        out = fail_ask_hook_output(hook_event, detail)
        if out is not None:
            sys.stdout.write(json.dumps(out))
        return 0

    # Result-phase events go on to post_evaluate_with_retry, which replaces lone surrogates,
    # so tool_result policies and state updates still see the result. Pre-execution input
    # that cannot be sent faithfully is denied here. Judged on the request, not the hook
    # payload: string arguments are decoded into it, and it drops fields such as transcript_path.
    if hook_event in ("PreToolUse", "UserPromptSubmit") and _payload_is_unencodable(eval_request):
        # Deny rather than ask: asking falls back to Claude Code's terminal prompt.
        out = fail_closed_hook_output(hook_event, "tool input cannot be encoded")
        if out is not None:
            sys.stdout.write(json.dumps(out))
        return 0

    # Prefer the relay; fall back to direct server call when relay not yet up.
    relay = read_relay_policy_config(bridge_dir)
    relay_trails = relay is not None and relay[2] != session_id
    if relay is not None and relay_trails:
        print(
            "omnigent evaluate-policy hook: skipping a relay that serves a previous "
            f"session (relay session {relay[2]}, current session {session_id})",
            file=sys.stderr,
        )
        relay = None
    if relay:
        relay_url, relay_token, _sid = relay
        url = relay_policy_evaluate_url(relay_url)
        headers: dict[str, str] = {
            "Content-Type": "application/json",
            "Authorization": f"Bearer {relay_token}",
        }
        reauth = None
    else:
        config = read_permission_hook_config(bridge_dir)
        ap_server_url = config.get("ap_server_url")
        if not isinstance(ap_server_url, str) or not ap_server_url:
            return _fail_closed(_TRAILING_RELAY_DETAIL) if relay_trails else 0
        headers = {}
        raw_headers = config.get("ap_auth_headers")
        if isinstance(raw_headers, dict):
            headers = {str(k): str(v) for k, v in raw_headers.items()}
        # This posts to the session's policy registry on the replica holding its
        # tunnel; key from the runner-env host_id so it isn't misrouted. (The
        # relay branch above targets a relay token URL, so it needs no key.)
        _merge_identity_headers(headers, ap_server_url)
        session_component = url_component(session_id)
        url = f"{ap_server_url.rstrip('/')}/v1/sessions/{session_component}/policies/evaluate"
        reauth = policy_hook_reauth(ap_server_url, headers)

    if relay:
        headers["X-Omnigent-Policy-Started-At"] = str(hook_started_at)
    requested_at = time.time()
    resp, api_error = post_evaluate_with_retry(
        url,
        headers,
        eval_request,
        _EVALUATE_POLICY_TIMEOUT_S,
        "evaluate-policy hook",
        reauth=reauth,
        absolute_deadline=policy_hook_deadline(_CLAUDE_POLICY_HOOK_TIMEOUT_S, hook_started_at),
    )
    if resp is None:
        if is_request_encoding_failure(api_error):
            # Deny outright, as for an unencodable payload above.
            out = fail_closed_hook_output(hook_event, api_error)
            if out is not None:
                sys.stdout.write(json.dumps(out))
            return 0
        return _fail_closed(api_error or (reauth.failure_reason if reauth else None))
    if not resp.content:
        print("omnigent evaluate-policy hook: empty Omnigent response", file=sys.stderr)
        return _fail_closed()

    try:
        eval_response = resp.json()
    except json.JSONDecodeError:
        print("omnigent evaluate-policy hook: malformed Omnigent response", file=sys.stderr)
        return _fail_closed()

    policy_allow_cache.record(bridge_dir, cache_generation, eval_response, requested_at)
    hook_output = evaluation_response_to_hook_output(hook_event, eval_response)
    if hook_output is not None:
        sys.stdout.write(json.dumps(hook_output))
    return 0


def _parse_args(argv: list[str]) -> argparse.Namespace:
    """
    Parse hook recorder arguments.

    :param argv: CLI argv excluding program name, e.g.
        ``["--bridge-dir", "/tmp/x"]``.
    :returns: Parsed argparse namespace.
    """
    parser = argparse.ArgumentParser(prog="python -m omnigent.harnesses.claude_native.hook")
    parser.add_argument("--bridge-dir", required=True)
    parser.add_argument("--conversation-url")
    parser.add_argument("--sandboxed-transcripts", action="store_true")
    return parser.parse_args(argv)


def _main_framework_context(
    argv: list[str], *, startup: bool = False, instructions_update: bool = False
) -> int:
    """Return persistent startup context or consume one pending prompt notice."""
    args = _parse_evaluate_policy_args(argv)
    payload = sys.stdin.read()
    filename = CLAUDE_STARTUP_CONTEXT_FILE if startup else CLAUDE_FRAMEWORK_CONTEXT_FILE
    if instructions_update:
        filename = CLAUDE_INSTRUCTIONS_UPDATE_FILE
    path = Path(args.bridge_dir) / filename
    prompt_path = Path(args.bridge_dir) / CLAUDE_FRAMEWORK_CONTEXT_PROMPT_FILE
    claimed_path = None
    try:
        if instructions_update:
            claimed = path.with_name(f"{path.name}.{secrets.token_hex(16)}.claimed")
            os.rename(path, claimed)
            claimed_path = path = claimed
        if startup:
            text = ""
            with contextlib.suppress(FileNotFoundError):
                text = path.read_text(encoding="utf-8")
            with contextlib.suppress(FileNotFoundError):
                current = (path.parent / CLAUDE_STARTUP_INSTRUCTIONS_UPDATE_FILE).read_text(
                    encoding="utf-8"
                )
                text = "\n\n".join(part for part in (current, text) if part)
        else:
            text = path.read_text(encoding="utf-8")
        if not startup:
            if not instructions_update and not _context_matches_prompt(prompt_path, payload):
                # Another prompt's context, e.g. one written after Claude queued this prompt.
                return 0
            if not instructions_update:
                path.unlink(missing_ok=True)
                prompt_path.unlink(missing_ok=True)
    except OSError:
        return 0
    finally:
        if claimed_path is not None:
            with contextlib.suppress(OSError):
                claimed_path.unlink(missing_ok=True)
    if text:
        sys.stdout.write(
            json.dumps(
                {
                    "hookSpecificOutput": {
                        "hookEventName": "SessionStart" if startup else "UserPromptSubmit",
                        "additionalContext": text,
                    }
                }
            )
        )
    return 0


def _context_matches_prompt(prompt_path: Path, payload: str) -> bool:
    """Whether pending context belongs to the prompt this hook is submitting.

    Context written without its prompt applies to whichever prompt comes next.
    """
    try:
        expected = prompt_path.read_text(encoding="utf-8")
    except FileNotFoundError:
        return True
    try:
        prompt = json.loads(payload).get("prompt")
    except (ValueError, AttributeError):
        return False
    return isinstance(prompt, str) and " ".join(prompt.split()) == " ".join(expected.split())


def _parse_evaluate_policy_args(argv: list[str]) -> argparse.Namespace:
    """
    Parse evaluate-policy hook arguments.

    :param argv: CLI argv excluding program name and subcommand.
    :returns: Parsed argparse namespace.
    """
    parser = argparse.ArgumentParser(
        prog="python -m omnigent.harnesses.claude_native.hook evaluate-policy"
    )
    parser.add_argument("--bridge-dir", required=True)
    parser.add_argument("--hook-started-at", type=float)
    return parser.parse_args(argv)


def _parse_permission_args(argv: list[str]) -> argparse.Namespace:
    """
    Parse permission hook forwarding arguments.

    :param argv: CLI argv excluding program name and subcommand.
    :returns: Parsed argparse namespace.
    """
    parser = argparse.ArgumentParser(
        prog="python -m omnigent.harnesses.claude_native.hook permission-request"
    )
    parser.add_argument("--bridge-dir", required=True)
    parser.add_argument("--omnigent-server-url")
    parser.add_argument("--omnigent-auth-headers-json")
    return parser.parse_args(argv)


def _parse_headers(raw: str | None) -> dict[str, str]:
    """
    Parse serialized Omnigent auth headers for the permission hook.

    :param raw: JSON object string, e.g.
        ``"{\"Authorization\": \"Bearer token\"}"``. ``None`` means no
        headers.
    :returns: Header dict with string keys and values.
    """
    if not raw:
        return {}
    try:
        parsed = json.loads(raw)
    except json.JSONDecodeError as exc:
        print(f"omnigent claude permission hook: bad headers JSON: {exc}", file=sys.stderr)
        return {}
    if not isinstance(parsed, dict):
        return {}
    return {str(key): str(value) for key, value in parsed.items()}


def _main_route_turn(argv: list[str]) -> int:
    """
    Route the model this session runs on, from its first real prompt.

    The in-harness half of first-message routing (see
    :mod:`omnigent.runner.turn_routing`), registered as an extra
    ``UserPromptSubmit`` command alongside the forwarder's status hook and
    the policy gate. On every prompt submit, in order:

    1. Fast skip on ``<bridge_dir>/turn_routing_done`` **when it names this
       session** — no output, no network. The authoritative gate is the
       endpoint's routing-decision check; this file only saves the round
       trip, and a ``/clear`` rotation hands the same bridge dir to a new
       conversation whose first message must still be able to route.
    2. POST ``{session_id, prompt, harness, model}`` to the advertised
       loopback ``route-turn`` endpoint. Claude's hook payload carries no
       model, so ``model`` is the live one from ``context.json`` (the
       statusLine snapshot) — never a config file, which reports the
       launch model.
    3. On a routed verdict: write the marker and BLOCK the prompt. The
       hook does **not** touch the model itself — the pane is frozen
       waiting on this very subprocess, so keystrokes sent from here would
       queue behind the block. The runner replays the prompt through the
       normal turn path, which applies the routed model under the pane's
       inject lock and then delivers the text.

    Fails open everywhere: an absent advertisement, an unreachable
    endpoint or an unroutable verdict all exit ``0`` with no output, and
    the prompt runs untouched on the current model.

    :param argv: CLI argv after the ``route-turn`` subcommand, e.g.
        ``["--bridge-dir", "/tmp/x", "--harness", "claude-native"]``.
    :returns: Process exit code. Always ``0`` — the block is expressed via
        the JSON on stdout, never via the exit code.
    """
    from omnigent.runner.turn_routing import (
        ADVERTISEMENT_FILE,
        HOOK_REQUEST_TIMEOUT_S,
        ROUTE_PATH_TEMPLATE,
        turn_routing_marker_present,
    )

    parser = argparse.ArgumentParser(
        prog="python -m omnigent.harnesses.claude_native.hook route-turn"
    )
    parser.add_argument("--bridge-dir", required=True)
    parser.add_argument("--harness", default="claude-native")
    args = parser.parse_args(argv)
    bridge_dir = Path(args.bridge_dir)

    try:
        payload = json.loads(sys.stdin.read() or "{}")
    except json.JSONDecodeError:
        return 0
    if not isinstance(payload, dict):
        return 0
    prompt = payload.get("prompt")
    if not isinstance(prompt, str) or not prompt.strip():
        return 0

    from omnigent.inner.hook_scripts.subagent_router import read_router_endpoint

    endpoint = read_router_endpoint(bridge_dir, filename=ADVERTISEMENT_FILE)
    if endpoint is None:
        return 0
    # The bridge's ACTIVE session wins over the advertisement's, which is
    # written once at launch and goes stale the moment ``/clear`` re-keys this
    # pane onto a new conversation. Same source the permission hook reads for
    # the same reason — approvals and routing both have to follow rotations.
    # Reading the stale id instead made the new conversation ask (and skip) as
    # the superseded one.
    session_id = read_active_session_id(bridge_dir) or endpoint.session_id
    if not session_id:
        return 0

    # The marker is checked here, after the session id is known, because it is
    # scoped to a session: a ``/clear`` rotation hands this same bridge dir to
    # a NEW conversation, whose first message must still be able to route.
    # Still zero network on the fast path.
    if turn_routing_marker_present(bridge_dir, session_id):
        return 0

    body = {
        "harness": args.harness,
        "prompt": prompt,
        # Claude's payload has no turn id the runner could match a replay
        # against, and a blocked prompt starts no turn at all.
        "turn_id": None,
        "model": read_claude_status_model(bridge_dir),
    }
    url = endpoint.url + ROUTE_PATH_TEMPLATE.format(session_id=url_component(session_id))
    decision = _route_turn_post(url, endpoint.token, body, HOOK_REQUEST_TIMEOUT_S)
    if decision is None:
        return 0
    model = decision.get("model")
    if decision.get("action") != "route" or not isinstance(model, str) or not model:
        if decision.get("terminal"):
            # Nothing will route this session again, so stop asking. Covers the
            # no-op verdict too (the pick equals the live model): terminal and
            # unblocking, so the prompt runs where it already was.
            _write_turn_routing_marker(bridge_dir, session_id, decision)
        return 0
    # The marker is what tells the runner "this prompt was dropped, you owe
    # it a replay", so a marker we could not write means we must not block.
    if not _write_turn_routing_marker(bridge_dir, session_id, decision):
        return 0
    sys.stdout.write(
        json.dumps(
            {
                "decision": "block",
                "reason": f"Smart Routing selected {model}; rerunning your message on it.",
            }
        )
    )
    sys.stdout.flush()
    return 0


def _write_turn_routing_marker(
    bridge_dir: Path, session_id: str, decision: dict[str, object]
) -> bool:
    """
    Write the session-scoped turn-routing marker file.

    :param bridge_dir: Native Claude bridge directory.
    :param session_id: Session the verdict belongs to — the conversation a
        later ``/clear`` rotation creates must not fast-skip on it.
    :param decision: The verdict, for its ``decision_id``.
    :returns: ``True`` when the marker is on disk.
    """
    from omnigent.runner.turn_routing import write_turn_routing_marker

    decision_id = decision.get("decision_id")
    if write_turn_routing_marker(
        bridge_dir,
        session_id=session_id,
        decision_id=decision_id if isinstance(decision_id, str) else None,
    ):
        return True
    print(
        "omnigent claude route-turn hook: could not write the turn marker",
        file=sys.stderr,
    )
    return False


def _route_turn_post(
    url: str,
    token: str,
    body: dict[str, object],
    timeout: float,
) -> dict[str, object] | None:
    """
    POST one JSON body to the loopback ``route-turn`` endpoint.

    Uses :mod:`urllib` rather than the module's ``httpx`` import so the
    call stays available to a ``python -I`` hook whose interpreter may not
    resolve site packages the same way the CLI's does.

    :param url: Fully-qualified loopback URL.
    :param token: Bearer token from the advertisement.
    :param body: Request body.
    :param timeout: Socket timeout in seconds.
    :returns: The decoded response object, or ``None`` on any transport or
        decode failure (callers treat that as "allow unrouted").
    """
    import urllib.error
    import urllib.request

    req = urllib.request.Request(
        url,
        data=json.dumps(body).encode("utf-8"),
        headers={"Content-Type": "application/json", "Authorization": f"Bearer {token}"},
        method="POST",
    )
    try:
        with urllib.request.urlopen(req, timeout=timeout) as resp:
            decoded = json.loads(resp.read().decode("utf-8"))
    except (urllib.error.URLError, OSError, ValueError, TimeoutError):
        return None
    return decoded if isinstance(decoded, dict) else None


# Claude Code waits on these on every tool call and prompt.
_FAST_EXIT_SUBCOMMANDS = frozenset({"evaluate-policy", "pre-tool-use"})


def _exit_without_teardown(code: int) -> NoReturn:
    """
    Finalize as the interpreter would, then leave before module teardown.

    Claude Code blocks on the policy hook until its process exits, and tearing
    down the modules it imported costs tens of milliseconds on every tool call.
    This runs the ``threading`` exit callbacks and joins non-daemon threads,
    then runs the ``atexit`` callbacks, in the interpreter's own order (as
    CPython 3.13's forked multiprocessing children do), so pending writes and
    exit work still finish. Only object finalizers that run during module
    teardown are skipped.

    :param code: Process exit code, e.g. ``0``.
    """
    sys.stdout.flush()
    sys.stderr.flush()
    threading._shutdown()  # type: ignore[attr-defined]  # private, as in multiprocessing
    atexit._run_exitfuncs()
    sys.stdout.flush()
    sys.stderr.flush()
    os._exit(code)


if __name__ == "__main__":
    exit_code = main()
    if sys.argv[1:2] and sys.argv[1] in _FAST_EXIT_SUBCOMMANDS:
        _exit_without_teardown(exit_code)
    raise SystemExit(exit_code)
