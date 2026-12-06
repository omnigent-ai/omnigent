"""``harness: muse-native`` wrap (the native Muse Code TUI)."""

from __future__ import annotations

from fastapi import FastAPI

from omnigent.inner.executor import Executor
from omnigent.inner.muse_native_executor import MuseNativeExecutor
from omnigent.runtime.harnesses._executor_adapter import ExecutorAdapter


def _build_muse_native_executor() -> Executor:
    return MuseNativeExecutor()


def create_app() -> FastAPI:
    """Build the ``muse-native`` harness FastAPI app (required entry point)."""
    return ExecutorAdapter(
        executor_factory=_build_muse_native_executor, harness_label="Muse"
    ).build()


__all__ = ["create_app"]
