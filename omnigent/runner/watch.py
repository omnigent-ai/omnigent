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
import threading
import time
import uuid
from collections.abc import Awaitable, Callable, Iterator, Mapping
from dataclasses import dataclass
from pathlib import Path
from typing import Any
from weakref import WeakKeyDictionary

import httpx
import psutil  # type: ignore[import-untyped]

from omnigent.inner._proc import refresh_process_tree, remember_process_group
from omnigent.inner._subprocess_lifecycle import (
    close_subprocess_transport,
    terminate_subprocess,
)
from omnigent.runner.bounded_queue import INBOX_CAP, bounded_put
from omnigent.runner.identity import strip_runner_auth_secrets
from omnigent.runner.policy_proxy import _ASK_GATE_DELIVERY_TIMEOUT
from omnigent.runner.subagent_work import (
    _WAKE_POST_TRANSIENT_4XX,
    DEFERRED_WAKE_ORIGIN,
    WakeOutcome,
    wake_response_not_run,
)
from omnigent.tools.builtins.watch import (
    MAX_WATCH_OUTPUT_CHARS,
    WatchConfig,
    validate_watch_set_args,
)
from omnigent.util.http_retry import retry_unaccepted, wait_out_rate_limits

_logger = logging.getLogger(__name__)

MAX_WATCHERS_PER_SESSION = 16
MAX_WATCH_STREAM_BYTES = 1_048_576  # 1 MiB hard cap per stream per check
_STREAM_CHUNK_BYTES = 8_192
_WATCH_WAKE_RATE_LIMIT_BUDGET_S = 120.0
_REAP_SIGTERM_GRACE_S = 0.2
_REAP_WAIT_TIMEOUT_S = 2.0
_WATCH_ID_PREFIX = "watch_"
# Explicit cancellation withdraws a saved deadline; session teardown leaves it on the server.
_explicit_cancel_cleanup: WeakKeyDictionary[asyncio.Task[Any], Callable[[], Awaitable[None]]] = (
    WeakKeyDictionary()
)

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


def _sweep_owned_group_descendants(
    owned_pgid: int,
    *,
    leader_create_time: float | None,
    window_start: float,
    window_end: float,
) -> None:
    """Kill surviving members of ``owned_pgid`` only when identity checks rule out PID reuse."""
    if os.name != "posix" or owned_pgid <= 1 or owned_pgid == os.getpgrp():
        return
    # If another process now holds the leader PID with a different start time,
    # the PID/PGID has been recycled — never touch the replacement group.
    if leader_create_time is not None:
        with contextlib.suppress(psutil.NoSuchProcess, psutil.AccessDenied):
            leader = psutil.Process(owned_pgid)
            if abs(leader.create_time() - leader_create_time) > 0.05:
                return
    for candidate in psutil.process_iter(["pid", "create_time"]):
        pid = candidate.info.get("pid")
        ctime = candidate.info.get("create_time")
        if pid is None or ctime is None or pid == os.getpid():
            continue
        if not (window_start - 1.0 <= ctime <= window_end + 1.0):
            continue
        try:
            if os.getpgid(pid) == owned_pgid:
                candidate.kill()
        except (
            ProcessLookupError,
            PermissionError,
            OSError,
            psutil.NoSuchProcess,
            psutil.AccessDenied,
        ):
            continue


async def _terminate_and_reap(
    proc: asyncio.subprocess.Process,
    *,
    owned_pgid: int | None = None,
    leader_create_time: float | None = None,
    window_start: float | None = None,
) -> None:
    """Terminate the identity-verified process tree and close transport."""
    try:
        await terminate_subprocess(
            proc,
            terminate_timeout=_REAP_SIGTERM_GRACE_S,
            kill_timeout=_REAP_WAIT_TIMEOUT_S,
            label="watch-check",
        )
        if owned_pgid is not None and window_start is not None:
            _sweep_owned_group_descendants(
                owned_pgid,
                leader_create_time=leader_create_time,
                window_start=window_start,
                window_end=time.time(),
            )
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


