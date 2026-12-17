"""Egress rule parsing and matching.

Rules use a simple DSL: ``METHODS host/path/pattern``

Examples:

.. code-block:: text

    "GET api.github.com/orgs/myorg/**"       # GET only, specific path
    "GET,POST api.github.com/repos/myorg/**"  # Multiple methods
    "* pypi.org/**"                           # Any method
    "GET *.github.com/**"                     # Wildcard subdomain

- **Methods**: comma-separated HTTP verbs, or ``*`` for any.
- **Host**: exact match, or ``*.domain`` for wildcard subdomains.
- **Path**: glob — ``*`` matches one segment, ``**`` matches any depth.
- Default deny: requests not matching any rule are blocked.
"""

from __future__ import annotations

import re
from collections.abc import Mapping, Sequence
from dataclasses import dataclass
from typing import Literal
from urllib.parse import unquote

from omnigent.inner.datamodel import EgressRuleEntry, GrpcEgressRuleSpec

# Strict DNS hostname grammar: ASCII letters, digits, dot, hyphen.
#
# Every byte outside this set is rejected — that single allowlist
# subsumes the full set of parser-differential / smuggling vectors
# called out by Anthropic's Claude Code sandbox-runtime CVE-class fix
# in 0.0.43:
#
# - ``\x00``: libc ``getaddrinfo`` truncates at NUL while Python
#   ``str.endswith`` treats it as an ordinary code unit, letting
#   ``attacker.com\x00.allowed.com`` slip past a ``*.allowed.com``
#   wildcard rule and then resolve to ``attacker.com``.
# - ``%``: percent-encoding smuggling. Many HTTP clients percent-
#   decode authority parts inconsistently from the rule layer, so
#   a host like ``attacker.com%2e.allowed.com`` opens another
#   client-vs-proxy parser differential.
# - ``\r`` / ``\n``: HTTP header / request smuggling via embedded
#   newlines in the host (CRLF injection class).
# - Whitespace, brackets, colons, ``@``, ``?``, ``#``, ``/``: any
#   byte that could feed a downstream URL / authority parser quirk.
#
# Trade-off: IPv6 literals (``[::1]``) and Unicode IDNs are rejected
# by this check. The proxy never supported IPv6 literals end-to-end
# (``_parse_host_port`` uses ``rsplit(':', 1)``), and IDN clients are
# expected to punycode (``xn--``) before egress — both are documented
# limitations, not regressions.
_DNS_SAFE_HOST_RE = re.compile(r"\A[A-Za-z0-9.\-]+\Z")


def is_dns_safe_host(host: str) -> bool:
    """Return ``True`` iff *host* contains only DNS-safe ASCII bytes.

    Rejects any character outside ``[A-Za-z0-9.-]``. See the module-
    level comment on ``_DNS_SAFE_HOST_RE`` for the full list of
    parser-differential smuggling vectors this single allowlist
    forecloses.

    :param host: The hostname extracted from a CONNECT target or an
        ``urlparse``-d HTTP URL.
    :returns: Whether *host* is safe to feed to the rule matcher and
        to ``socket.getaddrinfo``.
    """
    return bool(host) and _DNS_SAFE_HOST_RE.match(host) is not None


_GRPC_SERVICE_PATTERN_RE = re.compile(r"\A[A-Za-z0-9_.*\-]+\Z")
_GRPC_METHOD_PATTERN_RE = re.compile(r"\A[A-Za-z0-9_*]+\Z")
_GRPC_REQUEST_SERVICE_RE = re.compile(r"\A[A-Za-z0-9_.\-]+\Z")
_GRPC_REQUEST_METHOD_RE = re.compile(r"\A[A-Za-z0-9_]+\Z")


