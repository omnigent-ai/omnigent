"""Loopback port-forward relay for the runner.

The runner's ``WS /v1/sessions/{session_id}/resources/ports/{port}/connect``
route dials only ``127.0.0.1:{port}`` on its own host: the route takes a
port, never a host, so the target is loopback by construction. These
helpers decide which ports may be dialled at all, and
:func:`relay_loopback_port` runs the relay itself.
"""

from __future__ import annotations

import asyncio
import contextlib
import ipaddress
import logging
import os
from pathlib import Path
from typing import TYPE_CHECKING

from omnigent.terminals.ws_common import (
    WS_CLOSE_PORT_FORWARD_DENIED,
    WS_CLOSE_PORT_UNREACHABLE,
)

if TYPE_CHECKING:
    from fastapi import WebSocket

_logger = logging.getLogger("omnigent.runner.app")

# Environment variable carrying a comma-separated denylist of ports the
# relay must never dial, e.g. ``"6767,8080"`` for sidecar admin ports.
PORT_FORWARD_DENYLIST_ENV = "OMNIGENT_PORT_FORWARD_DENYLIST"

# Well-known loopback services a forwarded dev server must never be
# able to reach through the relay: the runner's own HTTP listener is
# not on the loopback dial path, but deployments may add their admin
# ports here via :data:`PORT_FORWARD_DENYLIST_ENV`.
DEFAULT_DENYLIST: frozenset[int] = frozenset()


def parse_port_denylist(raw: str | None) -> frozenset[int]:
    """Parse a comma-separated port denylist, ignoring bad entries.

    :param raw: Raw denylist value, e.g. ``"6767, 8080"``.
    :returns: The denylisted ports as a set of ints.
    """
    if not raw:
        return frozenset()
    ports: set[int] = set()
    for part in raw.split(","):
        part = part.strip()
        if not part:
            continue
        try:
            port = int(part, 10)
        except ValueError:
            continue
        if 1 <= port <= 65535:
            ports.add(port)
    return frozenset(ports)


def port_forward_denylist() -> frozenset[int]:
    """Return the deployment-configured port denylist.

    :returns: The default denylist plus any ports named in
        :data:`PORT_FORWARD_DENYLIST_ENV`.
    """
    return DEFAULT_DENYLIST | parse_port_denylist(os.environ.get(PORT_FORWARD_DENYLIST_ENV))


def validate_loopback_port(port: int, denylist: frozenset[int] | None = None) -> None:
    """Reject a port the loopback relay must not dial.

    :param port: Candidate loopback port.
    :param denylist: Ports to refuse; defaults to the deployment
        denylist from :func:`port_forward_denylist`.
    :raises ValueError: When the port is out of range or denylisted.
    """
    if not isinstance(port, int) or isinstance(port, bool) or not 1 <= port <= 65535:
        raise ValueError(f"invalid port: {port!r}")
    blocked = port_forward_denylist() if denylist is None else denylist
    if port in blocked:
        raise ValueError(f"port {port} is denylisted for port forwarding")


def list_loopback_listening_ports(proc_net_dir: str | os.PathLike[str] = "/proc/net") -> list[int]:
    """List TCP ports with a loopback listener in this network namespace.

    Reads ``tcp`` and ``tcp6`` under *proc_net_dir* and keeps sockets
    in the LISTEN state whose local address is loopback or wildcard —
    a wildcard socket is reachable through a loopback dial, any other
    bound address is not. This is the same namespace the relay dials,
    so a listed port is exactly one the relay can reach.

    Only TCP LISTEN sockets are visible: the list cannot name the
    process behind a port, cannot see UDP, cannot see ports that
    listen briefly between polls, and is empty on non-Linux hosts
    where ``/proc/net`` is absent. Missing files and malformed lines
    are skipped; the function never raises.

    :param proc_net_dir: Directory holding ``tcp`` and ``tcp6``,
        e.g. ``"/proc/net"``.
    :returns: Sorted unique listening loopback ports.
    """
    ports: set[int] = set()
    for name, width in (("tcp", 8), ("tcp6", 32)):
        try:
            lines = (Path(proc_net_dir) / name).read_text(encoding="ascii").splitlines()
        except (OSError, UnicodeDecodeError):
            continue
        for line in lines[1:]:
            try:
                port = _parse_proc_net_listening_port(line, width)
            except (ValueError, IndexError):
                continue
            if port is not None:
                ports.add(port)
    return sorted(ports)