async def _run_check_command(
    command: str,
    *,
    timeout_seconds: float,
    cwd: str | Path | None,
) -> _CheckResult:
    """
    Run one check command in its own process group with scrubbed runner env.

    Terminates and reaps the owned process group and observed descendants on
    normal completion, timeout, stream overflow, or task cancellation (children
    that detach into a new session via ``start_new_session=True`` are outside
    process-group supervision).
    """
    empty = _StreamCapture(preview="", digest=_digest(""), total_chars=0)
    child_env = strip_runner_auth_secrets(os.environ)

    window_start = time.time()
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
    owned_pgid: int | None = None
    leader_create_time: float | None = None
    if os.name == "posix" and proc.pid > 1:
        with contextlib.suppress(
            ProcessLookupError, PermissionError, OSError, psutil.NoSuchProcess, psutil.AccessDenied
        ):
            pgid = os.getpgid(proc.pid)
            if pgid == proc.pid and pgid != os.getpgrp():
                owned_pgid = pgid
                leader_create_time = psutil.Process(proc.pid).create_time()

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
            if any(t.result().overflowed for t in done):
                for p in pending:
                    p.cancel()
                refresh_process_tree(proc)
                await _terminate_and_reap(
                    proc,
                    owned_pgid=owned_pgid,
                    leader_create_time=leader_create_time,
                    window_start=window_start,
                )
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
                refresh_process_tree(proc)
                await _terminate_and_reap(
                    proc,
                    owned_pgid=owned_pgid,
                    leader_create_time=leader_create_time,
                    window_start=window_start,
                )
                return out_cap, err_cap, None
            # Snapshot live descendant identities BEFORE proc.wait() reaps the leader so
            # identity-guarded kill_tree can safely sweep surviving descendants on exit.
            refresh_process_tree(proc)
            rc = await proc.wait()
            await _terminate_and_reap(
                proc,
                owned_pgid=owned_pgid,
                leader_create_time=leader_create_time,
                window_start=window_start,
            )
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
        refresh_process_tree(proc)
        await _terminate_and_reap(
            proc,
            owned_pgid=owned_pgid,
            leader_create_time=leader_create_time,
            window_start=window_start,
        )
        return _CheckResult(
            returncode=None,
            stdout=empty,
            stderr=empty,
            error=f"check timed out after {timeout_seconds:g}s",
        )
    except asyncio.CancelledError:
        refresh_process_tree(proc)
        await _terminate_and_reap(
            proc,
            owned_pgid=owned_pgid,
            leader_create_time=leader_create_time,
            window_start=window_start,
        )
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
            "output": json.dumps(payload, ensure_ascii=False),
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
    label: str = "watch",
    stable_id: str | None = None,
    created_by: str | None = None,
) -> WakeOutcome:
    """Post a hidden notice. A typed wait supplies a stable ID so it can retry."""
    lines = [f"[System: {label} {watch_id} {event}]"]
    if note:
        lines.append(f"note: {note!r}")
    if metadata_lines:
        lines.extend(metadata_lines)
    wake: dict[str, Any] = {
        "type": "message",
        **({"created_by": created_by} if created_by else {}),
        "data": {
            **({"origin": DEFERRED_WAKE_ORIGIN} if created_by else {}),
            **({"stable_id": stable_id} if stable_id else {}),
            "role": "user",
            "is_meta": True,
            "content": [{"type": "input_text", "text": "\n".join(lines)}],
        },
    }
    url = f"/v1/sessions/{conversation_id}/events"

    async def send() -> httpx.Response:
        return await server_client.post(url, json=wake, timeout=_ASK_GATE_DELIVERY_TIMEOUT)

    def retryable(exc: httpx.HTTPError) -> bool:
        return (
            not isinstance(exc, httpx.HTTPStatusError)
            or not exc.response.is_client_error
            or exc.response.status_code in _WAKE_POST_TRANSIENT_4XX
        )

    async def accepted(_remaining: float) -> httpx.Response:
        response = await send()
        return response.raise_for_status()

    try:
        if stable_id:
            resp = await retry_unaccepted(accepted, budget=600, retryable=retryable)
            return WakeOutcome.NOT_RUN if wake_response_not_run(resp) else WakeOutcome.DELIVERED
        resp = await wait_out_rate_limits(send, budget_s=_WATCH_WAKE_RATE_LIMIT_BUDGET_S)
        if resp.status_code == 429:
            _logger.error(
                "Watch %s %s, but %s stayed rate limited past the retry budget",
                watch_id,
                event,
                conversation_id,
                extra={"session_id": conversation_id, "watch_id": watch_id},
            )
            return WakeOutcome.FAILED
        resp.raise_for_status()
        return WakeOutcome.DELIVERED
    except (TimeoutError, httpx.HTTPError, ValueError) as exc:
        _logger.warning(
            "Watch %s wake persist failed for %s",
            watch_id,
            conversation_id,
            exc_info=True,
            extra={"session_id": conversation_id, "watch_id": watch_id},
        )
        if isinstance(exc, httpx.HTTPStatusError) and not retryable(exc):
            return WakeOutcome.NOT_RUN
        return WakeOutcome.FAILED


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


