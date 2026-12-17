"""
Runner-side execution for ``sys_watch_set`` and ``sys_watch_cancel``.

Each active watcher runs as an ``asyncio.Task`` registered in the runner's
session timer registry (``omnigent.runner.app.register_timer``), so watchers
automatically inherit session-close and runner-shutdown cleanup. While the
checked condition remains unchanged, zero messages are posted to the server
and zero LLM turns run.
"""

from __future__ import annotations

import asyncio
import contextlib
import hashlib
import json
import logging
import time
import uuid
from pathlib import Path
from typing import Any

import httpx

from omnigent.tools.builtins.watch import (
    MAX_WATCH_OUTPUT_CHARS,
    WatchConfig,
    validate_watch_set_args,
)
from omnigent.util.http_retry import wait_out_rate_limits

_logger = logging.getLogger(__name__)

MAX_WATCHERS_PER_SESSION = 16
_WATCH_WAKE_RATE_LIMIT_BUDGET_S = 120.0
_WATCH_ID_PREFIX = "watch_"


def _digest(text: str) -> str:
    """Return a stable SHA-256 hex digest of normalized command stdout."""
    return hashlib.sha256(text.strip().encode("utf-8", errors="replace")).hexdigest()


def _truncate_output(text: str, limit: int = MAX_WATCH_OUTPUT_CHARS) -> str:
    """Bound captured command output so a wake message stays compact."""
    stripped = text.strip()
    if len(stripped) <= limit:
        return stripped
    return stripped[:limit] + f"\n... [truncated {len(stripped) - limit} chars]"


async def _run_check_command(
    command: str,
    *,
    timeout_seconds: float,
    cwd: str | Path | None,
) -> tuple[int | None, str, str, str | None]:
    """
    Run one check command without invoking any LLM.

    :returns: ``(returncode, stdout, stderr, error_reason)``. ``error_reason``
        is ``None`` when the process completed normally (regardless of exit code).
    """
    try:
        proc = await asyncio.create_subprocess_shell(
            command,
            stdout=asyncio.subprocess.PIPE,
            stderr=asyncio.subprocess.PIPE,
            cwd=cwd,
        )
    except OSError as exc:
        return None, "", "", f"failed to launch command: {exc}"

    try:
        stdout_bytes, stderr_bytes = await asyncio.wait_for(
            proc.communicate(),
            timeout=timeout_seconds,
        )
    except TimeoutError:
        with contextlib.suppress(ProcessLookupError):
            proc.kill()
        with contextlib.suppress(Exception):
            await proc.wait()
        return None, "", "", f"check timed out after {timeout_seconds:g}s"

    stdout = stdout_bytes.decode("utf-8", errors="replace")
    stderr = stderr_bytes.decode("utf-8", errors="replace")
    return proc.returncode, stdout, stderr, None