def _parse_grpc_request_path(path: str) -> tuple[str, str] | None:
    """Parse an inbound gRPC HTTP/2 ``:path`` strictly as ``/<service>/<method>``."""
    if not path.startswith("/") or ".." in path:
        return None
    parts = path[1:].split("/")
    if len(parts) != 2:
        return None
    service, rpc_method = parts
    if (
        not service
        or not rpc_method
        or _GRPC_REQUEST_SERVICE_RE.match(service) is None
        or _GRPC_REQUEST_METHOD_RE.match(rpc_method) is None
    ):
        return None
    return service, rpc_method


def _parse_grpc_method_pattern(raw_pattern: str) -> tuple[str, str, str]:
    """Validate one gRPC method pattern (``'*'`` or ``'Service/Method'``).

    Returns ``(canonical_pattern, service_glob, method_glob)``.
    """
    pattern = raw_pattern.strip()
    if not pattern:
        raise ValueError("Empty gRPC method pattern")
    if pattern == "*":
        return "*", "*", "*"
    if pattern.startswith("/"):
        raise ValueError(
            f"gRPC method pattern {raw_pattern!r} must use 'Service/Method' without a leading '/'"
        )
    if ".." in pattern:
        raise ValueError(f"gRPC method pattern {raw_pattern!r} contains forbidden '..'")
    parts = pattern.split("/")
    if len(parts) != 2:
        raise ValueError(
            f"gRPC method pattern must be 'Service/Method' or '*', got: {raw_pattern!r}"
        )
    service_glob, method_glob = parts
    if (
        not service_glob
        or not method_glob
        or _GRPC_SERVICE_PATTERN_RE.match(service_glob) is None
        or _GRPC_METHOD_PATTERN_RE.match(method_glob) is None
    ):
        raise ValueError(f"Invalid gRPC method pattern: {raw_pattern!r}")
    return f"{service_glob}/{method_glob}", service_glob, method_glob


@dataclass(frozen=True)
class EgressRule:
    """A single parsed HTTP or gRPC egress rule.

    :param methods: Allowed HTTP methods as upper-case strings, or
        ``{"*"}`` for any method. Always ``{"POST"}`` for gRPC rules.
    :param host_pattern: Host match pattern, e.g. ``"api.github.com"``
        or ``"*.github.com"`` for wildcard subdomains.
    :param path_pattern: Path glob, e.g. ``"/repos/myorg/**"``.
    :param port: Optional exact TCP port, e.g. ``444``. ``None`` matches
        any port (preserves backwards compatibility with portless HTTP rules).
    :param protocol: ``"http"`` (default) or ``"grpc"``. A ``"grpc"`` rule only
        matches HTTP/2 ``POST`` requests with ``content-type: application/grpc*``
        and strict ``/<service>/<method>`` paths.
    :param grpc_service_pattern: Service glob for ``protocol == "grpc"``.
    :param grpc_method_pattern: Method glob for ``protocol == "grpc"``.
    """

    methods: frozenset[str]
    host_pattern: str
    path_pattern: str
    port: int | None = None
    protocol: Literal["http", "grpc"] = "http"
    grpc_service_pattern: str | None = None
    grpc_method_pattern: str | None = None

    def matches(
        self,
        method: str,
        host: str,
        path: str,
        port: int | None = None,
        *,
        is_grpc: bool = False,
    ) -> bool:
        """Return True if *method*, *host*, *path*, and optional *port* match this rule.

        :param method: HTTP method, e.g. ``"GET"``.
        :param host: Request hostname, e.g. ``"api.github.com"``.
        :param path: Request path, e.g. ``"/repos/myorg/repo"``.
        :param port: Optional destination TCP port, e.g. ``444``.
        :param is_grpc: ``True`` only for HTTP/2 requests carrying
            ``content-type: application/grpc*``.
        :returns: Whether this rule allows the request.
        """
        if not self._method_matches(method):
            return False
        if not self._host_matches(host):
            return False
        if not self._port_matches(port):
            return False
        if self.protocol == "grpc":
            if not is_grpc:
                return False
            parsed = _parse_grpc_request_path(path)
            if parsed is None:
                return False
            service, rpc_method = parsed
            assert self.grpc_service_pattern is not None
            assert self.grpc_method_pattern is not None
            return _glob_match(self.grpc_service_pattern, service) and _glob_match(
                self.grpc_method_pattern, rpc_method
            )
        return self._path_matches(path)

    def allows_all_requests_to(self, host: str, port: int | None = None) -> bool:
        """Return whether this rule allows every method and path for *host*."""
        if self.protocol == "grpc":
            return False
        return (
            "*" in self.methods
            and self.path_pattern == "/**"
            and self._host_matches(host)
            and self._port_matches(port)
        )

    def _method_matches(self, method: str) -> bool:
        if "*" in self.methods:
            return True
        return method.upper() in self.methods

    def _host_matches(self, host: str) -> bool:
        # Defense-in-depth canonicalization: reject hosts that carry
        # any byte outside the DNS hostname grammar before doing the
        # wildcard ``endswith`` check. See ``is_dns_safe_host`` for
        # the full rationale — this is the redundant rule-layer guard
        # so any future caller of ``check_host`` / ``check_request``
        # that bypasses the proxy entry points still fails closed.
        if not is_dns_safe_host(host):
            return False
        host = host.lower()
        pattern = self.host_pattern.lower()
        if pattern.startswith("*."):
            suffix = pattern[1:]  # e.g. ".github.com"
            return host.endswith(suffix) or host == pattern[2:]
        return host == pattern

    def _port_matches(self, port: int | None) -> bool:
        if self.port is None:
            return True
        return port == self.port

    def _path_matches(self, path: str) -> bool:
        if not path.startswith("/"):
            path = "/" + path
        # Reject dot-segments (raw or percent-encoded) so upstream normalization
        # cannot turn an allowed prefix like /api/v1/../../admin into /admin.
        path_only = path.split("?", 1)[0].split("#", 1)[0]
        for segment in path_only.split("/"):
            if unquote(segment) in (".", ".."):
                return False
        return _glob_match(self.path_pattern, path)