def _parse_proc_net_listening_port(line: str, hex_ip_width: int) -> int | None:
    """Parse one ``/proc/net/tcp`` line into its loopback LISTEN port.

    :param line: One row, e.g. ``"  0: 0100007F:0BB8 ... 0A ..."``.
    :param hex_ip_width: Hex digits of the local address — 8 for
        ``tcp``, 32 for ``tcp6``.
    :returns: The port when the socket listens on loopback or a
        wildcard address, else ``None``.
    :raises ValueError: When the row is malformed.
    """
    fields = line.split()
    local_address = fields[1]
    state = fields[3]
    if state.upper() != "0A":
        return None
    hex_ip, _, hex_port = local_address.partition(":")
    if len(hex_ip) != hex_ip_width or not hex_port:
        raise ValueError(f"malformed local address: {local_address!r}")
    port = int(hex_port, 16)
    if not 1 <= port <= 65535:
        raise ValueError(f"port out of range: {port}")
    raw = bytes.fromhex(hex_ip)
    # /proc hex addresses are word-wise little-endian: reverse each
    # 4-byte group before comparing.
    address_bytes = b"".join(raw[start : start + 4][::-1] for start in range(0, len(raw), 4))
    address = ipaddress.ip_address(address_bytes)
    if address.is_loopback or address.is_unspecified:
        return port
    return None


async def relay_loopback_port(
    websocket: WebSocket,
    session_id: str,
    port: int,
) -> None:
    """Relay one WebSocket to a loopback TCP port on this host.

    Opens a TCP connection to ``127.0.0.1:{port}`` and pipes bytes
    both ways as binary WebSocket frames. The server route
    authorizes the caller before the tunnel reaches this handler;
    this handler only validates the port and dials it. Forwarded
    bytes are never logged or added to the session transcript.

    :param websocket: The accepted-or-to-be-accepted runner-side
        WebSocket.
    :param session_id: Session the forward belongs to, for logs.
    :param port: Loopback port to dial on this host.
    """
    try:
        validate_loopback_port(port)
    except ValueError as exc:
        await websocket.close(
            code=WS_CLOSE_PORT_FORWARD_DENIED,
            reason=str(exc),
        )
        return
    await websocket.accept()
    started_at = asyncio.get_running_loop().time()
    bytes_in = 0
    bytes_out = 0
    try:
        reader, writer = await asyncio.open_connection("127.0.0.1", port)
    except OSError:
        await websocket.close(
            code=WS_CLOSE_PORT_UNREACHABLE,
            reason=f"nothing listening on 127.0.0.1:{port}",
        )
        return
    _logger.info(
        "port forward connected for session %s port %s",
        session_id,
        port,
    )

    async def _ws_to_tcp() -> None:
        nonlocal bytes_in
        try:
            while True:
                msg = await websocket.receive()
                if msg.get("type") == "websocket.disconnect":
                    return
                data = msg.get("bytes")
                if data is None:
                    continue
                bytes_in += len(data)
                writer.write(bytes(data))
                await writer.drain()
        except Exception:  # noqa: BLE001 -- any side failing ends the relay
            return

    async def _tcp_to_ws() -> None:
        nonlocal bytes_out
        try:
            while True:
                data = await reader.read(65536)
                if not data:
                    return
                bytes_out += len(data)
                await websocket.send_bytes(data)
        except Exception:  # noqa: BLE001 -- any side failing ends the relay
            return

    ws_to_tcp = asyncio.create_task(_ws_to_tcp())
    tcp_to_ws = asyncio.create_task(_tcp_to_ws())
    try:
        done, _pending = await asyncio.wait(
            {ws_to_tcp, tcp_to_ws},
            return_when=asyncio.FIRST_COMPLETED,
        )
        for task in done:
            with contextlib.suppress(asyncio.CancelledError):
                await task
    finally:
        ws_to_tcp.cancel()
        tcp_to_ws.cancel()
        with contextlib.suppress(asyncio.CancelledError):
            await asyncio.gather(ws_to_tcp, tcp_to_ws, return_exceptions=True)
        writer.close()
        with contextlib.suppress(Exception):
            await writer.wait_closed()
        _logger.info(
            "port forward closed for session %s port %s bytes_in=%s bytes_out=%s duration_s=%.1f",
            session_id,
            port,
            bytes_in,
            bytes_out,
            asyncio.get_running_loop().time() - started_at,
        )
        with contextlib.suppress(RuntimeError):
            await websocket.close(code=1000, reason="")
