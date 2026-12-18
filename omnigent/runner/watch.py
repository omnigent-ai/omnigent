"""
Runner-side execution for ``sys_watch_set`` and ``sys_watch_cancel``.

Each active watcher runs as an ``asyncio.Task`` registered in the runner's
session timer registry (``omnigent.runner.app.register_timer``), so watchers
automatically inherit session-close and runner-shutdown cleanup. While the
checked condition remains unchanged, zero messages are posted to the server
and zero LLM turns run.

Captured command output (stdout on trigger, stderr on failure) is never
embedded verbatim in the hidden ``role="user"`` wake notice; it is delivered
through the session's ``sys_read_inbox`` queue explicitly marked as untrusted
command output, while the wake notice carries only generated metadata.

Wake delivery is best-effort: ``_post_watch_wake`` waits out HTTP 429 rate
limits up to ``_WATCH_WAKE_RATE_LIMIT_BUDGET_S`` and logs other delivery
failures, while one-shot watchers still finish after firing.
"""

from __future__ import annotations

import asyncio
import codecs
import contextlib
import hashlib
import json
import logging
import os
import signal
import time
import uuid
from dataclasses import dataclass
from pathlib import Path
from typing import Any

import httpx

from omnigent.inner._proc import remember_process_group
from omnigent.inner._subprocess_lifecycle import (
    close_subprocess_transport,
    terminate_subprocess,
)
from omnigent.runner.bounded_queue import INBOX_CAP, bounded_put
from omnigent.runner.identity import strip_runner_auth_secrets
from omnigent.tools.builtins.watch import (
    MAX_WATCH_OUTPUT_CHARS,
    WatchConfig,
    validate_watch_set_args,
)
from omnigent.util.http_retry import wait_out_rate_limits

_logger = logging.getLogger(__name__)

MAX_WATCHERS_PER_SESSION = 16
MAX_WATCH_STREAM_BYTES = 1_048_576  # 1 MiB hard cap per stream per check
_STREAM_CHUNK_BYTES = 8_192
_WATCH_WAKE_RATE_LIMIT_BUDGET_S = 120.0
_REAP_SIGTERM_GRACE_S = 0.2
_REAP_WAIT_TIMEOUT_S = 2.0
_WATCH_ID_PREFIX = "watch_"

# Module-level time/sleep hooks so tests can drive external clocks without
# mutating global ``asyncio`` or ``time`` modules or lowering production bounds.
_sleep = asyncio.sleep
_monotonic = time.monotonic


@dataclass(frozen=True)
class _StreamCapture:
    """Bounded preview plus incremental SHA-256 digest of a subprocess stream."""

    preview: str
    digest: str
    total_chars: int
    preview_truncated: bool = False
    overflowed: bool = False


@dataclass(frozen=True)
class _CheckResult:
    """Outcome of one runner-side check command execution."""

    returncode: int | None
    stdout: _StreamCapture
    stderr: _StreamCapture
    error: str | None = None


def _digest(text: str) -> str:
    """Return a stable SHA-256 hex digest of normalized command text."""
    return hashlib.sha256(text.strip().encode("utf-8", errors="replace")).hexdigest()


def _format_preview(capture: _StreamCapture, limit: int = MAX_WATCH_OUTPUT_CHARS) -> str:
    """Render a bounded preview string with a truncation notice only when actually clipped."""
    text = capture.preview.strip()
    clipped = capture.preview_truncated
    if len(text) > limit:
        text = text[:limit]
        clipped = True
    if clipped:
        extra = max(capture.total_chars - len(capture.preview), 0)
        return f"{text}\n... [truncated {extra} chars]"
    return text


async def _terminate_and_reap(proc: asyncio.subprocess.Process) -> None:
    """Terminate the owned process group (even if the shell leader exited) and close transport."""
    try:
        await terminate_subprocess(
            proc,
            terminate_timeout=_REAP_SIGTERM_GRACE_S,
            kill_timeout=_REAP_WAIT_TIMEOUT_S,
            label="watch-check",
        )
        # If the leader exited before remember_process_group could observe it,
        # its PID is still the isolated session/process-group ID on POSIX.
        if os.name == "posix" and proc.pid > 1 and proc.pid != os.getpgrp():
            with contextlib.suppress(ProcessLookupError, PermissionError):
                os.killpg(proc.pid, signal.SIGKILL)
    finally:
        close_subprocess_transport(proc)


