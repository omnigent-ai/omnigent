"""Where an agent's browser may go: the desktop app's agent navigation policy, in Python.

A port of ``web/electron/src/browserUrlPolicy.js`` (``isAgentNavigationAllowed``
and ``checkAgentNavigation``) for the host-owned Chrome. Only http(s) URLs to
public hosts are allowed; with ``allow_localhost`` (the agent's own host) the
exact loopback names and ``*.localhost`` are too. A named host must resolve, and
only to public addresses. The messages are the desktop's, word for word.

``web/electron/test/fixtures/agent-navigation-policy.json`` holds cases both
implementations are tested against, so they can't drift apart unnoticed.
"""

from __future__ import annotations

import asyncio
import ipaddress
import socket
from collections.abc import Awaitable, Callable
from typing import Final
from urllib.parse import urlsplit

from omnigent.runner.slow_io import run_slow_io

_ALLOWED_SCHEMES: Final[frozenset[str]] = frozenset({"http", "https"})
# How long a name's lookup may take before the address counts as not public.
_RESOLVE_TIMEOUT_S: Final[float] = 5.0
# Exact loopback names an eligible context may open without an IP check.
_LOOPBACK_HOSTS: Final[frozenset[str]] = frozenset({"localhost", "127.0.0.1", "::1"})

Resolver = Callable[[str], Awaitable[list[str]]]


def _blocked_ipv4(address: ipaddress.IPv4Address) -> bool:
    """True outside public unicast space, by the desktop's ranges (stricter than ``ssrf.py``)."""
    a, b, c, _ = address.packed
    if a in {0, 10, 127}:
        return True
    if a == 100 and 64 <= b <= 127:
        return True
    if a == 169 and b == 254:
        return True
    if a == 172 and 16 <= b <= 31:
        return True
    if a == 192 and b == 168:
        return True
    if a == 192 and b == 0 and c in {0, 2}:
        return True
    if a == 198 and b in {18, 19}:
        return True
    if a == 198 and b == 51 and c == 100:
        return True
    if a == 203 and b == 0 and c == 113:
        return True
    return a >= 224


def _blocked_ipv6(address: ipaddress.IPv6Address) -> bool:
    groups = [int.from_bytes(address.packed[i : i + 2], "big") for i in range(0, 16, 2)]
    g0, g1, g2, g3, g4, g5 = groups[:6]
    embedded = ipaddress.IPv4Address(address.packed[12:])
    if g0 == 0 and g1 == g2 == g3 == g4 == 0 and g5 == 0xFFFF:
        return _blocked_ipv4(embedded)  # IPv4-mapped
    if g0 == 0x64 and g1 == 0xFF9B and g2 == g3 == g4 == g5 == 0:
        return _blocked_ipv4(embedded)  # NAT64
    if g0 & 0xE000 != 0x2000:
        return True  # only 2000::/3 is global unicast
    if g0 == 0x2001 and g1 < 0x200:
        return True
    if g0 == 0x2001 and g1 == 0xDB8:
        return True
    if g0 == 0x3FFF and g1 < 0x1000:
        return True
    return g0 == 0x2002  # 6to4 can embed any IPv4


def _ip(text: str) -> ipaddress.IPv4Address | ipaddress.IPv6Address | None:
    bare = text[1:-1] if text.startswith("[") and text.endswith("]") else text
    try:
        return ipaddress.ip_address(bare.split("%", 1)[0])
    except ValueError:
        return None


def is_internal_address(address: str) -> bool:
    """True if *address* isn't publicly routable; anything that isn't an IP counts as internal."""
    parsed = _ip(address)
    if parsed is None:
        return True
    return _blocked_ipv4(parsed) if parsed.version == 4 else _blocked_ipv6(parsed)


def _canonical_host(hostname: str) -> str:
    """The host as a URL parser serializes it: IPv4 in dotted-quad, whatever form it was given."""
    host = hostname.lower()
    labels = host.rstrip(".").split(".")
    if labels and labels[-1] and (labels[-1].isdigit() or labels[-1].startswith("0x")):
        try:
            return socket.inet_ntoa(socket.inet_aton(host.rstrip(".")))
        except OSError:
            return host
    return host


def _is_localhost_subdomain(hostname: str) -> bool:
    if not hostname.endswith(".localhost"):
        return False
    return all(label for label in hostname[: -len(".localhost")].split("."))


def _is_loopback_name(hostname: str) -> bool:
    return hostname in _LOOPBACK_HOSTS or _is_localhost_subdomain(hostname)


def _blocked_hostname(hostname: str) -> bool:
    host = hostname.lower().removesuffix(".")
    if host in {"localhost", ""} or host.endswith(".localhost"):
        return True
    return _ip(host) is not None and is_internal_address(host)


def _display_host(hostname: str) -> str:
    """The host as the desktop's messages name it: an IPv6 literal in brackets."""
    return f"[{hostname}]" if ":" in hostname else hostname


def _browser_slashes(url: str) -> str:
    """*url* with backslashes read as a browser reads them in a web URL: as slashes."""
    scheme, separator, rest = url.partition(":")
    if separator and scheme.lower() in {"http", "https", "ws", "wss"}:
        return f"{scheme}:{rest.replace(chr(92), '/')}"
    return url


