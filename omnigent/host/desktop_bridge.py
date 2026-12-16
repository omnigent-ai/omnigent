"""Bridge a server desktop data socket to the host's local VNC server.

The host advertises ``desktop_vnc_v1`` only when ``OMNIGENT_DESKTOP_VNC_ADDR``
names a ``host:port``. The bridge is an opaque byte pipe: RFB is negotiated
end to end by the browser's noVNC and the VNC server.
"""

from __future__ import annotations

import os
from collections.abc import Mapping
from typing import Final

DESKTOP_VNC_ADDR_ENV: Final = "OMNIGENT_DESKTOP_VNC_ADDR"


def parse_vnc_addr(raw: str) -> tuple[str, int] | None:
    """
    Parse a VNC server address.

    :param raw: ``host:port``, e.g. ``"127.0.0.1:5900"`` or ``"[::1]:5900"``.
    :returns: ``(host, port)``, or ``None`` when *raw* isn't a usable address.
    """
    host, sep, port_text = raw.strip().rpartition(":")
    if not sep:
        return None
    if host.startswith("[") and host.endswith("]"):
        host = host[1:-1]
    if not host or not port_text.isdigit():
        return None
    port = int(port_text)
    if not 0 < port < 65536:
        return None
    return host, port


def desktop_vnc_addr_from_env(environ: Mapping[str, str] | None = None) -> tuple[str, int] | None:
    """
    Read the host's VNC server address setting.

    :param environ: Environment to read; defaults to the process environment.
    :returns: The parsed address, or ``None`` when unset or malformed.
    """
    raw = (os.environ if environ is None else environ).get(DESKTOP_VNC_ADDR_ENV)
    return parse_vnc_addr(raw) if raw else None
