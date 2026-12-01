"""Read inherited MCP admissions inside the terminal's existing filesystem view."""

from __future__ import annotations

import asyncio
import contextlib
import hashlib
import json
import os
import secrets
import shlex
import stat
import sys
from collections.abc import Collection, Mapping, Sequence
from pathlib import Path
from typing import TYPE_CHECKING

from omnigent.mcp_disabled_servers import (
    ClaudeMcpDiscovery,
    McpStrictModeError,
    _claude_inherited_denials,
    claude_mcp_discovery_context,
    claude_mcp_discovery_environment,
)
from omnigent.mcp_inheritance import McpInheritance, resolve_mcp_inheritance

if TYPE_CHECKING:
    from omnigent.inner.terminal import TerminalInstance

_MAX_BYTES = 1024 * 1024


def _request_file(path: Path, data: bytes) -> None:
    descriptor = os.open(path, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600)
    try:
        with os.fdopen(descriptor, "wb") as stream:
            stream.write(data)
    except BaseException:
        path.unlink(missing_ok=True)
        raise


async def discover_terminal_mcp(
    instance: TerminalInstance,
    *,
    cwd: Path,
    env: Mapping[str, str],
    setting_sources: Collection[str] | None,
    claude_args: Sequence[str],
) -> ClaudeMcpDiscovery | None:
    """Use only the owned environment; strict discovery never falls back to host reads."""
    from omnigent.harnesses.claude_native.bridge import _run_claude_settings_step
    from omnigent.inner._subprocess_lifecycle import await_cleanup_task

    if not (instance.sandbox_policy and instance.sandbox_policy.active):
        return None
    inheritance = await _run_claude_settings_step(lambda: resolve_mcp_inheritance("claude-native"))
    context = claude_mcp_discovery_context(cwd, env, setting_sources, claude_args)
    if inheritance.inherit:
        return ClaudeMcpDiscovery(inheritance, context, ())
    if instance.os_env is None:
        raise McpStrictModeError("claude-native", Path("--settings"), "terminal view unavailable")
    encoded = json.dumps(
        {
            "version": 1,
            "cwd": str(cwd),
            "env": claude_mcp_discovery_environment(env),
            "allow": sorted(inheritance.allow),
            "setting_sources": list(setting_sources) if setting_sources is not None else None,
            "claude_args": list(claude_args),
        },
        sort_keys=True,
    ).encode()
    source = Path("inherited MCP configuration")
    if len(encoded) > _MAX_BYTES:
        raise McpStrictModeError("claude-native", source, "discovery request too large")
    path = instance.private_dir / f"claude-mcp-discovery-{secrets.token_hex(16)}.json"
    owned = False
    try:
        await _run_claude_settings_step(
            lambda: _request_file(path, encoded), dispose=lambda _: path.unlink(missing_ok=True)
        )
        owned = True
        command = shlex.join([sys.executable, "-I", "-B", "-m", __name__, str(path)])
        task = asyncio.create_task(
            instance.os_env.shell(command, timeout=15, max_output=_MAX_BYTES)
        )
        try:
            result = await asyncio.shield(task)
        except asyncio.CancelledError:
            with contextlib.suppress(Exception, asyncio.CancelledError):
                await await_cleanup_task(task)
            raise
        output = result.get("stdout")
        if (
            result.get("error")
            or type(result.get("exit_code")) is not int
            or result["exit_code"] != 0
            or not isinstance(output, str)
            or len(output.encode()) > _MAX_BYTES
        ):
            raise ValueError("terminal discovery unavailable")
        document = json.loads(output)
        if (
            not isinstance(document, dict)
            or type(document.get("version")) is not int
            or document["version"] != 1
            or document.get("request_sha256") != hashlib.sha256(encoded).hexdigest()
        ):
            raise ValueError("terminal discovery response mismatch")
        if "error_path" in document:
            if isinstance(document["error_path"], str):
                source = Path(document["error_path"])
            raise ValueError("inherited MCP configuration cannot enforce strict mode")
        denials = document.get("denials")
        if not isinstance(denials, list) or any(
            not isinstance(entry, dict)
            or len(entry) != 1
            or next(iter(entry)) not in {"serverName", "serverUrl"}
            or not isinstance(next(iter(entry.values())), str)
            for entry in denials
        ):
            raise ValueError("invalid terminal discovery response")
        return ClaudeMcpDiscovery(inheritance, context, tuple(denials))
    except (OSError, ValueError, RecursionError) as error:
        raise McpStrictModeError("claude-native", source, "terminal discovery failed") from error
    finally:
        if owned:
            with contextlib.suppress(OSError, asyncio.CancelledError):
                await _run_claude_settings_step(lambda: path.unlink(missing_ok=True))


def _scan(request: object) -> list[dict[str, object]]:
    if not isinstance(request, dict) or type(request.get("version")) is not int:
        raise ValueError("invalid request")
    cwd, env, allow = request.get("cwd"), request.get("env"), request.get("allow")
    sources, args = request.get("setting_sources"), request.get("claude_args")
    if (
        request["version"] != 1
        or not isinstance(cwd, str)
        or not Path(cwd).is_absolute()
        or not isinstance(env, dict)
        or any(
            not isinstance(key, str) or not isinstance(value, str) for key, value in env.items()
        )
        or env != claude_mcp_discovery_environment(env)
        or not isinstance(allow, list)
        or any(not isinstance(name, str) or not name for name in allow)
        or (sources is not None and not isinstance(sources, list))
        or any(not isinstance(name, str) for name in sources or ())
        or not isinstance(args, list)
        or any(not isinstance(arg, str) for arg in args)
    ):
        raise ValueError("invalid request")
    return _claude_inherited_denials(
        Path(cwd),
        McpInheritance(inherit=False, allow=frozenset(allow)),
        "claude-native",
        env,
        sources,
        args,
    )


def main() -> int:
    """The sandboxed child reads JSON only; it never starts a CLI, hook or MCP server."""
    if len(sys.argv) != 2:
        return 2
    if not all(hasattr(os, flag) for flag in ("O_NONBLOCK", "O_NOFOLLOW")):
        return 2
    try:
        descriptor = os.open(sys.argv[1], os.O_RDONLY | os.O_NONBLOCK | os.O_NOFOLLOW)
        with os.fdopen(descriptor, "rb") as stream:
            if not stat.S_ISREG(os.fstat(stream.fileno()).st_mode):
                return 2
            raw = stream.read(_MAX_BYTES + 1)
        if len(raw) > _MAX_BYTES:
            return 2
        response: dict[str, object] = {
            "version": 1,
            "request_sha256": hashlib.sha256(raw).hexdigest(),
        }
        try:
            response["denials"] = _scan(json.loads(raw))
        except McpStrictModeError as error:
            response["error_path"] = str(error.path)
        output = json.dumps(response)
        if len(output.encode()) > _MAX_BYTES:
            return 2
        print(output)
        return 0
    except (OSError, ValueError, RecursionError):
        return 2


if __name__ == "__main__":
    raise SystemExit(main())
