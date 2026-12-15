"""Lazy MCP discovery; raw configuration and transport diagnostics stay on the host."""

from __future__ import annotations

import asyncio
import hashlib
import json
import logging
import os
import re
import sys
from collections.abc import Mapping
from dataclasses import asdict
from pathlib import Path
from typing import TypedDict, cast

from cachetools import TTLCache
from mcp.client.stdio import DEFAULT_INHERITED_ENV_VARS, get_default_environment

from omnigent.host.mcp_inventory import (
    ConfiguredMcpServer,
    configured_mcp_servers,
    find_configured_server,
)
from omnigent.inner._proc import remember_process_group, spawn_kwargs
from omnigent.inner._subprocess_lifecycle import terminate_subprocess
from omnigent.runner.identity import strip_runner_auth_secrets
from omnigent.spec.types import MCPServerConfig

PROBE_TIMEOUT_SECONDS = 10.0
PROBE_CACHE_SECONDS = 300.0
MAX_TOOLS = 500
MAX_TOOL_NAME = 256
MAX_TOOL_DESCRIPTION = 300
_HTTP_ENV_VARS = (
    "HTTP_PROXY",
    "HTTPS_PROXY",
    "ALL_PROXY",
    "NO_PROXY",
    "http_proxy",
    "https_proxy",
    "all_proxy",
    "no_proxy",
    "SSL_CERT_FILE",
    "SSL_CERT_DIR",
)


class McpProbeResult(TypedDict):
    tools: list[dict[str, str | None]]
    connection: str
    truncated: bool


def _result(connection: str) -> McpProbeResult:
    return {"tools": [], "connection": connection, "truncated": False}


def _strings(value: object) -> dict[str, str]:
    if not isinstance(value, dict) or not all(
        isinstance(k, str) and isinstance(v, str) for k, v in value.items()
    ):
        raise ValueError("invalid string mapping")
    return dict(value)


def _expand(value: str, harness: str, env: dict[str, str]) -> str:
    if harness == "codex":
        return value

    def replace(match: re.Match[str]) -> str:
        key = match[1]
        if harness == "cursor":
            if key == "userHome":
                return str(Path.home())
            if not key.startswith("env:"):
                raise ValueError("unsupported substitution")
            key = key[4:]
        name, separator, default = key.partition(":-")
        if name in env:
            return env[name]
        if separator:
            return default
        raise ValueError("unresolved substitution")

    return re.sub(r"\$\{([^}]+)\}", replace, value)


def effective_mcp_config(
    server: ConfiguredMcpServer,
    *,
    launch_env: Mapping[str, str] | None = None,
) -> tuple[MCPServerConfig, Path, str]:
    """The connection settings of one configured server.

    ``launch_env`` is the environment the owning session's terminal launches with; the
    process environment is only the fallback for host-level probes. Variable expansion,
    credential variables and the stdio child's inherited environment all read it, so a
    session that overrides or unsets a variable is not served the runner's value.
    """
    raw = server.config
    harness = server.summary["harness"]
    env = dict(launch_env) if launch_env is not None else dict(os.environ)
    if server.plugin_root is not None:
        env["CLAUDE_PLUGIN_ROOT"] = str(server.plugin_root)

    def expand(value: str) -> str:
        return _expand(value, harness, env)

    kind = raw.get("type", "auto")
    if kind not in {"auto", "stdio", "http", "streamable-http", "sse"}:
        raise ValueError("unsupported transport")
    if launch_env is None:
        # A host-level probe resolves against the account home, as it always has.
        cwd = Path.home()
    elif env.get("HOME"):
        cwd = Path(env["HOME"])
    else:
        # A session environment without HOME cannot say where its relative paths live.
        raise ValueError("the launch environment has no HOME")
    if harness == "codex" and "cwd" in raw:
        if not isinstance(raw["cwd"], str):
            raise ValueError("invalid working directory")
        cwd = cwd / Path(raw["cwd"]).expanduser()
    name = server.summary["name"]
    if server.summary["transport"] == "http":
        url = raw.get("url")
        if not isinstance(url, str) or not url:
            raise ValueError("missing URL")
        headers = {
            k: expand(v)
            for k, v in _strings(raw.get("headers", raw.get("http_headers", {}))).items()
        }
        if harness == "codex":
            for header, variable in _strings(raw.get("env_http_headers", {})).items():
                if variable not in env:
                    raise PermissionError("missing credential")
                headers[header] = env[variable]
            token_var = raw.get("bearer_token_env_var")
            if token_var is not None:
                if not isinstance(token_var, str) or not env.get(token_var):
                    raise PermissionError("missing credential")
                headers["Authorization"] = f"Bearer {env[token_var]}"
        config = MCPServerConfig(name=name, transport="http", url=expand(url), headers=headers)
    else:
        command = raw.get("command")
        args = raw.get("args", [])
        if (
            not isinstance(command, str)
            or not command
            or not isinstance(args, list)
            or not all(isinstance(arg, str) for arg in args)
        ):
            raise ValueError("invalid stdio configuration")
        if harness != "codex":
            inherited = strip_runner_auth_secrets(env)
        elif launch_env is None:
            inherited = get_default_environment()
        else:
            # Codex hands a server its own defaults from its launch environment, which
            # can lack some of the runner's (``USER``, ``SHELL``).
            inherited = {
                key: env[key]
                for key in DEFAULT_INHERITED_ENV_VARS
                if key in env and not env[key].startswith("()")
            }
        inherited = {k: v for k, v in inherited.items() if not k.startswith("OMNIGENT_")}
        if harness == "codex":
            variables = raw.get("env_vars", [])
            if not isinstance(variables, list) or not all(
                isinstance(var, str) for var in variables
            ):
                raise ValueError("invalid environment names")
            inherited.update({var: env[var] for var in variables if var in env})
        inherited.update({k: expand(v) for k, v in _strings(raw.get("env", {})).items()})
        config = MCPServerConfig(
            name=name,
            transport="stdio",
            command=expand(command),
            args=[expand(arg) for arg in args],
            env=inherited,
        )
    transport = (
        "sse"
        if kind == "sse"
        else "streamable-http"
        if kind in {"http", "streamable-http"}
        else "auto"
    )
    return config, cwd, transport