_VALID_METHODS = frozenset(
    {"GET", "HEAD", "POST", "PUT", "DELETE", "PATCH", "OPTIONS", "TRACE", "*"}
)


def parse_rule(rule_str: str) -> EgressRule:
    """Parse a rule string into an :class:`EgressRule`.

    :param rule_str: A rule like ``"GET api.github.com/repos/org/**"`` or
        ``"POST cache.internal.example.com:444/pkg.Svc/**"``.
    :returns: The parsed :class:`EgressRule`.
    :raises ValueError: On invalid syntax (empty rule, bad methods,
        missing host, invalid port, etc.).
    """
    rule_str = rule_str.strip()
    if not rule_str:
        raise ValueError("Empty egress rule")

    parts = rule_str.split(None, 1)
    if len(parts) != 2:
        raise ValueError(f"Egress rule must be 'METHODS host/path', got: {rule_str!r}")

    methods_str, url_part = parts

    method_parts = [m.strip() for m in methods_str.split(",")]
    if any(not m for m in method_parts):
        raise ValueError(f"Empty HTTP method in rule: {rule_str!r}")
    methods = frozenset(m.upper() for m in method_parts)
    if not methods:
        raise ValueError(f"No methods specified in rule: {rule_str!r}")
    bad = methods - _VALID_METHODS
    if bad:
        raise ValueError(f"Invalid HTTP method(s) {bad} in rule: {rule_str!r}")

    slash_idx = url_part.find("/")
    if slash_idx == -1:
        authority = url_part
        path_pattern = "/**"
    else:
        authority = url_part[:slash_idx]
        path_pattern = url_part[slash_idx:]

    port: int | None = None
    if ":" in authority:
        host_pattern, port_str = authority.split(":", 1)
        if not port_str or not port_str.isascii() or not port_str.isdigit():
            raise ValueError(f"Invalid port {port_str!r} in rule: {rule_str!r}")
        port = int(port_str)
        if not 1 <= port <= 65535:
            raise ValueError(f"Port {port} out of range (1-65535) in rule: {rule_str!r}")
    else:
        host_pattern = authority

    if not host_pattern:
        raise ValueError(f"Empty host in rule: {rule_str!r}")

    if not path_pattern.startswith("/"):
        path_pattern = "/" + path_pattern

    return EgressRule(
        methods=methods,
        host_pattern=host_pattern,
        path_pattern=path_pattern,
        port=port,
    )


