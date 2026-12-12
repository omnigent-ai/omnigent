"""``harness: prime-native`` wrap for the native Prime Agent TUI."""

from __future__ import annotations

from fastapi import FastAPI

from omnigent.inner.executor import Executor
from omnigent.inner.prime_native_executor import PrimeNativeExecutor
from omnigent.runtime.harnesses._executor_adapter import ExecutorAdapter


def _build_prime_native_executor() -> Executor:
    return PrimeNativeExecutor()


def create_app() -> FastAPI:
    adapter = ExecutorAdapter(executor_factory=_build_prime_native_executor)
    return adapter.build()
