"""Timeout policies used by the Python SDK HTTP client."""

from __future__ import annotations

import httpx

# Inline host launch can wait up to 3600s on the server, plus workspace checks
# and response delivery. Keep ordinary requests on the caller's own timeout.
_HOST_LAUNCH_READ_TIMEOUT_S = 3660.0

# The server holds a posted input until the session's runner can take it: up to
# 60 s for a runner its host reports alive, then a 10 s relaunch and 60 s for the
# new runner to connect, or 240 s by default to wake a managed host. Wait past
# the longest of these. tests/frontends/sdk pins it against the server's values.
_HELD_INPUT_READ_TIMEOUT_S = 270.0

# Tool execution can leave an SSE connection idle for several minutes. This
# timeout is applied explicitly by streaming endpoints; ordinary requests use
# the timeout configured on ``OmnigentClient``.
_SSE_TIMEOUT = httpx.Timeout(
    connect=30.0,
    read=600.0,
    write=30.0,
    pool=30.0,
)