def parse_grpc_rule(
    entry: GrpcEgressRuleSpec | Mapping[str, object],
) -> tuple[GrpcEgressRuleSpec, list[EgressRule]]:
    """Parse and validate a target-grouped gRPC egress rule entry.

    Accepts ``{"grpc": "host[:port]", "methods": ["Service/Method", ...]}`` or
    a :class:`~omnigent.inner.datamodel.GrpcEgressRuleSpec`. Port defaults to
    ``443`` when omitted.

    :param entry: Raw mapping or dataclass describing the gRPC allowlist entry.
    :returns: ``(normalized_spec, expanded_rules)``.
    :raises ValueError: On invalid fields, malformed host/port, empty methods,
        or invalid ``Service/Method`` patterns.
    """
    if isinstance(entry, GrpcEgressRuleSpec):
        raw_target: object = entry.grpc
        raw_methods: object = entry.methods
    elif isinstance(entry, Mapping):
        unknown = set(entry) - {"grpc", "methods"}
        if unknown:
            raise ValueError(f"Unsupported key(s) {sorted(unknown)} in gRPC egress rule")
        if "grpc" not in entry or "methods" not in entry:
            raise ValueError("gRPC egress rule requires both 'grpc' and 'methods'")
        raw_target = entry["grpc"]
        raw_methods = entry["methods"]
    else:
        raise ValueError(f"gRPC egress rule must be a mapping, got {type(entry).__name__}")

    if not isinstance(raw_target, str) or not raw_target.strip():
        raise ValueError("gRPC egress rule 'grpc' target must be a non-empty host[:port] string")
    target_str = raw_target.strip()
    if "/" in target_str or "://" in target_str:
        raise ValueError(
            f"gRPC egress rule 'grpc' target must be 'host[:port]' without scheme or path: "
            f"{raw_target!r}"
        )
    port = 443
    if ":" in target_str:
        host_pattern, port_str = target_str.split(":", 1)
        if not port_str or not port_str.isascii() or not port_str.isdigit():
            raise ValueError(f"Invalid port {port_str!r} in gRPC egress rule: {raw_target!r}")
        port = int(port_str)
        if not 1 <= port <= 65535:
            raise ValueError(
                f"Port {port} out of range (1-65535) in gRPC egress rule: {raw_target!r}"
            )
    else:
        host_pattern = target_str

    host_pattern = host_pattern.lower()
    host_valid = (
        is_dns_safe_host(host_pattern[2:])
        if host_pattern.startswith("*.")
        else is_dns_safe_host(host_pattern)
    )
    if not host_valid:
        raise ValueError(f"Invalid host {host_pattern!r} in gRPC egress rule: {raw_target!r}")

    if not isinstance(raw_methods, (list, tuple)) or not raw_methods:
        raise ValueError("gRPC egress rule 'methods' must be a non-empty list of strings")
    canonical_methods: list[str] = []
    expanded: list[EgressRule] = []
    for raw_method in raw_methods:
        if not isinstance(raw_method, str):
            raise ValueError(
                "gRPC egress rule 'methods' entries must be strings, "
                f"got {type(raw_method).__name__}"
            )
        canonical, service_glob, method_glob = _parse_grpc_method_pattern(raw_method)
        canonical_methods.append(canonical)
        expanded.append(
            EgressRule(
                methods=frozenset({"POST"}),
                host_pattern=host_pattern,
                path_pattern=f"/{service_glob}/{method_glob}",
                port=port,
                protocol="grpc",
                grpc_service_pattern=service_glob,
                grpc_method_pattern=method_glob,
            )
        )

    normalized_target = f"{host_pattern}:{port}"
    return GrpcEgressRuleSpec(grpc=normalized_target, methods=tuple(canonical_methods)), expanded


