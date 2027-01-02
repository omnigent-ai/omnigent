"""Conservative, exact-generation runner stop verification over a host tunnel."""

from __future__ import annotations

import asyncio
import secrets

from omnigent.host.frames import (
    CAP_SESSION_STOP_STATUS,
    HostSessionStopStatusFrame,
    HostSessionStopStatusResultFrame,
    encode_host_frame,
)
from omnigent.server.host_registry import HostRegistry
from omnigent.stores.host_store import HostStore

_STOP_STATUS_TIMEOUT_S = 5.0


async def query_session_stop_status(
    registry: HostRegistry | None,
    host_id: str,
    session_id: str,
    runner_id: str,
    *,
    timeout_s: float = _STOP_STATUS_TIMEOUT_S,
) -> str:
    """Return the exact host answer or a distinct transport/mismatch refusal code."""
    if registry is None:
        return "host_not_connected"
    connection = registry.get(host_id)
    if connection is None:
        return "host_not_connected"
    if CAP_SESSION_STOP_STATUS not in connection.hello.capabilities:
        return "host_upgrade_required"
    request_id = secrets.token_hex(16)
    future: asyncio.Future[HostSessionStopStatusResultFrame] = (
        asyncio.get_running_loop().create_future()
    )
    connection.pending_session_stop_status[request_id] = future
    try:
        registry.send_text(
            connection,
            encode_host_frame(
                HostSessionStopStatusFrame(
                    request_id=request_id, session_id=session_id, runner_id=runner_id
                )
            ),
        )
        result = await asyncio.wait_for(future, timeout=min(timeout_s, _STOP_STATUS_TIMEOUT_S))
        if registry.get(host_id) is not connection:
            return "host_not_connected"
        if result.session_id != session_id or result.runner_id != runner_id:
            return "session_generation_mismatch"
        return result.status
    except TimeoutError:
        return "timeout"
    except ConnectionError:
        return "host_not_connected"
    finally:
        connection.pending_session_stop_status.pop(request_id, None)
        if not future.done():
            future.cancel()


class SessionStopVerificationError(ValueError):
    """A refusal to certify that the requested runner generation has stopped."""

    def __init__(self, code: str) -> None:
        self.code = code
        super().__init__(f"Session stop verification refused: {code}")


async def verify_session_stopped(
    registry: HostRegistry | None,
    host_store: HostStore,
    session_id: str,
    runner_id: str | None,
    host_id: str | None,
    *,
    timeout_s: float = _STOP_STATUS_TIMEOUT_S,
    user_id: str | None = None,
) -> None:
    """Raise a coded refusal unless this exact session's runner process has exited.

    Callers must authorize the operation and guard subsequent writes against binding changes.
    This does not certify the exit of harnesses or their tool children.
    """
    if not runner_id and not host_id:
        raise SessionStopVerificationError("empty_bindings")
    if not runner_id:
        raise SessionStopVerificationError("missing_runner_binding")
    if not host_id:
        raise SessionStopVerificationError("missing_host_binding")
    if await asyncio.to_thread(host_store.get_host, host_id, user_id=user_id) is None:
        raise SessionStopVerificationError("host_deleted")
    status = await query_session_stop_status(
        registry, host_id, session_id, runner_id, timeout_s=timeout_s
    )
    if status != "stopped":
        raise SessionStopVerificationError(status)
