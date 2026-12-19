"""Validate named, fixed-destination TCP grants."""

from __future__ import annotations

import ipaddress
import re
from collections.abc import Sequence

from omnigent.errors import ErrorCode, OmnigentError

from .datamodel import EgressRuleEntry, TcpEgressRoute

# CSP-internal endpoints that present as globally routable IPs but reach inside
# the cloud tenant (e.g. Azure WireServer). Rejected even when an allowed_cidrs
# entry names them.
_CLOUD_TRAP_NETWORKS: tuple[ipaddress.IPv4Network | ipaddress.IPv6Network, ...] = (
    ipaddress.ip_network("168.63.129.16/32"),
)

_NAME = re.compile(r"[a-z][a-z0-9_-]{0,63}\Z")
_DNS_LABEL = re.compile(r"[A-Za-z0-9](?:[A-Za-z0-9-]{0,61}[A-Za-z0-9])?\Z")
_BLOCKED_ZERO_NETWORK = ipaddress.ip_network("0.0.0.0/8")
_BLOCKED_CONTROL = ipaddress.ip_network("100.100.100.200/32")
_BLOCKED_IPV4_MAPPED = ipaddress.ip_network("::ffff:0:0/96")
_NAT64_WELL_KNOWN_PREFIX = ipaddress.ip_network("64:ff9b::/96")
_BLOCKED_NAT64_LOCAL = ipaddress.ip_network("64:ff9b:1::/48")
_BLOCKED_IPV6_METADATA = (
    ipaddress.ip_network("fd00:ec2::/32"),
    ipaddress.ip_network("fd20:ce::254/128"),
)
_BLOCKED_OVERLAP_NETWORKS: tuple[ipaddress.IPv4Network | ipaddress.IPv6Network, ...] = (
    _BLOCKED_ZERO_NETWORK,
    ipaddress.ip_network("127.0.0.0/8"),
    ipaddress.ip_network("::1/128"),
    ipaddress.ip_network("169.254.0.0/16"),
    ipaddress.ip_network("fe80::/10"),
    _BLOCKED_IPV4_MAPPED,
    _BLOCKED_NAT64_LOCAL,
    *_CLOUD_TRAP_NETWORKS,
    _BLOCKED_CONTROL,
    *_BLOCKED_IPV6_METADATA,
)


def _embedded_nat64_ipv4(address: ipaddress.IPv6Address) -> ipaddress.IPv4Address | None:
    """Extract the embedded IPv4 address from RFC 6052 well-known NAT64 (64:ff9b::/96)."""
    if address in _NAT64_WELL_KNOWN_PREFIX:
        return ipaddress.IPv4Address(int(address) & 0xFFFFFFFF)
    return None


def _is_blocked_cidr_network(
    network: ipaddress.IPv4Network | ipaddress.IPv6Network,
) -> bool:
    if isinstance(network, ipaddress.IPv6Network) and network.overlaps(_NAT64_WELL_KNOWN_PREFIX):
        if network.prefixlen < 96:
            return True
        embedded_v4 = ipaddress.IPv4Network(
            (int(network.network_address) & 0xFFFFFFFF, network.prefixlen - 96),
            strict=True,
        )
        return _is_blocked_cidr_network(embedded_v4)
    return (
        network.prefixlen == 0
        or network.is_loopback
        or network.is_link_local
        or network.is_multicast
        or network.is_unspecified
        or network.is_reserved
        or any(
            network.version == blocked.version and network.overlaps(blocked)
            for blocked in _BLOCKED_OVERLAP_NETWORKS
        )
    )


def parse_allowed_cidrs(raw_cidrs: object, *, label: str) -> tuple[str, ...]:
    """Validate scoped CIDR allowlists, always rejecting blocked/trap ranges.

    :param raw_cidrs: Raw list of CIDR strings (or ``None`` for empty).
    :param label: Field path prefix used in validation error messages.
    :returns: Canonical CIDR strings in input order.
    :raises OmnigentError: If any entry is malformed or overlaps a blocked
        network (loopback, link-local, multicast, unspecified, reserved,
        ``0.0.0.0/8``, IPv4-mapped IPv6, NAT64-embedded blocked IPv4,
        local-use NAT64 ``64:ff9b:1::/48``, or cloud IMDS/trap addresses).
    """
    if raw_cidrs is None:
        return ()
    if not isinstance(raw_cidrs, list) or any(not isinstance(v, str) for v in raw_cidrs):
        raise OmnigentError(
            f"{label}.allowed_cidrs must be a list of CIDRs",
            code=ErrorCode.INVALID_INPUT,
        )
    networks: list[str] = []
    for value in raw_cidrs:
        try:
            network = ipaddress.ip_network(value, strict=True)
        except ValueError as exc:
            raise OmnigentError(
                f"{label}.allowed_cidrs contains invalid CIDR",
                code=ErrorCode.INVALID_INPUT,
            ) from exc
        if _is_blocked_cidr_network(network):
            raise OmnigentError(
                f"{label}.allowed_cidrs includes a blocked or unrestricted network",
                code=ErrorCode.INVALID_INPUT,
            )
        networks.append(str(network))
    return tuple(networks)


