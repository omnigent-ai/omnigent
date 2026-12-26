"""``harness: genie-native`` wrap (the native GitHub Genie TUI).

Thin module exposing :func:`create_app` — the entry point the shared
:mod:`omnigent.runtime.harnesses._runner` invokes after the parent process
resolves ``"genie-native"`` to this module via
:data:`omnigent.runtime.harnesses._HARNESS_MODULES`.

Wraps a :class:`omnigent.inner.genie_native_executor.GenieNativeExecutor`,
which injects web-UI messages into the running ``genie`` TUI's pane (launched
by ``omnigent run --harness genie-native`` in the session terminal). The bridge dir is read from
:data:`~omnigent.harnesses.genie_native.bridge.BRIDGE_DIR_ENV_VAR` in the
spawn env.

Tool policies: in this first cut, genie runs its tools inside its own TUI and
gates them with its own in-terminal approval (like goose-/cursor-native), which
Omnigent does not intercept; the embedded pane renders those prompts directly.
See ``docs/GENIE_NATIVE_DESIGN.md``.
"""

from __future__ import annotations

from fastapi import FastAPI

from omnigent.inner.executor import Executor
from omnigent.inner.genie_native_executor import GenieNativeExecutor
from omnigent.runtime.harnesses._executor_adapter import ExecutorAdapter


def _build_genie_native_executor() -> Executor:
    """Construct a :class:`GenieNativeExecutor` (reads the bridge dir from env)."""
    return GenieNativeExecutor()


def create_app() -> FastAPI:
    """Build the genie-native harness's FastAPI app (required entry point)."""
    adapter = ExecutorAdapter(executor_factory=_build_genie_native_executor)
    return adapter.build()
