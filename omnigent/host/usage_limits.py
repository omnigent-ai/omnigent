"""Provider-neutral usage limits read by asking each CLI for its own usage.

Claude answers the ``get_usage`` control request and Codex answers
``account/rateLimits/read``. Each CLI uses its own login, so Omnigent never
reads a token or the Keychain. Readings are reduced to an allowlist of
windows before they leave this module.
"""

from __future__ import annotations

import asyncio
import contextlib
import json
import os
import shutil
import tempfile
import time
from collections.abc import Awaitable, Callable, Mapping
from dataclasses import dataclass
from datetime import datetime
from pathlib import Path

from omnigent.harness_accounts import HarnessAccount
from omnigent.harnesses.rate_limits import RateLimitWindow, codex_rate_limits, rate_limit_windows
from omnigent.inner import _proc
from omnigent.onboarding.harness_accounts import codex_probe_command

CLAUDE_PROBE_SECONDS = 30.0
CODEX_PROBE_SECONDS = 15.0
CACHE_SECONDS = 300.0
FAILURE_BACKOFF_SECONDS = 300.0
# After an answer the CLI may exit on its own; then its process group is killed.
_EXIT_GRACE_SECONDS = 5.0
_REAP_SECONDS = 1.0
# Initialize responses list commands and models; allow lines far above 64 KiB.
_STREAM_LIMIT_BYTES = 16 * 1024 * 1024
_SESSION_MINUTES = 5 * 60
_WEEK_MINUTES = 7 * 24 * 60

# No tools, MCP servers, hooks, settings files, slash commands or saved session.
CLAUDE_PROBE_ARGS = (
    "--output-format",
    "stream-json",
    "--input-format",
    "stream-json",
    "--verbose",
    "--tools",
    "",
    "--strict-mcp-config",
    "--mcp-config",
    '{"mcpServers":{}}',
    "--settings",
    '{"disableAllHooks":true}',
    "--setting-sources",
    "",
    "--disable-slash-commands",
    "--no-session-persistence",
)
CODEX_PROBE_ARGS = ("-s", "read-only", "-a", "never", "app-server")


class ProbeError(Exception):
    """The CLI could not report usage; never include CLI output."""


def normalize_claude_usage(response: object) -> list[RateLimitWindow]:
    """get_usage reports percentages, even for utilization below one."""
    if not isinstance(response, dict) or response.get("rate_limits_available") is not True:
        return []
    limits = response.get("rate_limits")
    if not isinstance(limits, dict):
        return []
    scoped = limits.get("model_scoped")
    windows = []
    for key, model in (
        ("five_hour", None),
        ("seven_day", None),
        ("seven_day_opus", "Opus"),
        ("seven_day_sonnet", "Sonnet"),
    ):
        window = limits.get(key)
        if model and not isinstance(window, dict) and isinstance(scoped, list):
            window = next(
                (
                    item
                    for item in scoped[:8]
                    if isinstance(item, dict) and item.get("display_name") == model
                ),
                None,
            )
        if not isinstance(window, dict):
            continue
        reset = window.get("resets_at")
        timestamp = None
        if isinstance(reset, str):
            with contextlib.suppress(ValueError, OverflowError, OSError):
                parsed = datetime.fromisoformat(reset)
                if parsed.tzinfo:
                    timestamp = int(parsed.timestamp())
        windows.append(
            {
                "used_percent": window.get("utilization"),
                "window_minutes": _SESSION_MINUTES if key == "five_hour" else _WEEK_MINUTES,
                "resets_at": timestamp,
                "model": model,
            }
        )
    return rate_limit_windows(windows)


def normalize_codex_rate_limits(result: object) -> list[RateLimitWindow]:
    """Only the main account bucket is safe to show as the plan allowance."""
    if not isinstance(result, dict):
        return []
    by_limit = result.get("rateLimitsByLimitId")
    snapshot = by_limit.get("codex") if isinstance(by_limit, dict) else None
    if snapshot is None:
        snapshot = result.get("rateLimits")
    if not isinstance(snapshot, dict) or snapshot.get("limitId") not in (None, "codex"):
        return []
    windows = codex_rate_limits(snapshot)
    individual = snapshot.get("individualLimit")
    if isinstance(individual, dict):
        remaining = individual.get("remainingPercent")
        if (
            isinstance(remaining, (int, float))
            and not isinstance(remaining, bool)
            and 0 <= remaining <= 100
        ):
            windows.extend(
                rate_limit_windows(
                    [
                        {
                            "used_percent": 100 - remaining,
                            "window_minutes": 30 * 1440,
                            "resets_at": individual.get("resetsAt"),
                        }
                    ]
                )
            )
    return windows