def is_blocked_tcp_address(
    address: ipaddress.IPv4Address | ipaddress.IPv6Address,
) -> bool:
    """Exclude local, reserved, and cloud-control destinations even with a CIDR.

    Well-known NAT64 addresses (``64:ff9b::/96``) are classified by their
    embedded IPv4 address so public DNS64 destinations continue to work while
    translated loopback, link-local, and cloud-control addresses are denied.
    """
    if isinstance(address, ipaddress.IPv6Address):
        if address.ipv4_mapped is not None:
            return True
        nat64_v4 = _embedded_nat64_ipv4(address)
        if nat64_v4 is not None:
            return is_blocked_tcp_address(nat64_v4)
    return (
        address.is_loopback
        or address.is_link_local
        or address.is_multicast
        or address.is_unspecified
        or address.is_reserved
        or address in _BLOCKED_ZERO_NETWORK
        or any(
            address in network
            for network in (
                _BLOCKED_NAT64_LOCAL,
                *_CLOUD_TRAP_NETWORKS,
                _BLOCKED_CONTROL,
                *_BLOCKED_IPV6_METADATA,
            )
        )
    )


def is_public_tcp_address(address: ipaddress.IPv4Address | ipaddress.IPv6Address) -> bool:
    """Classify public destinations, resolving well-known NAT64 via embedded IPv4."""
    if isinstance(address, ipaddress.IPv6Address):
        nat64_v4 = _embedded_nat64_ipv4(address)
        if nat64_v4 is not None:
            return is_public_tcp_address(nat64_v4)
        if address.is_site_local or address in _BLOCKED_NAT64_LOCAL:
            return False
    return address.is_global


def parse_tcp_egress(
    raw: object, *, egress_rules: Sequence[EgressRuleEntry] = ()
) -> list[TcpEgressRoute] | None:
    """Reject broad, ambiguous, or HTTP-overlapping opaque TCP routes."""
    if raw is None:
        return None
    if not isinstance(raw, list) or not raw:
        raise OmnigentError("os_env.sandbox.tcp_egress must be a non-empty list")
    if egress_rules:
        raise OmnigentError(
            "os_env.sandbox.tcp_egress cannot coexist with HTTP egress_rules: "
            "an opaque route could bypass HTTP method and path restrictions via a DNS alias"
        )
    routes: list[TcpEgressRoute] = []
    names: set[str] = set()
    for index, entry in enumerate(raw):
        label = f"os_env.sandbox.tcp_egress[{index}]"
        if not isinstance(entry, dict) or set(entry) - {"name", "host", "port", "allowed_cidrs"}:
            raise OmnigentError(f"{label} must be a mapping with supported fields only")
        name = entry.get("name")
        if not isinstance(name, str) or not _NAME.fullmatch(name) or name in names:
            raise OmnigentError(f"{label}.name must be unique and ASCII lowercase")
        host = entry.get("host")
        if not isinstance(host, str):
            raise OmnigentError(f"{label}.host must be an exact ASCII DNS name or IP address")
        try:
            address = ipaddress.ip_address(host)
        except ValueError:
            address = None
            if not 1 <= len(host) <= 253 or not all(
                _DNS_LABEL.fullmatch(part) for part in host.split(".")
            ):
                raise OmnigentError(
                    f"{label}.host must be an exact ASCII DNS name or IP address"
                ) from None
        if address is not None and is_blocked_tcp_address(address):
            raise OmnigentError(f"{label}.host is a blocked address")
        host = str(address) if address is not None else host.lower()
        port = entry.get("port")
        if type(port) is not int or not 1 <= port <= 65535:
            raise OmnigentError(f"{label}.port must be an integer from 1 to 65535")
        if port in (80, 443):
            raise OmnigentError(f"{label} overlaps HTTP egress or a standard HTTP port")
        raw_cidrs = entry.get("allowed_cidrs", [])
        networks = parse_allowed_cidrs(raw_cidrs, label=label)
        if address is not None:
            if networks:
                allowed = any(address in ipaddress.ip_network(value) for value in networks)
            else:
                allowed = is_public_tcp_address(address)
            if not allowed:
                raise OmnigentError(f"{label}.host is outside its allowed addresses")
        names.add(name)
        routes.append(TcpEgressRoute(name, host, port, networks))
    return routes


def normalize_tcp_egress(
    routes: Sequence[TcpEgressRoute], *, egress_rules: Sequence[EgressRuleEntry] = ()
) -> list[TcpEgressRoute]:
    """Validate routes supplied by code as strictly as those supplied by YAML."""
    if not routes:
        raise ValueError("TCP egress requires at least one route")
    result = parse_tcp_egress(
        [
            {
                "name": route.name,
                "host": route.host,
                "port": route.port,
                "allowed_cidrs": list(route.allowed_cidrs),
            }
            for route in routes
        ],
        egress_rules=egress_rules,
    )
    assert result is not None
    return result
