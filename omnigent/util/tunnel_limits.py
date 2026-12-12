"""Size limits and keepalive budget shared by the omnigent WebSocket tunnels.

Canonical home for the tunnel budget, read by all three sides: the server that
terminates the tunnels (``omnigent server``, the OSS Docker entrypoint, and any
launcher that serves ``create_app`` under its own ``uvicorn.run``), the runner
that dials in, and the host. It lives outside ``server/``, ``runner/`` and
``host/`` because none of them owns it — the wire protocol does.
"""

from __future__ import annotations

import math
import os
import random
from typing import TypedDict

RUNNER_TUNNEL_MAX_MESSAGE_BYTES = 100 * 1024 * 1024

# Protocol-level WebSocket keepalive budget for the runner<->server tunnel —
# the websockets library's own PING/PONG (set on the runner's ``connect`` and the
# server's uvicorn). This is DISTINCT from, and a backstop to, the app-level
# liveness loop the server runs (``_ping_loop``: ``PING_INTERVAL_S=30`` x
# ``PING_MISS_THRESHOLD=3`` = 90 s before a peer is declared dead).
#
# Protocol PING/PONG budget: must not be tighter than the server's app-level
# liveness window (PING_INTERVAL_S * PING_MISS_THRESHOLD = 90 s), or healthy-but-busy
# tunnels get dropped mid-stall. test_tunnel_limits.py enforces the >= invariant.
TUNNEL_KEEPALIVE_PING_INTERVAL_S = 30.0
TUNNEL_KEEPALIVE_PING_TIMEOUT_S = 90.0

# Two missed application heartbeats recover idle/subscription-only tunnels
# within an old server's 90-second grace. Request-owned work keeps its tolerance.
RUNNER_TUNNEL_SILENCE_TIMEOUT_S = 2 * TUNNEL_KEEPALIVE_PING_INTERVAL_S

# A 401/403 tunnel refusal (not a ban or a 429) lasts until the credential is renewed
# or the network is allowed again. A client that has connected before retries once
# promptly, then backs off from the base to the cap and keeps retrying there, so it
# reconnects on its own once let back in (at most about 12 tries an hour at the cap).
TUNNEL_AUTH_RETRY_BASE_S = 5.0
TUNNEL_AUTH_RETRY_CAP_S = 300.0
# Each wait, the cap's included, adds up to this fraction of itself in random jitter,
# so clients refused at the same moment don't redial together.
TUNNEL_AUTH_RETRY_JITTER_FRACTION = 0.25
# Overrides the base, scaling the cap with it, so e2e tests can run the whole schedule.
TUNNEL_AUTH_RETRY_BASE_ENV_VAR = "OMNIGENT_TUNNEL_AUTH_RETRY_BASE_S"


def tunnel_auth_retry_delay_s(refusals: int) -> float | None:
    """Return how long to wait after *refusals* 401/403 tunnel refusals in a row.

    :param refusals: Refused upgrades since the client last connected, counting the
        latest.
    :returns: ``None`` after the first refusal, which the caller retries on its usual
        short delay with refreshed credentials. A later refusal waits a backoff that
        doubles from the base to the cap, plus up to a quarter of it in jitter: 5–6.25 s
        after the second refusal and 300–375 s at the cap.
    """
    if refusals < 2:
        return None
    base = _tunnel_auth_retry_base_s()
    cap = base * TUNNEL_AUTH_RETRY_CAP_S / TUNNEL_AUTH_RETRY_BASE_S
    # Bounding the exponent keeps a long outage's count from overflowing the float.
    backoff = min(base * 2 ** min(refusals - 2, 30), cap)
    return backoff + random.uniform(0.0, backoff * TUNNEL_AUTH_RETRY_JITTER_FRACTION)


def _tunnel_auth_retry_base_s() -> float:
    raw = os.environ.get(TUNNEL_AUTH_RETRY_BASE_ENV_VAR)
    try:
        base = float(raw) if raw else TUNNEL_AUTH_RETRY_BASE_S
    except ValueError:
        return TUNNEL_AUTH_RETRY_BASE_S
    return base if math.isfinite(base) and base > 0 else TUNNEL_AUTH_RETRY_BASE_S


class UvicornTunnelKwargs(TypedDict):
    """The uvicorn settings that terminate omnigent tunnels; see :func:`uvicorn_tunnel_kwargs`."""

    ws_max_size: int
    ws_ping_interval: float
    ws_ping_timeout: float
    timeout_keep_alive: int
    # Whether the server may negotiate permessage-deflate on its WebSockets.
    # Matches uvicorn's own default so omitting the argument changes nothing.
    ws_per_message_deflate: bool


def uvicorn_tunnel_kwargs(*, ws_per_message_deflate: bool = True) -> UvicornTunnelKwargs:
    """
    Return the uvicorn settings a server needs to terminate omnigent tunnels.

    Every launcher that serves :func:`omnigent.server.app.create_app` must spread
    these into its ``uvicorn.run`` / ``uvicorn.Config``, or uvicorn's defaults
    apply: a 16 MiB frame cap and a 20 s/20 s keepalive that closes a
    busy-but-healthy tunnel with ``1011 keepalive ping timeout`` after a ~20 s
    client-path stall, while the runner and host tolerate 90 s.

    Uvicorn reads none of this from the environment (``UVICORN_WS_*`` resolves
    only through its own click CLI, which these launchers bypass), so passing
    them in code is the only way to apply the budget.

    ``ws_per_message_deflate`` defaults to uvicorn's own default (on). Turning it off
    is a CPU lever: per-message DEFLATE cost ~40% of a saturated server process's CPU
    under tunnel-heavy load (measured with a load test; py-spy showed 0% after the
    switch). It trades tunnel bandwidth for server CPU, and uvicorn applies it to every
    WebSocket route, not only the tunnels, so launchers should pass ``False`` only from
    an explicit operator setting.

    :returns: Keyword arguments for ``uvicorn.run`` / ``uvicorn.Config``, e.g.
        ``{"ws_max_size": 104857600, "ws_ping_interval": 30.0,
        "ws_ping_timeout": 90.0, "ws_per_message_deflate": True}``.
    """
    return UvicornTunnelKwargs(
        ws_max_size=RUNNER_TUNNEL_MAX_MESSAGE_BYTES,
        ws_ping_interval=TUNNEL_KEEPALIVE_PING_INTERVAL_S,
        ws_ping_timeout=TUNNEL_KEEPALIVE_PING_TIMEOUT_S,
        # Outlast httpx's 5 s idle expiry so pooled requests do not race a server close.
        timeout_keep_alive=75,
        ws_per_message_deflate=ws_per_message_deflate,
    )