def active_watch_count(conversation_id: str) -> int:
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


@dataclass
class _WatchAdmission:
    """One ``sys_watch_set`` call's place, until its watch registers or the call ends."""

    operation_id: str | None
    watch_id: str | None = None


# Watch calls still waiting on the server's review, per session, in arrival order.
_pending_watch_admissions: dict[str, list[_WatchAdmission]] = {}
_pending_watch_admissions_lock = threading.Lock()


@contextlib.contextmanager
def watch_admission(
    conversation_id: str, operation_id: str | None = None
) -> Iterator[Callable[[], int]]:
    """Hold a place for one ``sys_watch_set`` call while the server reviews it.

    Calls sent together would otherwise all report the same running count and all
    skip the review below the cap, so each one also counts the calls ahead of it.
    A call whose watch has registered counts as running instead, not twice, and
    never counts its own watch, so resending it after a reconnect gets the same review.

    :param conversation_id: The session setting the watch.
    :param operation_id: The call's MCP operation id, which its registration names.
    :returns: A function giving the session's running watches plus the calls ahead.
    """
    place = _WatchAdmission(operation_id)
    with _pending_watch_admissions_lock:
        _pending_watch_admissions.setdefault(conversation_id, []).append(place)

    def watches_before() -> int:
        from omnigent.runner import app as _app

        with _pending_watch_admissions_lock:
            pending = _pending_watch_admissions[conversation_id]
            ahead = sum(call.watch_id is None for call in pending[: pending.index(place)])
            own_watch_running = place.watch_id is not None and place.watch_id in (
                _app._session_timers.get(conversation_id) or {}
            )
            return active_watch_count(conversation_id) - own_watch_running + ahead

    try:
        yield watches_before
    finally:
        with _pending_watch_admissions_lock:
            pending = _pending_watch_admissions[conversation_id]
            pending.remove(place)
            if not pending:
                del _pending_watch_admissions[conversation_id]


def _register_admitted_watch(conversation_id: str, watch_id: str, task: asyncio.Task[Any]) -> None:
    """Register *task* and hand its call's place over to it in one step."""
    from omnigent.runner import app as _app
    from omnigent.runner.mcp_execution_registry import executing_operation_id

    operation_id = executing_operation_id(conversation_id)
    with _pending_watch_admissions_lock:
        _app.register_timer(conversation_id, watch_id, task)
        if operation_id is None:
            return
        for call in _pending_watch_admissions.get(conversation_id, ()):
            if call.operation_id == operation_id and call.watch_id is None:
                call.watch_id = watch_id
                return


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

    except Exception:
        _unregister_if_owned(conversation_id, watch_id, step_task)
        raise

    if not _reservation_owned(conversation_id, watch_id, step_task):
        return None, "session closed or watcher cancelled during registration"
    return result, None


def _resolve_watch_cwd(
    runner_workspace: str | Path | None,
    agent_spec: object,
) -> str | Path | None:
    """Resolve effective working directory, falling back to ``agent_spec.os_env.cwd``."""
    if runner_workspace is not None:
        return runner_workspace
    os_env = getattr(agent_spec, "os_env", None)
    configured = getattr(os_env, "cwd", None) if os_env is not None else None
    if isinstance(configured, (str, Path)) and str(configured).strip():
        return configured
    return None


