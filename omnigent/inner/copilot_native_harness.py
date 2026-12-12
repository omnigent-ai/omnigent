"""``harness: copilot-native`` wrap (the native GitHub Copilot TUI).

Thin module exposing :func:`create_app` — the entry point the shared
:mod:`omnigent.runtime.harnesses._runner` invokes after the parent process
resolves ``"copilot-native"`` to this module via
:data:`omnigent.runtime.harnesses._HARNESS_MODULES`.

Wraps a :class:`omnigent.inner.copilot_native_executor.CopilotNativeExecutor`,
which injects web-UI messages into the running ``copilot`` TUI's pane (launched
by ``omnigent copilot`` in the session terminal). The bridge dir is read from
:data:`~omnigent.harnesses.copilot_native.bridge.BRIDGE_DIR_ENV_VAR` in the
spawn env.

Tool policies: in this first cut, copilot runs its tools inside its own TUI and
gates them with its own in-terminal approval (like goose-/cursor-native), which
Omnigent does not intercept; the embedded pane renders those prompts directly.
See ``docs/COPILOT_NATIVE_DESIGN.md``.
"""

from __future__ import annotations

from fastapi import FastAPI

from omnigent.inner.copilot_native_executor import CopilotNativeExecutor
from omnigent.inner.executor import Executor
from omnigent.runtime.harnesses._executor_adapter import ExecutorAdapter


def _build_copilot_native_executor() -> Executor:
    """Construct a :class:`CopilotNativeExecutor` (reads the bridge dir from env)."""
    return CopilotNativeExecutor()


def create_app() -> FastAPI:
    """Build the copilot-native harness's FastAPI app (required entry point)."""
    adapter = ExecutorAdapter(executor_factory=_build_copilot_native_executor)
    return adapter.build()