async def _read_bounded_stream(
    stream: Any,
    *,
    max_preview_chars: int,
    max_bytes: int,
) -> _StreamCapture:
    """Read a pipe in chunks with incremental UTF-8 decoding and SHA-256 hashing."""
    if stream is None:
        return _StreamCapture(preview="", digest=_digest(""), total_chars=0)

    decoder = codecs.getincrementaldecoder("utf-8")(errors="replace")
    hasher = hashlib.sha256()
    seen_non_ws = False
    pending_ws: list[str] = []
    preview_parts: list[str] = []
    preview_len = 0
    total_chars = 0
    total_bytes = 0
    preview_truncated = False

    def _consume_text(text: str) -> None:
        nonlocal seen_non_ws, preview_len, total_chars, preview_truncated
        if not text:
            return
        total_chars += len(text)
        if preview_len < max_preview_chars:
            take = text[: max_preview_chars - preview_len]
            preview_parts.append(take)
            preview_len += len(take)
            if len(take) < len(text):
                preview_truncated = True
        else:
            preview_truncated = True

        if not seen_non_ws:
            stripped_left = text.lstrip()
            if not stripped_left:
                return
            seen_non_ws = True
            text = stripped_left

        stripped_right = text.rstrip()
        if not stripped_right:
            pending_ws.append(text)
        else:
            if pending_ws:
                hasher.update("".join(pending_ws).encode("utf-8", errors="replace"))
                pending_ws.clear()
            hasher.update(stripped_right.encode("utf-8", errors="replace"))
            trailing = text[len(stripped_right) :]
            if trailing:
                pending_ws.append(trailing)

    while True:
        chunk = await stream.read(_STREAM_CHUNK_BYTES)
        if not chunk:
            break
        total_bytes += len(chunk)
        if total_bytes > max_bytes:
            return _StreamCapture(
                preview="".join(preview_parts),
                digest="",
                total_chars=total_chars,
                preview_truncated=True,
                overflowed=True,
            )
        _consume_text(decoder.decode(chunk, final=False))

    _consume_text(decoder.decode(b"", final=True))

    return _StreamCapture(
        preview="".join(preview_parts),
        digest=hasher.hexdigest(),
        total_chars=total_chars,
        preview_truncated=preview_truncated,
    )


def _has_unsandboxed_host_command_authority(agent_spec: object) -> bool:
    """
    Return True only when the session has positively established host-command authority.

    Missing specs, container sandboxes, terminal-only confinement, and
    default-resolved OS sandboxes (``os_env.sandbox is None``) all fail closed.
    """
    if agent_spec is None:
        return False

    spec_sandbox = getattr(agent_spec, "sandbox", None)
    if spec_sandbox is not None and (
        getattr(spec_sandbox, "container_image", None)
        or getattr(spec_sandbox, "docker_image", None)
    ):
        return False

    os_env = getattr(agent_spec, "os_env", None)
    if os_env is not None:
        os_sandbox = getattr(os_env, "sandbox", None)
        return os_sandbox is not None and getattr(os_sandbox, "type", None) == "none"

    if getattr(agent_spec, "terminals", None):
        return False

    return False


WATCH_APPROVAL_CHECKED_HEADER = "X-Omnigent-Watch-Approval-Checked"


async def _authorize_watch_registration(
    server_client: httpx.AsyncClient,
    conversation_id: str,
    args: dict[str, Any],
) -> str | None:
    """
    Authorize ``sys_watch_set`` directly against the server's policy evaluator.

    Binds authorization to the exact ``POST /v1/sessions/{id}/policies/evaluate``
    response so a rolling deployment with mixed older and newer server replicas
    cannot allow watch registration via an older evaluator plus a separate
    newer ``/v1/info`` probe.

    :returns: ``None`` when authorized by a watch-aware evaluator, otherwise a
        fail-closed error message.
    """
    url = f"/v1/sessions/{conversation_id}/policies/evaluate"
    body = {
        "event": {
            "type": "PHASE_TOOL_CALL",
            "data": {"name": "sys_watch_set", "arguments": args},
        }
    }
    try:
        resp = await wait_out_rate_limits(
            lambda: server_client.post(url, json=body, timeout=30.0),
        )
        resp.raise_for_status()
        payload = resp.json()
    except (httpx.HTTPError, ValueError):
        return (
            "failed to verify watch authorization with the server policy evaluator; "
            "watcher was not registered"
        )

    if resp.headers.get(WATCH_APPROVAL_CHECKED_HEADER.lower()) != "1":
        return (
            "the policy evaluator that processed sys_watch_set does not support "
            "watch approval; upgrade the server before using sys_watch_set"
        )

    verdict = payload.get("result") if isinstance(payload, dict) else None
    if verdict in ("POLICY_ACTION_ALLOW", "ALLOW"):
        return None
    reason = payload.get("reason") if isinstance(payload, dict) else None
    detail = f": {reason}" if isinstance(reason, str) and reason else ""
    return f"sys_watch_set was not approved by session policy ({verdict}){detail}"