# An alias of ``effective_mcp_config`` for callers that import the private name.
_effective_config = effective_mcp_config


class HostMcpTools:
    def __init__(self) -> None:
        self._slots = asyncio.Semaphore(2)
        self._cache: TTLCache[str, McpProbeResult] = TTLCache(maxsize=128, ttl=PROBE_CACHE_SECONDS)

    async def probe(
        self, harness: str, name: str, plugin: str | None = None, source_id: str | None = None
    ) -> McpProbeResult:
        servers = await asyncio.to_thread(configured_mcp_servers)
        server = find_configured_server(harness, name, plugin, source_id, servers=servers)
        try:
            config, cwd, transport = effective_mcp_config(server)
        except PermissionError:
            return _result("needs_auth")
        except (ValueError, TypeError):
            return _result("unsupported")
        payload = json.dumps(
            {
                "config": asdict(config),
                "cwd": str(cwd),
                "transport": transport,
                "network_env": {
                    key: os.environ[key]
                    for key in _HTTP_ENV_VARS
                    if config.transport == "http" and key in os.environ
                },
            },
            sort_keys=True,
        )
        key = hashlib.sha256(payload.encode()).hexdigest()
        cached = self._cache.get(key)
        if cached is not None:
            return cached
        attempted = False
        try:
            async with asyncio.timeout(PROBE_TIMEOUT_SECONDS):
                async with self._slots:
                    cached = self._cache.get(key)
                    if cached is not None:
                        return cached
                    attempted = True
                    result = await _probe_worker(payload)
        except TimeoutError:
            if not attempted:
                raise BlockingIOError("MCP probe capacity exhausted") from None
            result = _result("timeout")
        self._cache[key] = result
        return result


async def _probe_worker(payload: str) -> McpProbeResult:
    # Transport libraries and stdio servers may log secrets. Isolate their output.
    env = get_default_environment()
    env.update(json.loads(payload).get("network_env", {}))
    if "PYTHONPATH" in os.environ:
        env["PYTHONPATH"] = os.environ["PYTHONPATH"]
    process = await asyncio.create_subprocess_exec(
        sys.executable,
        "-P",
        "-m",
        "omnigent.host.mcp_tools",
        stdin=asyncio.subprocess.PIPE,
        stdout=asyncio.subprocess.PIPE,
        stderr=asyncio.subprocess.DEVNULL,
        env=env,
        # Escaped astral Unicode uses up to 12 bytes per capped character.
        limit=4 * 1024 * 1024,
        **spawn_kwargs(),
    )
    remember_process_group(process)
    try:
        assert process.stdin is not None and process.stdout is not None
        process.stdin.write(payload.encode() + b"\n")
        await process.stdin.drain()
        result = cast(McpProbeResult, json.loads(await process.stdout.readline()))
        remember_process_group(process)
        process.stdin.write(b"\n")
        await process.stdin.drain()
        await process.stdout.readline()
        return result
    finally:
        await terminate_subprocess(
            process, label="MCP probe", terminate_timeout=0.5, kill_timeout=0.5
        )


def _text(value: str, limit: int) -> str:
    return "".join(c if c.isprintable() else " " for c in value).strip()[:limit]


def _failure_status(exc: BaseException) -> str:
    import httpx

    if isinstance(exc, httpx.HTTPStatusError) and exc.response.status_code == 401:
        return "needs_auth"
    if isinstance(exc, (TimeoutError, httpx.TimeoutException)):
        return "timeout"
    if isinstance(exc, BaseExceptionGroup):
        for child in exc.exceptions:
            status = _failure_status(child)
            if status != "unreachable":
                return status
    return "unreachable"


async def _worker() -> None:
    from omnigent.tools.mcp import McpServerConnection

    payload = json.loads(sys.stdin.readline())
    connection = McpServerConnection(
        MCPServerConfig(**payload["config"]),
        cwd=Path(payload["cwd"]),
        http_transport=payload["transport"],
        discovery_limit=MAX_TOOLS + 1,
    )
    try:
        tools = await connection.connect()
        result: McpProbeResult = {
            "connection": "connected",
            "tools": [
                {
                    "name": _text(tool.name, MAX_TOOL_NAME),
                    "description": _text(tool.description, MAX_TOOL_DESCRIPTION)
                    if tool.description is not None
                    else None,
                }
                for tool in tools[:MAX_TOOLS]
            ],
            "truncated": len(tools) > MAX_TOOLS,
        }
    except Exception as exc:  # noqa: BLE001 — only the connection enum leaves this process
        result = _result(_failure_status(exc))
    print(json.dumps(result), flush=True)
    await asyncio.to_thread(sys.stdin.readline)
    await connection.close()
    print("closed", flush=True)
    # Stay alive until the parent has reaped every descendant, including detached stdio groups.
    await asyncio.Event().wait()


if __name__ == "__main__":
    logging.disable(logging.CRITICAL)
    asyncio.run(_worker())
