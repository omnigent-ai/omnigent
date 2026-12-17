"""
Runner-side execution for ``sys_watch_set`` and ``sys_watch_cancel``.

Each active watcher runs as an ``asyncio.Task`` registered in the runner's
session timer registry (``omnigent.runner.app.register_timer``), so watchers
automatically inherit session-close and runner-shutdown cleanup. While the
checked condition remains unchanged, zero messages are posted to the server
and zero LLM turns run.

Wake delivery is best-effort: ``_post_watch_wake`` waits out HTTP 429 rate
limits up to ``_WATCH_WAKE_RATE_LIMIT_BUDGET_S`` and logs other delivery
failures, while one-shot watchers still finish after firing.
"""

from __future__ import annotations

import asyncio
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


@dataclass(frozen=True)
class _StreamCapture:
    """Bounded preview plus incremental SHA-256 digest of a subprocess stream."""

    preview: str
    digest: str
    total_chars: int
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
    """Render a bounded preview string with a truncation notice when clipped."""
    text = capture.preview.strip()
    if len(text) > limit:
        text = text[:limit]
    if capture.total_chars > len(text):
        clipped = capture.total_chars - len(text)
        return f"{text}\n... [truncated {clipped} chars]"
    return text


async def _terminate_and_reap(proc: asyncio.subprocess.Process) -> None:
    """Terminate the watched command's process group and reap with bounded waits."""
    if proc.returncode is not None:
        return

    if os.name == "posix" and proc.pid > 1:
        with contextlib.suppress(ProcessLookupError, PermissionError):
            os.killpg(proc.pid, signal.SIGTERM)
        with contextlib.suppress(TimeoutError):
            await asyncio.wait_for(proc.wait(), timeout=_REAP_SIGTERM_GRACE_S)
        if proc.returncode is None:
            with contextlib.suppress(ProcessLookupError, PermissionError):
                os.killpg(proc.pid, signal.SIGKILL)
    else:
        with contextlib.suppress(ProcessLookupError):
            proc.kill()

    if proc.returncode is None:
        with contextlib.suppress(TimeoutError, Exception):
            await asyncio.wait_for(proc.wait(), timeout=_REAP_WAIT_TIMEOUT_S)


async def _read_bounded_stream(
    stream: asyncio.StreamReader | None,
    *,
    max_preview_chars: int,
    max_bytes: int,
) -> _StreamCapture:
    """Read a pipe in chunks, hashing incrementally while retaining a bounded preview."""
    if stream is None:
        return _StreamCapture(preview="", digest=_digest(""), total_chars=0)

    hasher = hashlib.sha256()
    seen_non_ws = False
    pending_ws: list[str] = []
    preview_parts: list[str] = []
    preview_len = 0
    total_chars = 0
    total_bytes = 0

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
                overflowed=True,
            )

        text = chunk.decode("utf-8", errors="replace")
        total_chars += len(text)
        if preview_len < max_preview_chars:
            take = text[: max_preview_chars - preview_len]
            preview_parts.append(take)
            preview_len += len(take)

        # Streaming equivalent of text.strip() for the SHA-256 digest: drop leading
        # whitespace before the first non-whitespace char and defer trailing
        # whitespace until a later non-whitespace char arrives.
        if not seen_non_ws:
            stripped_left = text.lstrip()
            if not stripped_left:
                continue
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

    return _StreamCapture(
        preview="".join(preview_parts),
        digest=hasher.hexdigest(),
        total_chars=total_chars,
    )


def _has_active_os_sandbox(agent_spec: object) -> bool:
    """Return True if ``agent_spec`` configures an active OS sandbox."""
    if agent_spec is None:
        return False
    os_env = getattr(agent_spec, "os_env", None)
    if os_env is None:
        return False
    sandbox = getattr(os_env, "sandbox", None)
    if sandbox is None:
        return False
    sandbox_type = getattr(sandbox, "type", None)
    return bool(sandbox_type and sandbox_type != "none")


async def _server_supports_watch_approval(server_client: httpx.AsyncClient) -> bool:
    """Return True only when the server advertises ``session_watch_approval``."""
    try:
        info = await wait_out_rate_limits(
            lambda: server_client.get("/v1/info", timeout=30.0),
        )
        info.raise_for_status()
        return info.json().get("session_watch_approval") is True
    except (httpx.HTTPError, ValueError):
        return False