async def _read_message(
    stdout: asyncio.StreamReader, matches: Callable[[dict[str, object]], bool]
) -> dict[str, object]:
    while True:
        line = await stdout.readline()
        if not line:
            raise ProbeError("CLI exited before answering")
        with contextlib.suppress(ValueError):
            message = json.loads(line)
            if isinstance(message, dict) and matches(message):
                return message


async def _write_line(proc: asyncio.subprocess.Process, message: dict[str, object]) -> None:
    assert proc.stdin is not None
    proc.stdin.write(json.dumps(message).encode() + b"\n")
    await proc.stdin.drain()


async def _stop(proc: asyncio.subprocess.Process, *, graceful: bool, deadline: float) -> None:
    """After an answer, let the CLI exit on closed stdin; then kill its process group.

    Helpers the CLI started can hold stdout open after it exits, so no wait
    here depends on the pipes closing.
    """
    if proc.stdin is not None and not proc.stdin.is_closing():
        proc.stdin.close()
    try:
        if graceful:
            _proc.refresh_process_tree(proc)
            remaining = min(deadline - asyncio.get_running_loop().time(), _EXIT_GRACE_SECONDS)
            with contextlib.suppress(TimeoutError):
                await asyncio.wait_for(proc.wait(), timeout=remaining)
    finally:
        _proc.kill_tree(proc)
        with contextlib.suppress(TimeoutError):
            await asyncio.wait_for(proc.wait(), timeout=_REAP_SECONDS)


async def _spawn(
    command: str, args: tuple[str, ...], env: Mapping[str, str], cwd: str
) -> asyncio.subprocess.Process:
    proc = await asyncio.create_subprocess_exec(
        command,
        *args,
        cwd=cwd,
        env=dict(env),
        stdin=asyncio.subprocess.PIPE,
        stdout=asyncio.subprocess.PIPE,
        stderr=asyncio.subprocess.DEVNULL,
        limit=_STREAM_LIMIT_BYTES,
        **_proc.spawn_kwargs(),
    )
    _proc.remember_process_group(proc)
    return proc


async def _claude_control(
    proc: asyncio.subprocess.Process, request_id: str, request: dict[str, object]
) -> object:
    await _write_line(
        proc, {"type": "control_request", "request_id": request_id, "request": request}
    )
    assert proc.stdout is not None
    message = await _read_message(
        proc.stdout,
        lambda m: (
            m.get("type") == "control_response"
            and isinstance(m.get("response"), dict)
            and m["response"].get("request_id") == request_id
        ),
    )
    response = message["response"]
    assert isinstance(response, dict)
    if response.get("subtype") != "success":
        raise ProbeError(f"{request['subtype']} failed")
    return response.get("response")


async def probe_claude(command: str) -> list[RateLimitWindow]:
    """Ask the Claude CLI for usage without sending a prompt."""
    env = os.environ.copy()
    env.update(
        ENABLE_CLAUDEAI_MCP_SERVERS="false",
        CLAUDE_CODE_AUTO_CONNECT_IDE="0",
        CLAUDE_CODE_IDE_SKIP_AUTO_INSTALL="1",
    )
    deadline = asyncio.get_running_loop().time() + CLAUDE_PROBE_SECONDS
    with tempfile.TemporaryDirectory(prefix="omnigent-usage-") as cwd:
        proc = await _spawn(command, CLAUDE_PROBE_ARGS, env, cwd)
        answered = False
        try:
            async with asyncio.timeout_at(deadline):
                await _claude_control(proc, "usage_init", {"subtype": "initialize", "hooks": None})
                response = await _claude_control(
                    proc, "usage_read", {"subtype": "get_usage", "skip_behaviors": True}
                )
            answered = True
        finally:
            await _stop(proc, graceful=answered, deadline=deadline)
    return normalize_claude_usage(response)


async def _codex_request(
    proc: asyncio.subprocess.Process, request_id: int, method: str, params: object
) -> object:
    await _write_line(proc, {"id": request_id, "method": method, "params": params})
    assert proc.stdout is not None
    message = await _read_message(
        proc.stdout, lambda m: m.get("id") == request_id and "method" not in m
    )
    if "error" in message:
        raise ProbeError(f"{method} failed")
    return message.get("result")


