"""``harness: muse`` wrap (Meta Muse Code via MSP stdio).

Thin module exposing :func:`create_app` and :func:`build_muse_spawn_env`.
Drives ``muse serve`` over NDJSON JSON-RPC 2.0 via
:class:`omnigent.inner.muse.muse_executor.MuseExecutor` and
:class:`omnigent.inner.muse.msp_transport.MspTransport`.
"""

from __future__ import annotations

import dataclasses
import json
import os
import re
from pathlib import Path
from typing import Any

from fastapi import FastAPI

from omnigent.harness_startup_config import resolve_harness_path
from omnigent.inner.executor import Executor
from omnigent.inner.muse.msp_transport import MspTransport
from omnigent.inner.muse.muse_executor import MuseExecutor
from omnigent.inner.muse.runtime_config import load_runtime_config
from omnigent.inner.muse.sandbox_launch import MuseSandbox
from omnigent.runtime.harnesses._executor_adapter import ExecutorAdapter

_ENV_MODEL = "HARNESS_MUSE_MODEL"
_ENV_CWD = "HARNESS_MUSE_CWD"
_ENV_NAME = re.compile(r"^[A-Za-z_][A-Za-z0-9_]*$")


def _set_unless_ambient(env: dict[str, str], name: str, value: object) -> None:
    """Apply spec configuration without overriding process environment config."""
    if name not in os.environ and value is not None:
        env[name] = str(value)


def _passthrough_names(value: object) -> tuple[str, ...]:
    if value is None:
        return ()
    if not isinstance(value, (list, tuple)):
        raise TypeError("executor.config.env_passthrough must be a list of names")
    names: list[str] = []
    for item in value:
        if not isinstance(item, str) or not _ENV_NAME.fullmatch(item):
            raise ValueError(f"invalid environment-variable passthrough name: {item!r}")
        if item not in names:
            names.append(item)
    return tuple(names)


def build_muse_spawn_env(
    spec: Any,
    *,
    cwd: str | Path | None = None,
    workdir: str | Path | None = None,
) -> dict[str, str]:
    """Build the ``HARNESS_MUSE_*`` env-var dict read by :func:`create_app`.

    Environment variables override declarative spec values. ``workdir`` is
    accepted for compatibility with Omnigent's spawn-env builder protocol.
    """
    del workdir
    env: dict[str, str] = {}
    executor = getattr(spec, "executor", None)
    model = getattr(executor, "model", None) or getattr(spec, "model", None)
    _set_unless_ambient(env, _ENV_MODEL, model)
    _set_unless_ambient(env, _ENV_CWD, str(cwd) if cwd is not None else None)
    config = getattr(executor, "config", None)
    config = config if isinstance(config, dict) else {}
    _set_unless_ambient(env, "HARNESS_MUSE_APPROVAL_MODE", config.get("approval_mode"))
    _set_unless_ambient(env, "HARNESS_MUSE_PROVIDER", config.get("provider"))
    reasoning_effort = getattr(executor, "reasoning_effort", None)
    _set_unless_ambient(env, "HARNESS_MUSE_REASONING_EFFORT", reasoning_effort)
    _set_unless_ambient(env, "HARNESS_MUSE_TURN_IDLE_TIMEOUT", config.get("turn_idle_timeout"))

    os_env = getattr(spec, "os_env", None)
    if os_env is not None and "HARNESS_MUSE_OS_ENV" not in os.environ:
        env["HARNESS_MUSE_OS_ENV"] = json.dumps(dataclasses.asdict(os_env))

    names = _passthrough_names(config.get("env_passthrough"))
    if names and "HARNESS_MUSE_ENV_PASSTHROUGH" not in os.environ:
        env["HARNESS_MUSE_ENV_PASSTHROUGH"] = ",".join(names)

    muse_path = resolve_harness_path("muse")
    if muse_path and "OMNIGENT_MUSE_PATH" not in os.environ:
        env["OMNIGENT_MUSE_PATH"] = muse_path
    return env


def _build_muse_executor() -> Executor:
    config = load_runtime_config()
    workspace = os.environ.get(_ENV_CWD) or os.environ.get("OMNIGENT_RUNNER_WORKSPACE")
    # Absolute, because a sandboxed Muse runs in the workspace itself and would
    # resolve a relative session root against it a second time.
    cwd = os.path.abspath(workspace) if workspace else None
    sandbox = MuseSandbox.resolve(config.os_env, cwd=cwd, provider=config.provider)
    if sandbox is not None:
        cwd = str(sandbox.workspace)
    return MuseExecutor(
        lambda: MspTransport(
            idle_timeout=config.turn_idle_timeout,
            env_passthrough=config.env_passthrough,
            provider=config.provider,
            sandbox=sandbox,
        ),
        model=os.environ.get(_ENV_MODEL) or None,
        cwd=cwd,
        approval_mode=config.approval_mode,
        reasoning_effort=config.reasoning_effort,
        provider=config.provider,
    )


def create_app() -> FastAPI:
    """Build the ``muse`` harness FastAPI app (required entry point)."""
    return ExecutorAdapter(executor_factory=_build_muse_executor, harness_label="Muse").build()


__all__ = ["build_muse_spawn_env", "create_app"]