def _parse(url: object) -> tuple[str, str] | str:
    """``(scheme, canonical host)`` of *url*, or the error that rejects it."""
    if not isinstance(url, str) or not url.strip():
        return "navigation blocked: empty url"
    try:
        parts = urlsplit(_browser_slashes(url.strip()))
        hostname = parts.hostname or ""
    except ValueError:
        return f"navigation blocked: not a valid absolute URL: {url}"
    if not parts.scheme or (not parts.netloc and parts.scheme in _ALLOWED_SCHEMES):
        return f"navigation blocked: not a valid absolute URL: {url}"
    return parts.scheme.lower(), _canonical_host(hostname)


def agent_navigation_error(url: object, *, allow_localhost: bool) -> str | None:
    """
    Why an agent may not open *url*, judged by the URL alone; ``None`` when it may.

    :param url: The address, e.g. ``"https://example.com/"``.
    :param allow_localhost: Whether loopback names are the agent's own host.
    """
    parsed = _parse(url)
    if isinstance(parsed, str):
        return parsed
    scheme, hostname = parsed
    if scheme not in _ALLOWED_SCHEMES:
        return (
            f'navigation blocked: scheme "{scheme}:" is not allowed for agent navigation '
            "(only http/https)"
        )
    if allow_localhost and _is_loopback_name(hostname):
        return None
    if _blocked_hostname(hostname):
        return f'navigation blocked: host "{_display_host(hostname)}" is a loopback/internal host'
    return None


async def resolve_host_addresses(hostname: str) -> list[str]:
    """The addresses the OS resolver gives *hostname*, looked up on the runner's slow-I/O pool."""
    # A stalled lookup's thread outlives its timeout; it must not hold a default-pool worker.
    records = await run_slow_io(socket.getaddrinfo, hostname, None)
    return [str(record[4][0]) for record in records]


async def check_agent_navigation(
    url: str, *, allow_localhost: bool, resolve: Resolver | None = None
) -> str | None:
    """
    :func:`agent_navigation_error`, plus DNS: a named host must resolve, only to public addresses.

    :returns: Why the agent may not open *url*, or ``None``.
    """
    error = agent_navigation_error(url, allow_localhost=allow_localhost)
    if error is not None:
        return error
    parsed = _parse(url)
    assert not isinstance(parsed, str)
    hostname = parsed[1]
    if (allow_localhost and _is_loopback_name(hostname)) or _ip(hostname) is not None:
        return None
    try:
        # Bounded, so a slow resolver can't hold a tab's requests; looked up at the
        # call, so a test can stall the resolver itself.
        async with asyncio.timeout(_RESOLVE_TIMEOUT_S):
            addresses = await (resolve or resolve_host_addresses)(hostname)
    except (OSError, UnicodeError, TimeoutError):
        # Unresolvable, a name the resolver can't encode (an overlong label), or too slow.
        addresses = []
    if not addresses or any(is_internal_address(address) for address in addresses):
        # One message for both, so the agent can't probe internal DNS.
        return f'navigation blocked: host "{hostname}" does not resolve to a public address'
    return None


def _is_loopback_address(address: str) -> bool:
    parsed = _ip(address)
    if parsed is not None and parsed.version == 6 and parsed.ipv4_mapped is not None:
        parsed = parsed.ipv4_mapped
    return parsed is not None and parsed.is_loopback


def loopback_port(url: str) -> int | None:
    """The port *url* reaches on this machine's loopback, or ``None`` when it goes elsewhere."""
    try:
        parts = urlsplit(_browser_slashes(url))
        hostname = _canonical_host(parts.hostname or "")
        port = parts.port
    except ValueError:
        return None
    address = _ip(hostname)
    loopback = _is_loopback_name(hostname) or (
        address is not None and _is_loopback_address(hostname)
    )
    if not loopback:
        return None
    return port if port is not None else {"https": 443, "wss": 443}.get(parts.scheme, 80)


def agent_connection_error(url: str, ip: str | None, *, allow_localhost: bool) -> str | None:
    """
    Why an agent may not read what Chrome fetched from *ip* for *url*; ``None`` when it may.

    Judges the address Chrome actually connected to, which catches a DNS answer
    that changed after :func:`check_agent_navigation`. A missing address blocks.

    :param url: The request's URL.
    :param ip: The address Chrome connected to, or ``None``.
    :param allow_localhost: Whether loopback names are the agent's own host.
    """
    try:
        hostname = _canonical_host(urlsplit(_browser_slashes(url)).hostname or "")
    except ValueError:
        hostname = ""
    shown = _display_host(hostname)
    if allow_localhost and hostname in _LOOPBACK_HOSTS:
        return None
    if allow_localhost and _is_localhost_subdomain(hostname):
        # Chrome connects these names to loopback itself; anything else went elsewhere.
        if ip and _is_loopback_address(ip):
            return None
        return f'navigation blocked: host "{shown}" did not connect to a loopback address'
    if not ip:
        return f'navigation blocked: host "{shown}" reported no connected address'
    if is_internal_address(ip):
        return f'navigation blocked: host "{shown}" connected to a non-public address'
    return None