async def _run_check_command(
    command: str,
    *,
    timeout_seconds: float,
    cwd: str | Path | None,
) -> _CheckResult:
    """
    Run one check command in its own process group with scrubbed runner env.

    Terminates and reaps the entire process tree on normal completion (so
    detached descendants cannot leak), timeout, stream overflow, or task
    cancellation.
    """
    empty = _StreamCapture(preview="", digest=_digest(""), total_chars=0)
    child_env = strip_runner_auth_secrets(os.environ)

    try:
        proc = await asyncio.create_subprocess_shell(
            command,
            stdout=asyncio.subprocess.PIPE,
            stderr=asyncio.subprocess.PIPE,
            cwd=cwd,
            env=child_env,
            start_new_session=(os.name == "posix"),
        )
    except (OSError, ValueError, UnicodeEncodeError) as exc:
        return _CheckResult(
            returncode=None,
            stdout=empty,
            stderr=empty,
            error=f"failed to launch command: {exc}",
        )
    remember_process_group(proc)

    async def _collect() -> tuple[_StreamCapture, _StreamCapture, int | None]:
        out_task = asyncio.create_task(
            _read_bounded_stream(
                proc.stdout,
                max_preview_chars=MAX_WATCH_OUTPUT_CHARS,
                max_bytes=MAX_WATCH_STREAM_BYTES,
            )
        )
        err_task = asyncio.create_task(
            _read_bounded_stream(
                proc.stderr,
                max_preview_chars=1024,
                max_bytes=MAX_WATCH_STREAM_BYTES,
            )
        )
        try:
            done, pending = await asyncio.wait(
                {out_task, err_task},
                return_when=asyncio.FIRST_COMPLETED,
            )
            # If the first stream to finish overflowed, stop the process and
            # sibling reader immediately instead of waiting on the other pipe.
            if any(t.result().overflowed for t in done):
                for p in pending:
                    p.cancel()
                await _terminate_and_reap(proc)
                for p in pending:
                    with contextlib.suppress(asyncio.CancelledError, Exception):
                        await p
                out_cap = out_task.result() if out_task in done else empty
                err_cap = err_task.result() if err_task in done else empty
                return out_cap, err_cap, None

            if pending:
                await asyncio.wait(pending)
            out_cap = out_task.result()
            err_cap = err_task.result()
            if out_cap.overflowed or err_cap.overflowed:
                await _terminate_and_reap(proc)
                return out_cap, err_cap, None
            rc = await proc.wait()
            # Sweep the owned process group even on normal exit so detached
            # descendants that redirected stdio cannot accumulate across ticks.
            await _terminate_and_reap(proc)
            return out_cap, err_cap, rc
        except asyncio.CancelledError:
            for t in (out_task, err_task):
                if not t.done():
                    t.cancel()
            for t in (out_task, err_task):
                with contextlib.suppress(asyncio.CancelledError, Exception):
                    await t
            raise

    try:
        out_cap, err_cap, rc = await asyncio.wait_for(_collect(), timeout=timeout_seconds)
    except TimeoutError:
        await _terminate_and_reap(proc)
        return _CheckResult(
            returncode=None,
            stdout=empty,
            stderr=empty,
            error=f"check timed out after {timeout_seconds:g}s",
        )
    except asyncio.CancelledError:
        await _terminate_and_reap(proc)
        raise

    if out_cap.overflowed or err_cap.overflowed:
        return _CheckResult(
            returncode=None,
            stdout=out_cap,
            stderr=err_cap,
            error=f"output exceeded {MAX_WATCH_STREAM_BYTES} byte limit",
        )

    return _CheckResult(returncode=rc, stdout=out_cap, stderr=err_cap)