async def _post_watch_wake(
    *,
    server_client: httpx.AsyncClient,
    conversation_id: str,
    watch_id: str,
    text: str,
) -> None:
    """Post a hidden meta wake message into the watched session."""
    wake = {
        "type": "message",
        "data": {
            "role": "user",
            "is_meta": True,
            "content": [{"type": "input_text", "text": text}],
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
                "Watch %s triggered, but %s stayed rate limited past the retry budget",
                watch_id,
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


def _format_wake_text(
    *,
    watch_id: str,
    event: str,
    note: str | None,
    detail: str | None = None,
) -> str:
    """Format the hidden wake text delivered to the session."""
    lines = [f"[System: watch {watch_id} {event}]"]
    if note:
        lines.append(f"note: {note!r}")
    if detail:
        lines.append(detail)
    return "\n".join(lines)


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
                if config.notify_on_timeout:
                    text = _format_wake_text(
                        watch_id=watch_id,
                        event="expired",
                        note=config.note,
                        detail=f"ttl_seconds={config.ttl_seconds:g} elapsed with no match",
                    )
                    await _post_watch_wake(
                        server_client=server_client,
                        conversation_id=conversation_id,
                        watch_id=watch_id,
                        text=text,
                    )
                return

            sleep_for = min(config.interval_seconds, remaining)
            await asyncio.sleep(sleep_for)
            if time.monotonic() >= deadline:
                if config.notify_on_timeout:
                    text = _format_wake_text(
                        watch_id=watch_id,
                        event="expired",
                        note=config.note,
                        detail=f"ttl_seconds={config.ttl_seconds:g} elapsed with no match",
                    )
                    await _post_watch_wake(
                        server_client=server_client,
                        conversation_id=conversation_id,
                        watch_id=watch_id,
                        text=text,
                    )
                return

            rc, stdout, stderr, err = await _run_check_command(
                config.command,
                timeout_seconds=config.timeout_seconds,
                cwd=cwd,
            )

            if config.mode == "on_exit_zero":
                if err is not None:
                    consecutive_errors += 1
                    if consecutive_errors >= config.max_consecutive_errors:
                        text = _format_wake_text(
                            watch_id=watch_id,
                            event="failed",
                            note=config.note,
                            detail=f"{consecutive_errors} consecutive errors; last: {err}",
                        )
                        await _post_watch_wake(
                            server_client=server_client,
                            conversation_id=conversation_id,
                            watch_id=watch_id,
                            text=text,
                        )
                        return
                    continue

                consecutive_errors = 0
                if rc == 0:
                    detail = (
                        f"exit_code=0\noutput:\n{_truncate_output(stdout)}"
                        if stdout.strip()
                        else "exit_code=0"
                    )
                    text = _format_wake_text(
                        watch_id=watch_id,
                        event="triggered",
                        note=config.note,
                        detail=detail,
                    )
                    await _post_watch_wake(
                        server_client=server_client,
                        conversation_id=conversation_id,
                        watch_id=watch_id,
                        text=text,
                    )
                    return
                continue

            # mode == "on_change"
            if err is not None or rc != 0:
                consecutive_errors += 1
                reason = err or f"exit_code={rc}: {_truncate_output(stderr, 1024)}"
                if consecutive_errors >= config.max_consecutive_errors:
                    text = _format_wake_text(
                        watch_id=watch_id,
                        event="failed",
                        note=config.note,
                        detail=f"{consecutive_errors} consecutive errors; last: {reason}",
                    )
                    await _post_watch_wake(
                        server_client=server_client,
                        conversation_id=conversation_id,
                        watch_id=watch_id,
                        text=text,
                    )
                    return
                continue

            consecutive_errors = 0
            new_digest = _digest(stdout)
            if new_digest != current_digest:
                current_digest = new_digest
                detail = f"output:\n{_truncate_output(stdout)}"
                text = _format_wake_text(
                    watch_id=watch_id,
                    event="triggered",
                    note=config.note,
                    detail=detail,
                )
                await _post_watch_wake(
                    server_client=server_client,
                    conversation_id=conversation_id,
                    watch_id=watch_id,
                    text=text,
                )
                if not config.repeat:
                    return
    except asyncio.CancelledError:
        raise
    finally:
        _app.unregister_timer(conversation_id, watch_id)


def _active_watch_count(conversation_id: str) -> int:
    """Count active watchers registered for ``conversation_id``."""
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
) -> str:
    """
    Register a runner-side watcher for ``conversation_id``.

    For ``mode="on_change"`` without an explicit ``baseline``, runs the check
    command once synchronously so typos fail immediately and the initial state
    is recorded before returning ``watch_id``.
    """
    from omnigent.runner import app as _app

    validated = validate_watch_set_args(args)
    if isinstance(validated, str):
        return json.dumps({"error": validated})
    if server_client is None or conversation_id is None:
        return json.dumps({"error": "sys_watch_set requires server_client and conversation_id"})

    if _active_watch_count(conversation_id) >= MAX_WATCHERS_PER_SESSION:
        return json.dumps(
            {
                "error": (
                    f"session already has {MAX_WATCHERS_PER_SESSION} active watchers; "
                    "cancel one with sys_watch_cancel first"
                )
            }
        )

    baseline_digest: str | None = None
    if validated.mode == "on_change":
        if validated.baseline is not None:
            baseline_digest = _digest(validated.baseline)
        else:
            rc, stdout, stderr, err = await _run_check_command(
                validated.command,
                timeout_seconds=validated.timeout_seconds,
                cwd=runner_workspace,
            )
            if err is not None:
                return json.dumps({"error": f"initial baseline check failed: {err}"})
            if rc != 0:
                detail = _truncate_output(stderr or stdout, 1024)
                return json.dumps(
                    {"error": (f"initial baseline check exited with status {rc}: {detail}")}
                )
            baseline_digest = _digest(stdout)

    watch_id = f"{_WATCH_ID_PREFIX}{uuid.uuid4().hex}"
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