async def execute_watch_set(
    args: dict[str, Any],
    *,
    server_client: httpx.AsyncClient | None = None,
    conversation_id: str | None = None,
    runner_workspace: str | Path | None = None,
    agent_spec: object = None,
    session_inbox: asyncio.Queue[dict[str, Any]] | None = None,
    session_inboxes: Mapping[str, asyncio.Queue[dict[str, Any]]] | None = None,
    watch_approval_checked: bool = False,
) -> str:
    """
    Register a runner-side watcher for ``conversation_id``.

    Requires ``watch_approval_checked=True``, stamped by the server's central
    ``_handle_mcp_tools_call`` only after the session's watch-aware policy
    engine has approved this exact call. Reserves watcher capacity and
    session-teardown ownership before any automatic baseline await.
    """
    validated = validate_watch_set_args(args)
    if isinstance(validated, str):
        return json.dumps({"error": validated})
    if server_client is None or conversation_id is None:
        return json.dumps({"error": "sys_watch_set requires server_client and conversation_id"})
    if not watch_approval_checked:
        return json.dumps(
            {
                "error": (
                    "server did not confirm watch approval for this call; upgrade the "
                    "server before using sys_watch_set"
                )
            }
        )
    if session_inbox is None:
        return json.dumps(
            {
                "error": (
                    "sys_watch_set requires an active session inbox "
                    "(enable async tools so sys_read_inbox is available)"
                )
            }
        )
    if session_inboxes is not None and session_inboxes.get(conversation_id) is not session_inbox:
        return json.dumps(
            {"error": "session was deleted or replaced before watcher registration completed"}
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

    if active_watch_count(conversation_id) >= MAX_WATCHERS_PER_SESSION:
        return json.dumps(
            {
                "error": (
                    f"session already has {MAX_WATCHERS_PER_SESSION} active watchers; "
                    "cancel one with sys_watch_cancel first"
                )
            }
        )

    effective_cwd = _resolve_watch_cwd(runner_workspace, agent_spec)
    deadline = _monotonic() + validated.ttl_seconds
    watch_id = f"{_WATCH_ID_PREFIX}{uuid.uuid4().hex}"

    baseline_digest: str | None = None
    if validated.mode == "on_change":
        if validated.baseline is not None:
            baseline_digest = _digest(validated.baseline)
        else:
            remaining = deadline - _monotonic()
            if remaining <= 0:
                return json.dumps({"error": "initial baseline check exceeded ttl_seconds"})
            baseline_timeout = min(validated.timeout_seconds, remaining)
            baseline_result: list[_CheckResult | None] = [None]

            async def _run_baseline() -> None:
                baseline_result[0] = await _run_check_command(
                    validated.command,
                    timeout_seconds=baseline_timeout,
                    cwd=effective_cwd,
                )

            baseline_task: asyncio.Task[None] = asyncio.create_task(
                _run_baseline(),
                name=f"watch-baseline-{watch_id}",
            )
            _register_admitted_watch(conversation_id, watch_id, baseline_task)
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

    if session_inboxes is not None and session_inboxes.get(conversation_id) is not session_inbox:
        return json.dumps(
            {"error": "session was deleted or replaced before watcher registration completed"}
        )

    task = asyncio.create_task(
        _watch_loop(
            watch_id=watch_id,
            conversation_id=conversation_id,
            config=validated,
            baseline_digest=baseline_digest,
            deadline=deadline,
            server_client=server_client,
            cwd=effective_cwd,
            session_inbox=session_inbox,
        ),
        name=f"watch-{watch_id}",
    )
    _register_admitted_watch(conversation_id, watch_id, task)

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

    task = _app._session_timers.get(conversation_id, {}).get(watch_id)
    cancelled = _app.cancel_timer(conversation_id, watch_id)
    if cancelled and task is not None and (cleanup := _explicit_cancel_cleanup.pop(task, None)):
        await cleanup()
    return json.dumps(
        {
            "watch_id": watch_id,
            "status": "cancelled" if cancelled else "not_found",
        }
    )