def _deliver_untrusted_output_to_inbox(
    session_inbox: asyncio.Queue[dict[str, Any]] | None,
    *,
    conversation_id: str,
    watch_id: str,
    event: str,
    exit_code: int | None,
    untrusted_stdout: str | None = None,
    untrusted_stderr: str | None = None,
    error: str | None = None,
) -> bool:
    """Enqueue captured command output via ``sys_read_inbox`` marked as untrusted data."""
    if session_inbox is None:
        return False
    payload: dict[str, Any] = {
        "watch_id": watch_id,
        "event": event,
        "trust_level": "untrusted_command_output",
        "exit_code": exit_code,
    }
    if untrusted_stdout is not None:
        payload["untrusted_stdout"] = untrusted_stdout
    if untrusted_stderr is not None:
        payload["untrusted_stderr"] = untrusted_stderr
    if error is not None:
        payload["error"] = error
    from omnigent.runner import subagent_work as _subagent_work

    bounded_put(
        session_inbox,
        {
            "handle_id": watch_id,
            "tool_name": "sys_watch_set",
            "status": event,
            "untrusted_command_output": True,
            "output": json.dumps(payload),
        },
        cap=INBOX_CAP,
        what="watch inbox",
        session_id=conversation_id,
        on_evict=_subagent_work.release_evicted_subagent_completion,
    )
    return True


async def _post_watch_wake(
    *,
    server_client: httpx.AsyncClient,
    conversation_id: str,
    watch_id: str,
    event: str,
    note: str | None,
    metadata_lines: list[str] | None = None,
) -> None:
    """Post a metadata-only hidden wake notice into the watched session (best-effort)."""
    lines = [f"[System: watch {watch_id} {event}]"]
    if note:
        lines.append(f"note: {note!r}")
    if metadata_lines:
        lines.extend(metadata_lines)
    wake = {
        "type": "message",
        "data": {
            "role": "user",
            "is_meta": True,
            "content": [{"type": "input_text", "text": "\n".join(lines)}],
        },
    }
    url = f"/v1/sessions/{conversation_id}/events"
    try:
        resp = await wait_out_rate_limits(
            lambda wake=wake: server_client.post(url, json=wake, timeout=30.0),
            budget_s=_WATCH_WAKE_RATE_LIMIT_BUDGET_S,
        )
        if resp.status_code == 429:
            _logger.error(
                "Watch %s %s, but %s stayed rate limited past the retry budget",
                watch_id,
                event,
                conversation_id,
                extra={"session_id": conversation_id, "watch_id": watch_id},
            )
            return
        resp.raise_for_status()
    except (TimeoutError, httpx.HTTPError, ValueError):
        _logger.warning(
            "Watch %s wake persist failed for %s",
            watch_id,
            conversation_id,
            exc_info=True,
            extra={"session_id": conversation_id, "watch_id": watch_id},
        )


async def _notify_expired(
    *,
    server_client: httpx.AsyncClient,
    conversation_id: str,
    watch_id: str,
    config: WatchConfig,
) -> None:
    """Deliver a metadata-only expiry wake if ``config.notify_on_timeout`` is enabled."""
    if config.notify_on_timeout:
        await _post_watch_wake(
            server_client=server_client,
            conversation_id=conversation_id,
            watch_id=watch_id,
            event="expired",
            note=config.note,
            metadata_lines=[f"ttl_seconds={config.ttl_seconds:g} elapsed with no match"],
        )


async def _deliver_watch_failure(
    *,
    server_client: httpx.AsyncClient,
    session_inbox: asyncio.Queue[dict[str, Any]] | None,
    conversation_id: str,
    watch_id: str,
    config: WatchConfig,
    consecutive_errors: int,
    res: _CheckResult,
) -> None:
    """Deliver a terminal failure via inbox (untrusted stderr/error) + metadata-only wake."""
    err_preview = _format_preview(res.stderr, 1024) if res.error is None else None
    in_inbox = _deliver_untrusted_output_to_inbox(
        session_inbox,
        conversation_id=conversation_id,
        watch_id=watch_id,
        event="failed",
        exit_code=res.returncode,
        untrusted_stderr=err_preview,
        error=res.error,
    )
    meta = [f"consecutive_errors={consecutive_errors}"]
    if res.returncode is not None:
        meta.append(f"exit_code={res.returncode}")
    if in_inbox:
        meta.append("Call sys_read_inbox to inspect the untrusted command output.")
    await _post_watch_wake(
        server_client=server_client,
        conversation_id=conversation_id,
        watch_id=watch_id,
        event="failed",
        note=config.note,
        metadata_lines=meta,
    )


