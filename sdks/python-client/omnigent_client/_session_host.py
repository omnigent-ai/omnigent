"""Session host routing, when the ``omnigent`` package is installed.

The routing cache and transport live in ``omnigent.session_host``. A
client-only install has neither, so it keeps httpx's default transport and
sends each request to the host the caller addressed.
"""

from __future__ import annotations

from typing import Any

# Local httpx metadata naming the host a request was addressed to; never sent as a header.
# Must match ``omnigent.session_host.REQUEST_HOST_EXTENSION``.
REQUEST_HOST_EXTENSION = "omnigent_host_id"


def set_session_host(session_id: str, host_id: str | None) -> None:
    """Record a session's host in the server package's routing cache, if installed."""
    try:
        from omnigent.session_host import set_session_host as record
    except ImportError:
        return
    record(session_id, host_id)


def default_transport(*, trust_env: bool) -> Any | None:
    """Return the session routing transport, or ``None`` to keep httpx's default."""
    try:
        from omnigent.session_host import SessionRoutingTransport
    except ImportError:
        return None
    return SessionRoutingTransport(trust_env=trust_env)