def parse_rules(
    rule_entries: Sequence[EgressRuleEntry | Mapping[str, object]],
) -> list[EgressRule]:
    """Parse a list of HTTP rule strings and/or gRPC rule entries.

    :param rule_entries: Sequence of HTTP rule DSL strings,
        :class:`~omnigent.inner.datamodel.GrpcEgressRuleSpec` objects, or raw
        ``{"grpc": ..., "methods": [...]}`` mappings.
    :returns: List of parsed :class:`EgressRule` objects.
    :raises ValueError: On first invalid rule.
    """
    parsed: list[EgressRule] = []
    for entry in rule_entries:
        if isinstance(entry, str):
            parsed.append(parse_rule(entry))
        elif isinstance(entry, (GrpcEgressRuleSpec, Mapping)):
            _, expanded = parse_grpc_rule(entry)
            parsed.extend(expanded)
        else:
            raise ValueError(
                f"Egress rule entries must be strings or gRPC rule mappings, "
                f"got {type(entry).__name__}"
            )
    return parsed


def check_request(
    rules: Sequence[EgressRule],
    method: str,
    host: str,
    path: str,
    port: int | None = None,
    *,
    is_grpc: bool = False,
) -> bool:
    """Return True if *any* rule allows the request (default deny).

    :param rules: Parsed egress rules.
    :param method: HTTP method, e.g. ``"GET"``.
    :param host: Request hostname.
    :param path: Request path.
    :param port: Optional destination TCP port.
    :param is_grpc: ``True`` only for HTTP/2 requests carrying
        ``content-type: application/grpc*``.
    :returns: Whether the request is allowed.
    """
    return any(r.matches(method, host, path, port=port, is_grpc=is_grpc) for r in rules)


def check_host(rules: Sequence[EgressRule], host: str, port: int | None = None) -> bool:
    """Return True if *any* rule could match this host and port (ignoring method/path).

    Useful for fast-rejecting CONNECT before TLS handshake.

    :param rules: Parsed egress rules.
    :param host: Hostname to check.
    :param port: Optional destination TCP port.
    :returns: Whether any rule matches this host (and port).
    """
    return any(r._host_matches(host) and r._port_matches(port) for r in rules)


# ------------------------------------------------------------------
# Glob helpers
# ------------------------------------------------------------------

_GLOB_CACHE: dict[str, re.Pattern[str]] = {}


def _glob_to_regex(pattern: str) -> re.Pattern[str]:
    """Convert a path glob to a compiled regex.

    ``*``  matches one path segment (no slashes).
    ``**`` matches zero or more segments (including slashes).
    """
    cached = _GLOB_CACHE.get(pattern)
    if cached is not None:
        return cached

    parts: list[str] = []
    i = 0
    while i < len(pattern):
        c = pattern[i]
        if c == "*":
            if i + 1 < len(pattern) and pattern[i + 1] == "*":
                parts.append(".*")
                i += 2
                if i < len(pattern) and pattern[i] == "/":
                    i += 1
            else:
                parts.append("[^/]*")
                i += 1
        elif c == "?":
            parts.append("[^/]")
            i += 1
        else:
            parts.append(re.escape(c))
            i += 1

    regex = re.compile("^" + "".join(parts) + "$")
    _GLOB_CACHE[pattern] = regex
    return regex


def _glob_match(pattern: str, value: str) -> bool:
    return _glob_to_regex(pattern).match(value) is not None