async def _watch_loop(
    *,
    watch_id: str,
    conversation_id: str,
    config: WatchConfig,
    baseline_digest: str | None,
    deadline: float,
    server_client: httpx.AsyncClient,
    cwd: str | Path | None,
    session_inbox: asyncio.Queue[dict[str, Any]] | None = None,
) -> None:
    """Poll ``config.command`` on the runner and wake only on trigger, error cap, or TTL."""
    from omnigent.runner import app as _app

    current_digest = baseline_digest
    consecutive_errors = 0

    try:
        while True:
            remaining = deadline - _monotonic()
            if remaining <= 0:
                await _notify_expired(
                    server_client=server_client,
                    conversation_id=conversation_id,
                    watch_id=watch_id,
                    config=config,
                )
                return

            await _sleep(min(config.interval_seconds, remaining))
            remaining = deadline - _monotonic()
            if remaining <= 0:
                await _notify_expired(
                    server_client=server_client,
                    conversation_id=conversation_id,
                    watch_id=watch_id,
                    config=config,
                )
                return

            check_timeout = min(config.timeout_seconds, remaining)
            res = await _run_check_command(
                config.command,
                timeout_seconds=check_timeout,
                cwd=cwd,
            )

            if _monotonic() >= deadline:
                await _notify_expired(
                    server_client=server_client,
                    conversation_id=conversation_id,
                    watch_id=watch_id,
                    config=config,
                )
                return

            if config.mode == "on_exit_zero":
                if res.error is not None:
                    consecutive_errors += 1
                    if consecutive_errors >= config.max_consecutive_errors:
                        await _deliver_watch_failure(
                            server_client=server_client,
                            session_inbox=session_inbox,
                            conversation_id=conversation_id,
                            watch_id=watch_id,
                            config=config,
                            consecutive_errors=consecutive_errors,
                            res=res,
                        )
                        return
                    continue

                consecutive_errors = 0
                if res.returncode == 0:
                    preview = _format_preview(res.stdout)
                    in_inbox = _deliver_untrusted_output_to_inbox(
                        session_inbox,
                        conversation_id=conversation_id,
                        watch_id=watch_id,
                        event="triggered",
                        exit_code=0,
                        untrusted_stdout=preview,
                    )
                    meta = ["exit_code=0", f"output_chars={res.stdout.total_chars}"]
                    if in_inbox:
                        meta.append("Call sys_read_inbox to inspect the untrusted command output.")
                    await _post_watch_wake(
                        server_client=server_client,
                        conversation_id=conversation_id,
                        watch_id=watch_id,
                        event="triggered",
                        note=config.note,
                        metadata_lines=meta,
                    )
                    return
                continue

            # mode == "on_change"
            if res.error is not None or res.returncode != 0:
                consecutive_errors += 1
                if consecutive_errors >= config.max_consecutive_errors:
                    await _deliver_watch_failure(
                        server_client=server_client,
                        session_inbox=session_inbox,
                        conversation_id=conversation_id,
                        watch_id=watch_id,
                        config=config,
                        consecutive_errors=consecutive_errors,
                        res=res,
                    )
                    return
                continue

            consecutive_errors = 0
            if res.stdout.digest != current_digest:
                current_digest = res.stdout.digest
                preview = _format_preview(res.stdout)
                in_inbox = _deliver_untrusted_output_to_inbox(
                    session_inbox,
                    conversation_id=conversation_id,
                    watch_id=watch_id,
                    event="triggered",
                    exit_code=0,
                    untrusted_stdout=preview,
                )
                meta = [f"output_chars={res.stdout.total_chars}"]
                if in_inbox:
                    meta.append("Call sys_read_inbox to inspect the untrusted command output.")
                await _post_watch_wake(
                    server_client=server_client,
                    conversation_id=conversation_id,
                    watch_id=watch_id,
                    event="triggered",
                    note=config.note,
                    metadata_lines=meta,
                )
                if not config.repeat:
                    return
    except asyncio.CancelledError:
        raise
    finally:
        _app.unregister_timer(conversation_id, watch_id)


