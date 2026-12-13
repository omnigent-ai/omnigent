"""Bridge helpers for the native omp (oh-my-pi) harness.

omp speaks pi's ``--mode rpc`` protocol, so the bridge files, config
shape, and input-readiness probe are exactly the pi-native bridge's.
Re-export them under omp-native names so the provider seam can point
at ``omnigent.harnesses.omp_native.bridge`` without duplicating logic.
"""

from __future__ import annotations

from omnigent.harnesses.pi_native.bridge import (
    build_pi_native_spawn_env,
    native_input_ready,
)

__all__ = [
    "build_omp_native_spawn_env",
    "native_input_ready",
]


def build_omp_native_spawn_env(conversation_id: str) -> dict[str, str]:
    """
    Build spawn env for the ``omp-native`` harness process.

    Identical to the pi-native spawn env: omp consumes the same bridge
    directory and request-session id variables.

    :param conversation_id: Omnigent conversation id.
    :returns: Environment variables needed by the omp harness executor.
    """
    return build_pi_native_spawn_env(conversation_id)
