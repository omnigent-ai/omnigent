"""``harness: omp-native`` wrap for the native omp (oh-my-pi) TUI.

omp implements pi's ``--mode rpc`` protocol, so the session-side
executor is exactly the pi-native bridge executor — the extension
consumes the same inbox and drives the TUI the same way. What differs
is identity: the harness name, telemetry labels, and the spawned
terminal's executable.

Executable resolution lives in the runner's launch adapter
(:func:`omnigent.runner.native.orchestration._launch_omp`):
``OMNIGENT_OMP_PATH`` (fallback ``omp`` on PATH). Deployments that
need startup file rendering (e.g. a model catalog written from
gateway credentials, which omp cannot read from env) point
``OMNIGENT_OMP_PATH`` at a render-then-exec wrapper script; the core
only needs the final binary to speak pi's RPC protocol.

Registry wiring: the agent row, capabilities, and provider seam all
live in :mod:`omnigent.harness_plugins` (``OMP_NATIVE_CODING_AGENT``,
``_OMP_NATIVE_PROVIDER``); this module is the harness app the
``_HARNESS_MODULES`` map declares for ``"omp-native"``.
"""

from __future__ import annotations

from fastapi import FastAPI

from omnigent.inner.executor import Executor
from omnigent.inner.pi_native_executor import PiNativeExecutor
from omnigent.runtime.harnesses._executor_adapter import ExecutorAdapter


def _build_omp_native_executor() -> Executor:
    """
    Construct the native omp bridge executor.

    omp speaks pi's RPC protocol, so the executor is the pi-native
    bridge executor unchanged; only the harness identity above it
    differs.

    :returns: A :class:`PiNativeExecutor` configured from the harness
        spawn environment.
    """
    return PiNativeExecutor()


def create_app() -> FastAPI:
    """
    Build the ``omp-native`` harness FastAPI app.

    :returns: The FastAPI app from :class:`ExecutorAdapter`.
    """
    adapter = ExecutorAdapter(executor_factory=_build_omp_native_executor)
    return adapter.build()