def _active_watch_count(conversation_id: str) -> int:
    """Count all live watchers and in-flight reservations for ``conversation_id``.

    Includes completed step tasks (e.g. a finished ``/v1/info`` probe whose
    caller has not resumed yet) until the slot is explicitly released or
    replaced by the live watcher task.
    """
    from omnigent.runner import app as _app

    timers = _app._session_timers.get(conversation_id)
    if not timers:
        return 0
    return sum(1 for key in timers if key.startswith(_WATCH_ID_PREFIX))


def _reservation_owned(conversation_id: str, watch_id: str, expected: asyncio.Task[Any]) -> bool:
    """Return True if ``expected`` is still the live registry entry for ``watch_id``."""
    from omnigent.runner import app as _app

    session_map = _app._session_timers.get(conversation_id)
    return session_map is not None and session_map.get(watch_id) is expected


def _unregister_if_owned(conversation_id: str, watch_id: str, expected: asyncio.Task[Any]) -> None:
    """Remove ``watch_id`` only if ``expected`` still owns the slot."""
    from omnigent.runner import app as _app

    if _reservation_owned(conversation_id, watch_id, expected):
        _app.unregister_timer(conversation_id, watch_id)


async def _await_owned_step(
    conversation_id: str,
    watch_id: str,
    step_task: asyncio.Task[Any],
    *,
    cancel_error: str,
) -> tuple[Any, str | None]:
    """
    Await a registered step task, propagating caller cancellation cleanly.

    If the calling task itself is being cancelled (e.g. ``asyncio.wait_for``
    or parent cancellation), cancels ``step_task``, cleans up the reservation,
    and re-raises ``CancelledError``. If only ``step_task`` was cancelled
    independently (e.g. session deletion or ``sys_watch_cancel``), returns an
    error string instead.
    """
    try:
        result = await step_task
    except asyncio.CancelledError:
        if not step_task.done():
            step_task.cancel()
            with contextlib.suppress(asyncio.CancelledError, Exception):
                await step_task
        _unregister_if_owned(conversation_id, watch_id, step_task)
        current = asyncio.current_task()
        if current is not None and current.cancelling() > 0:
            raise
        return None, cancel_error

    if not _reservation_owned(conversation_id, watch_id, step_task):
        return None, "session closed or watcher cancelled during registration"
    return result, None