async def _run_check_command(
    command: str,
    *,
    timeout_seconds: float,
    cwd: str | Path | None,
) -> _CheckResult:
    """
    Run one check command in its own process group with scrubbed runner env.

    Terminates and reaps the entire process tree on timeout, stream overflow,
    or task cancellation.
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
    except OSError as exc:
        return _CheckResult(
            returncode=None,
            stdout=empty,
            stderr=empty,
            error=f"failed to launch command: {exc}",
        )

    async def _collect() -> tuple[_StreamCapture, _StreamCapture, int | None]:
        out_cap, err_cap = await asyncio.gather(
            _read_bounded_stream(
                proc.stdout,
                max_preview_chars=MAX_WATCH_OUTPUT_CHARS,
                max_bytes=MAX_WATCH_STREAM_BYTES,
            ),
            _read_bounded_stream(
                proc.stderr,
                max_preview_chars=1024,
                max_bytes=MAX_WATCH_STREAM_BYTES,
            ),
        )
        if out_cap.overflowed or err_cap.overflowed:
            await _terminate_and_reap(proc)
            return out_cap, err_cap, None
        rc = await proc.wait()
        return out_cap, err_cap, rc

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


async def _post_watch_wake(
    *,
    server_client: httpx.AsyncClient,
    conversation_id: str,
    watch_id: str,
    event: str,
    note: str | None,
    detail: str | None = None,
) -> None:
    """Post a hidden meta wake message into the watched session (best-effort)."""
    lines = [f"[System: watch {watch_id} {event}]"]
    if note:
        lines.append(f"note: {note!r}")
    if detail:
        lines.append(detail)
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
    """Deliver an expiry wake if ``config.notify_on_timeout`` is enabled."""
    if config.notify_on_timeout:
        await _post_watch_wake(
            server_client=server_client,
            conversation_id=conversation_id,
            watch_id=watch_id,
            event="expired",
            note=config.note,
            detail=f"ttl_seconds={config.ttl_seconds:g} elapsed with no match",
        )


async def _watch_loop(
    *,
    watch_id: str,
    conversation_id: str,
    config: WatchConfig,
    baseline_digest: str | None,
    server_client: httpx.AsyncClient,
    cwd: str | Path | None,
) -> None:
    """Poll ``config.command`` on the runner and wake only on trigger, error cap, or TTL."""
    from omnigent.runner import app as _app

    deadline = time.monotonic() + config.ttl_seconds
    current_digest = baseline_digest
    consecutive_errors = 0

    try:
        while True:
            remaining = deadline - time.monotonic()
            if remaining <= 0:
                await _notify_expired(
                    server_client=server_client,
                    conversation_id=conversation_id,
                    watch_id=watch_id,
                    config=config,
                )
                return

            await asyncio.sleep(min(config.interval_seconds, remaining))
            remaining = deadline - time.monotonic()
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

            # Reject late results if the watcher's TTL elapsed while the command ran.
            if time.monotonic() >= deadline:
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
                        await _post_watch_wake(
                            server_client=server_client,
                            conversation_id=conversation_id,
                            watch_id=watch_id,
                            event="failed",
                            note=config.note,
                            detail=f"{consecutive_errors} consecutive errors; last: {res.error}",
                        )
                        return
                    continue

                consecutive_errors = 0
                if res.returncode == 0:
                    preview = _format_preview(res.stdout)
                    detail = f"exit_code=0\noutput:\n{preview}" if preview else "exit_code=0"
                    await _post_watch_wake(
                        server_client=server_client,
                        conversation_id=conversation_id,
                        watch_id=watch_id,
                        event="triggered",
                        note=config.note,
                        detail=detail,
                    )
                    return
                continue

            # mode == "on_change"
            if res.error is not None or res.returncode != 0:
                consecutive_errors += 1
                reason = res.error or (
                    f"exit_code={res.returncode}: {_format_preview(res.stderr, 1024)}"
                )
                if consecutive_errors >= config.max_consecutive_errors:
                    await _post_watch_wake(
                        server_client=server_client,
                        conversation_id=conversation_id,
                        watch_id=watch_id,
                        event="failed",
                        note=config.note,
                        detail=f"{consecutive_errors} consecutive errors; last: {reason}",
                    )
                    return
                continue

            consecutive_errors = 0
            if res.stdout.digest != current_digest:
                current_digest = res.stdout.digest
                await _post_watch_wake(
                    server_client=server_client,
                    conversation_id=conversation_id,
                    watch_id=watch_id,
                    event="triggered",
                    note=config.note,
                    detail=f"output:\n{_format_preview(res.stdout)}",
                )
                if not config.repeat:
                    return
    except asyncio.CancelledError:
        raise
    finally:
        _app.unregister_timer(conversation_id, watch_id)


def _active_watch_count(conversation_id: str) -> int:
    """Count active watchers and in-flight baseline reservations for ``conversation_id``."""
    from omnigent.runner import app as _app

    timers = _app._session_timers.get(conversation_id)
    if not timers:
        return 0
    return sum(
        1 for key, task in timers.items() if key.startswith(_WATCH_ID_PREFIX) and not task.done()
    )


async def execute_watch_set(
    args: dict[str, Any],
    *,
    server_client: httpx.AsyncClient | None = None,
    conversation_id: str | None = None,
    runner_workspace: str | Path | None = None,
    agent_spec: object = None,
) -> str:
    """
    Register a runner-side watcher for ``conversation_id``.

    Fails closed when the server does not advertise ``session_watch_approval``
    or when the session configures an active OS sandbox. Reserves the watcher
    slot in ``_session_timers`` before awaiting baseline capture so concurrent
    registrations honor ``MAX_WATCHERS_PER_SESSION`` and session teardown
    cancels in-flight baselines cleanly.
    """
    from omnigent.runner import app as _app

    validated = validate_watch_set_args(args)
    if isinstance(validated, str):
        return json.dumps({"error": validated})
    if server_client is None or conversation_id is None:
        return json.dumps({"error": "sys_watch_set requires server_client and conversation_id"})

    if _has_active_os_sandbox(agent_spec):
        return json.dumps(
            {
                "error": (
                    "sys_watch_set is not supported in sessions with an active OS sandbox "
                    "(direct host command execution would bypass the sandbox)"
                )
            }
        )

    if not await _server_supports_watch_approval(server_client):
        return json.dumps(
            {
                "error": (
                    "this server does not advertise session_watch_approval; upgrade the "
                    "server before using sys_watch_set"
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

    watch_id = f"{_WATCH_ID_PREFIX}{uuid.uuid4().hex}"
    baseline_digest: str | None = None

    if validated.mode == "on_change":
        if validated.baseline is not None:
            baseline_digest = _digest(validated.baseline)
        else:
            # Reserve capacity and session-teardown ownership before awaiting the baseline check.
            baseline_task: asyncio.Task[Any] = asyncio.create_task(
                _run_check_command(
                    validated.command,
                    timeout_seconds=validated.timeout_seconds,
                    cwd=runner_workspace,
                ),
                name=f"watch-baseline-{watch_id}",
            )
            _app.register_timer(conversation_id, watch_id, baseline_task)
            try:
                res: _CheckResult = await baseline_task
            except asyncio.CancelledError:
                _app.unregister_timer(conversation_id, watch_id)
                return json.dumps(
                    {"error": "watcher registration cancelled before baseline completed"}
                )

            # Verify the reservation is still owned by this session (not cleared by teardown).
            session_map = _app._session_timers.get(conversation_id)
            if session_map is None or session_map.get(watch_id) is not baseline_task:
                return json.dumps(
                    {"error": "session closed or watcher cancelled during baseline check"}
                )

            if res.error is not None:
                _app.unregister_timer(conversation_id, watch_id)
                return json.dumps({"error": f"initial baseline check failed: {res.error}"})
            if res.returncode != 0:
                _app.unregister_timer(conversation_id, watch_id)
                detail = _format_preview(res.stderr, 1024) or _format_preview(res.stdout, 1024)
                err_msg = f"initial baseline check exited with status {res.returncode}: {detail}"
                return json.dumps({"error": err_msg})
            baseline_digest = res.stdout.digest

    task = asyncio.create_task(
        _watch_loop(
            watch_id=watch_id,
            conversation_id=conversation_id,
            config=validated,
            baseline_digest=baseline_digest,
            server_client=server_client,
            cwd=runner_workspace,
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