async def probe_codex(command: tuple[str, ...]) -> list[RateLimitWindow]:
    """Ask codex app-server for rate limits without starting a thread."""
    deadline = asyncio.get_running_loop().time() + CODEX_PROBE_SECONDS
    env = os.environ.copy()
    with tempfile.TemporaryDirectory(prefix="omnigent-usage-") as cwd:
        proc = await _spawn(command[0], (*command[1:], *CODEX_PROBE_ARGS), env, cwd)
        answered = False
        try:
            async with asyncio.timeout_at(deadline):
                await _codex_request(
                    proc,
                    1,
                    "initialize",
                    {"clientInfo": {"name": "omnigent", "version": "0.1"}},
                )
                await _write_line(proc, {"method": "initialized"})
                result = await _codex_request(proc, 2, "account/rateLimits/read", None)
            answered = True
        finally:
            await _stop(proc, graceful=answered, deadline=deadline)
    return normalize_codex_rate_limits(result)


@dataclass(frozen=True)
class Reading:
    windows: list[RateLimitWindow]
    observed_at: int


@dataclass(frozen=True)
class _Login:
    command: tuple[str, ...]
    identity: tuple[object, ...]


async def _login(
    provider: str, identify: Callable[[str], Awaitable[HarnessAccount | None]]
) -> _Login | None:
    """Keep identity host-local. File replacement also invalidates same-email logins."""
    if provider == "codex":
        directory = Path(os.getenv("CODEX_HOME") or Path.home() / ".codex")
        auth = directory / "auth.json"
        overrides = ("CODEX_API_KEY", "OPENAI_API_KEY")
    else:
        directory = Path(os.getenv("CLAUDE_CONFIG_DIR") or Path.home() / ".claude")
        auth = directory / ".credentials.json"
        overrides = (
            "ANTHROPIC_API_KEY",
            "ANTHROPIC_AUTH_TOKEN",
            "CLAUDE_CODE_OAUTH_TOKEN",
            "CLAUDE_SECURESTORAGE_CONFIG_DIR",
            "CLAUDE_CODE_DISABLE_NONESSENTIAL_TRAFFIC",
        )
    if not directory.is_absolute() or any(os.getenv(key) for key in overrides):
        return None
    account = await identify(provider)
    expected = "chatgpt" if provider == "codex" else "subscription"
    if not account or account.get("kind") != expected or account.get("expired"):
        return None
    email = account.get("email")
    if not isinstance(email, str) or not email.strip():
        return None
    org = account.get("local_org_id") or account.get("org")
    try:
        info = await asyncio.to_thread(auth.stat)
        stamp = (info.st_dev, info.st_ino, info.st_ctime_ns, info.st_mtime_ns)
    except FileNotFoundError:
        # Claude also supports the OS Keychain. Codex account/read alone
        # cannot distinguish workspaces belonging to the same email.
        if provider == "codex" or not isinstance(org, str) or not org.strip():
            return None
        stamp = None
    if provider == "codex":
        command = await asyncio.to_thread(codex_probe_command)
    else:
        claude = shutil.which("claude")
        command = (claude,) if claude else ()
    return _Login(command, (directory, stamp, email, org, account.get("plan")))


class UsageCache:
    """Serialize each provider separately and keep only its current login."""

    def __init__(
        self,
        identify: Callable[[str], Awaitable[HarnessAccount | None]],
        clock: Callable[[], float] = time.monotonic,
    ) -> None:
        self._identify = identify
        self._clock = clock
        self._pending: dict[str, asyncio.Task[Reading | None]] = {}
        self._slots: dict[str, tuple[_Login | None, float, Reading | None]] = {}

    async def read(self, provider: str) -> Reading | None:
        if provider not in ("claude", "codex"):
            return None
        task = self._pending.get(provider)
        if task is None or task.done():
            task = asyncio.create_task(self._refresh(provider))
            self._pending[provider] = task
        return await asyncio.shield(task)

    async def _refresh(self, provider: str) -> Reading | None:
        previous, until, reading = self._slots.get(provider, (None, 0, None))
        if previous is None and self._clock() < until:
            return None
        login = None
        try:
            login = await _login(provider, self._identify)
            if login is not None and login == previous and self._clock() < until:
                return reading
            self._slots.pop(provider, None)
            if login and login.command:
                windows = await (
                    probe_claude(login.command[0])
                    if provider == "claude"
                    else probe_codex(login.command)
                )
                if login != await _login(provider, self._identify):
                    return None
                if windows:
                    reading = Reading(windows, int(time.time()))
                    self._slots[provider] = (login, self._clock() + CACHE_SECONDS, reading)
                    return reading
        except (OSError, ProbeError, ValueError, KeyError, TypeError, RuntimeError, OverflowError):
            # CLI errors may contain credentials. Return only unavailable.
            pass
        self._slots[provider] = (login, self._clock() + FAILURE_BACKOFF_SECONDS, None)
        return None