async def execute_watch_set(
    args: dict[str, Any],
    *,
    server_client: httpx.AsyncClient | None = None,
    conversation_id: str | None = None,
    runner_workspace: str | Path | None = None,
    agent_spec: object = None,
    session_inbox: asyncio.Queue[dict[str, Any]] | None = None,
) -> str:
    """
    Register a runner-side watcher for ``conversation_id``.

    Reserves watcher capacity and session-teardown ownership BEFORE the first
    ``await`` (including the ``/v1/info`` capability probe and any automatic
    baseline capture), so session deletion during registration cannot recreate
    the deleted session's timer map or leave an orphaned watcher running.
    """
    from omnigent.runner import app as _app

    validated = validate_watch_set_args(args)
    if isinstance(validated, str):
        return json.dumps({"error": validated})
    if server_client is None or conversation_id is None:
        return json.dumps({"error": "sys_watch_set requires server_client and conversation_id"})
    if session_inbox is None:
        return json.dumps(
            {
                "error": (
                    "sys_watch_set requires an active session inbox "
                    "(enable async tools so sys_read_inbox is available)"
                )
            }
        )

    if not _has_unsandboxed_host_command_authority(agent_spec):
        return json.dumps(
            {
                "error": (
                    "sys_watch_set requires unsandboxed host-command authority "
                    "(an explicit os_env.sandbox.type='none')"
                )
            }
        )

    if _active_watch_count(conversation_id) >= MAX_WATCHERS_PER_SESSION:
        return json.dumps(
            {
                "error": (
                    f"session already has {MAX_WATCHERS_PER_SESSION} active watchers; "
                    "cancel one with sys_watch_cancel first"
                )
            }
        )

    deadline = _monotonic() + validated.ttl_seconds
    watch_id = f"{_WATCH_ID_PREFIX}{uuid.uuid4().hex}"

    # Reserve ownership BEFORE the first await (the policy authorization call).
    auth_error: list[str | None] = [None]

    async def _run_auth() -> None:
        auth_error[0] = await _authorize_watch_registration(server_client, conversation_id, args)

    auth_task: asyncio.Task[None] = asyncio.create_task(
        _run_auth(),
        name=f"watch-auth-{watch_id}",
    )
    _app.register_timer(conversation_id, watch_id, auth_task)
    _, step_err = await _await_owned_step(
        conversation_id,
        watch_id,
        auth_task,
        cancel_error="session closed or watcher cancelled during authorization check",
    )
    if step_err is not None:
        return json.dumps({"error": step_err})
    if auth_error[0] is not None:
        _unregister_if_owned(conversation_id, watch_id, auth_task)
        return json.dumps({"error": auth_error[0]})
    if _monotonic() >= deadline:
        _unregister_if_owned(conversation_id, watch_id, auth_task)
        return json.dumps({"error": "watcher registration exceeded ttl_seconds"})

    baseline_digest: str | None = None
    if validated.mode == "on_change":
        if validated.baseline is not None:
            baseline_digest = _digest(validated.baseline)
        else:
            remaining = deadline - _monotonic()
            if remaining <= 0:
                _unregister_if_owned(conversation_id, watch_id, auth_task)
                return json.dumps({"error": "initial baseline check exceeded ttl_seconds"})
            baseline_timeout = min(validated.timeout_seconds, remaining)
            baseline_result: list[_CheckResult | None] = [None]

            async def _run_baseline() -> None:
                baseline_result[0] = await _run_check_command(
                    validated.command,
                    timeout_seconds=baseline_timeout,
                    cwd=runner_workspace,
                )

            baseline_task: asyncio.Task[None] = asyncio.create_task(
                _run_baseline(),
                name=f"watch-baseline-{watch_id}",
            )
            _app.register_timer(conversation_id, watch_id, baseline_task)
            _, base_err = await _await_owned_step(
                conversation_id,
                watch_id,
                baseline_task,
                cancel_error="watcher registration cancelled before baseline completed",
            )
            if base_err is not None:
                return json.dumps({"error": base_err})
            res = baseline_result[0]
            assert isinstance(res, _CheckResult)
            if res.error is not None:
                _unregister_if_owned(conversation_id, watch_id, baseline_task)
                return json.dumps({"error": f"initial baseline check failed: {res.error}"})
            if res.returncode != 0:
                _unregister_if_owned(conversation_id, watch_id, baseline_task)
                detail = _format_preview(res.stderr, 1024) or _format_preview(res.stdout, 1024)
                err_msg = f"initial baseline check exited with status {res.returncode}: {detail}"
                return json.dumps({"error": err_msg})
            if _monotonic() >= deadline:
                _unregister_if_owned(conversation_id, watch_id, baseline_task)
                return json.dumps({"error": "initial baseline check exceeded ttl_seconds"})
            baseline_digest = res.stdout.digest

    task = asyncio.create_task(
        _watch_loop(
            watch_id=watch_id,
            conversation_id=conversation_id,
            config=validated,
            baseline_digest=baseline_digest,
            deadline=deadline,
            server_client=server_client,
            cwd=runner_workspace,
            session_inbox=session_inbox,
        ),
        name=f"watch-{watch_id}",
    )
    _app.register_timer(conversation_id, watch_id, task)

    return json.dumps(
        {
            "watch_id": watch_id,
            "status": "watching",
            "durable": False,
            "warning": (
                "this watcher runs in the runner's memory and stops if the runner "
                "restarts or exits"
            ),
            "mode": validated.mode,
            "interval_seconds": validated.interval_seconds,
            "ttl_seconds": validated.ttl_seconds,
            "repeat": validated.repeat,
            "note": validated.note,
        }
    )


async def execute_watch_cancel(
    args: dict[str, Any],
    *,
    conversation_id: str | None = None,
) -> str:
    """Cancel an active runner-side watcher by ``watch_id``."""
    from omnigent.runner import app as _app

    watch_id = args.get("watch_id")
    if not isinstance(watch_id, str) or not watch_id.strip():
        return json.dumps({"error": "watch_id must be a non-empty string"})
    if conversation_id is None:
        return json.dumps({"error": "sys_watch_cancel requires conversation_id"})
    if not watch_id.startswith(_WATCH_ID_PREFIX):
        return json.dumps({"watch_id": watch_id, "status": "not_found"})

    cancelled = _app.cancel_timer(conversation_id, watch_id)
    return json.dumps(
        {
            "watch_id": watch_id,
            "status": "cancelled" if cancelled else "not_found",
        }
    )
