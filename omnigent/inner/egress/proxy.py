"""Async MITM HTTP(S) proxy with egress rule enforcement.

The proxy intercepts HTTP and HTTPS traffic from the sandboxed helper,
checks each request against the configured :class:`EgressRule` list,
and either forwards or rejects with HTTP 403.

For HTTPS, the proxy performs a TLS man-in-the-middle using per-host
certificates signed by the CA from :mod:`~omnigent.inner.egress.ca`.

The proxy listens on a Unix socket (for hard enforcement via network
namespace isolation) and/or a TCP port (for soft enforcement or
testing).

Lifecycle::

    proxy = EgressProxy(rules, ca_cert_path, ca_key_path)
    port = await proxy.start_tcp()
    # OR
    await proxy.start_unix(socket_path)
    # ... agent runs ...
    await proxy.stop()
"""

from __future__ import annotations

import asyncio
import base64
import binascii
import email.errors
import email.policy
import hmac
import importlib
import ipaddress
import logging
import re
import socket
import ssl
import urllib.request
from collections.abc import Awaitable, Callable, Iterator
from contextlib import AbstractContextManager, contextmanager, nullcontext
from dataclasses import dataclass
from email.message import Message
from email.parser import BytesParser
from pathlib import Path
from typing import cast
from urllib.parse import unquote, urlparse

from omnigent.inner.credential_proxy import (
    SYNTHETIC_CREDENTIAL_PREFIX,
    CredentialRewriteRule,
    CredentialSourceUnavailable,
    MtlsIdentityRule,
)
from omnigent.inner.egress.certs import HostCertCache
from omnigent.inner.egress.grant_lifecycle import (
    GrantAccessDenied,
    GrantAdmission,
    ProxyGrantLifecycle,
)
from omnigent.inner.egress.grant_traffic import ProxyGrantTraffic
from omnigent.inner.egress.grants import (
    GrantEnforcementStatus,
    GrantSnapshot,
    SandboxNetworkGrants,
    _destination,
)
from omnigent.inner.egress.http2 import (
    HostPolicyCheck,
    forward_http2_tunnel,
    host_policy_allows,
    parse_h2_authority,
)
from omnigent.inner.egress.rules import (
    EgressRule,
    check_host,
    check_request,
    is_dns_safe_host,
)
from omnigent.inner.tcp_egress_policy import (
    _CLOUD_TRAP_NETWORKS,
    is_blocked_tcp_address,
    is_public_tcp_address,
    parse_allowed_cidrs,
)

logger = logging.getLogger(__name__)

RequestBodyTransform = Callable[[str, str, int, str, bytes], bytes]
_BASELINE_SCOPE = nullcontext()


@dataclass(frozen=True)
class HostScopedRequestBodyTransform:
    """Apply a trusted body transform only to one destination host."""

    host: str
    transform: RequestBodyTransform

    def __call__(self, method: str, host: str, port: int, path: str, body: bytes) -> bytes:
        if host.lower() != self.host.lower():
            return body
        return self.transform(method, host, port, path, body)


_CONNECT_RESPONSE = b"HTTP/1.1 200 Connection Established\r\n\r\n"
_HTTP2_PREFACE_FIRST_LINE = b"PRI * HTTP/2.0\r\n"
_BUF_SIZE = 65536
# The extras that bring h2, which inspecting HTTP/2 needs.
_H2_INSTALL_HINT = "install omnigent[linux-bwrap] or omnigent[darwin-seatbelt]"
_HEADER_MAX = 65536
# S6 (security): the smallest printable ASCII byte (SP). Any byte below
# this is a control byte and is rejected in the inner request line — see
# ``_handle_connect`` for the request-line-smuggling rationale.
_MIN_PRINTABLE_BYTE = 0x20

# Verbs that can never legitimately need an injected credential, so the
# proxy refuses to attach (or swap in) the real secret on them regardless
# of the allowlist. TRACE is a loopback diagnostic — the final recipient
# reflects the request back to the caller, so a credential injected here
# would be echoed straight into the sandbox. OPTIONS only negotiates
# capabilities and has no business carrying a bound-host secret. Keeping
# this independent of the allowlist means a permissive ``* host/**`` rule
# can't accidentally re-open the leak.
_CREDENTIAL_INJECTION_FORBIDDEN_METHODS = frozenset({"TRACE", "OPTIONS"})

# Verbs governed by ``Max-Forwards`` (RFC 7231 §5.1.2). A conformant
# intermediary must decrement the hop count on these before forwarding and
# answer directly once it reaches zero; the header is ignored on every
# other method.
_MAX_FORWARDS_METHODS = frozenset({"TRACE", "OPTIONS"})


# ``utf8=True`` writes non-ASCII values back as sent instead of refolding them
# through the RFC 5322 header parsers; _serialize_http_headers checks the output.
_HTTP_HEADER_POLICY = email.policy.HTTP.clone(utf8=True)

# One forwarded header field line. NUL and bytes that can end a line are refused;
# other control bytes in values and RFC 9110 delimiters in names pass through.
_HEADER_FIELD_LINE = re.compile(
    rb"""[!#$%&'*+.^_`|~0-9A-Za-z\-"(),/;<=>?@\[\\\]{}]+:[^\x00\x0a-\x0d\x1c-\x1e]*"""
)

# Control bytes other than CR and LF that ``str.splitlines`` also breaks at;
# serialization can fold a value there into lines that look like header fields.
_SPLITLINES_ONLY_BREAKS = re.compile(rb"[\x0b\x0c\x1c-\x1e]")

# RFC 9112 §5.2 lets a proxy replace each obs-fold (a line break followed by
# whitespace) with a space before forwarding. Doing that before parsing keeps
# the forwarded block one line per header, so the proxy and upstream agree.
_OBS_FOLD = re.compile(rb"(?:\r\n|\r|\n)[ \t]+")


def _parse_http_headers(headers_raw: bytes) -> Message:
    """
    Parse a raw HTTP request header block with the stdlib email parser.

    HTTP/1.1's header grammar descends from the RFC 822 message format,
    so the standard library's email parser — the same machinery
    :mod:`http.client` uses under the hood — tokenizes header blocks
    correctly: case-insensitive field names, surrounding whitespace,
    obsolete line folding, and repeated headers, none of which a
    hand-rolled ``split(b"\\r\\n")`` loop handles. The parse uses
    :data:`_HTTP_HEADER_POLICY`, but the stdlib's output alone is not
    byte-faithful (a decoded value can introduce a physical line break), so
    :func:`_serialize_http_headers` is what keeps a re-serialized block intact.

    :param headers_raw: Raw request header block (CRLF-separated,
        terminated by a blank line), e.g.
        ``b"Host: github.com\\r\\nUser-Agent: git/2\\r\\n\\r\\n"``. The
        request line and body are handled by the caller, not included
        here. Obsolete folded continuation lines are joined to their header
        with one space, as RFC 9112 §5.2 permits a proxy to do.
    :returns: The parsed message (headers only; an empty payload). Set
        headers via ``msg["Name"] = value`` / ``del msg["Name"]`` and
        re-serialize with :func:`_serialize_http_headers`.
    :raises ValueError: If the block holds a control byte that ends a line
        (``\\x0b``, ``\\x0c``, ``\\x1c``-``\\x1e``), or a line that is not a
        header field (such as one without a colon). The proxy and the upstream
        would otherwise disagree on where the headers end.
    """
    if _SPLITLINES_ONLY_BREAKS.search(headers_raw):
        raise ValueError("request header block contains a line-breaking control byte")
    headers_raw = _OBS_FOLD.sub(b" ", headers_raw)
    msg = BytesParser(policy=_HTTP_HEADER_POLICY).parsebytes(headers_raw, headersonly=True)
    if msg.get_payload():
        raise ValueError("request header block contains a line that is not a header field")
    return msg


def _serialize_http_headers(msg: Message) -> bytes:
    """
    Serialize a header block parsed by :func:`_parse_http_headers`.

    :param msg: The (possibly edited) parsed header block.
    :returns: CRLF-terminated header field lines followed by one blank line.
    :raises ValueError: If any emitted line is not a single header field
        line, e.g. a value that serialized with a line break in it.
    """
    try:
        data = msg.as_bytes(policy=_HTTP_HEADER_POLICY)
    except email.errors.MessageError as exc:
        # Python releases with ``verify_generated_headers`` refuse a folded
        # line break themselves; callers handle ValueError.
        raise ValueError("serialized request headers contain a malformed line") from exc
    if data == b"\r\n":
        return data
    if not data.endswith(b"\r\n\r\n"):
        raise ValueError("serialized request headers are not terminated by one blank line")
    lines = data[: -len(b"\r\n\r\n")].split(b"\r\n")
    if len(lines) != len(msg):
        raise ValueError("serialized request headers do not have one line per header")
    for line in lines:
        if not _HEADER_FIELD_LINE.fullmatch(line):
            raise ValueError("serialized request headers contain a malformed line")
    return data


_MALFORMED_HEADERS = "malformed request headers"


def _log_malformed_headers(method: str, url: str, exc: ValueError) -> None:
    """Log the fixed refusal reason; the header block itself is never logged."""
    logger.warning("REJECT-MALFORMED-HEADERS %s %s — %s", method, url, exc)


@dataclass(frozen=True)
class _AuthRewriteResult:
    """Outcome of a credential-proxy ``Authorization`` rewrite pass.

    :param headers: The header block to forward upstream — rewritten
        when a synthetic placeholder matched, otherwise the input bytes
        unchanged.
    :param error: A human-readable reason to reject the request with
        ``403`` (placeholder misuse) or ``502`` (credential source failure),
        or ``None`` when the request may proceed.
    :param status_code: HTTP error status when ``error`` is set.
    :param malformed: ``True`` when the header block could not be parsed or
        re-serialized, so the caller refuses it as malformed.
    """

    headers: bytes
    error: str | None
    status_code: int = 403
    malformed: bool = False


async def _open_upstream(
    host: str, connect_host: str, port: int, ssl_ctx: ssl.SSLContext | None = None
) -> tuple[asyncio.StreamReader, asyncio.StreamWriter]:
    """Dial the destination, tunnelling via the ambient HTTP(S)_PROXY when set.

    ``NO_PROXY`` hosts connect directly. TLS (when ``ssl_ctx`` is given) is
    negotiated end-to-end with ``host`` over the CONNECT tunnel. Only env
    vars are read (``ALL_PROXY`` is the fallback); OS proxy settings are ignored.

    The CONNECT target is the DNS-pinned IP, and plain HTTP also uses CONNECT
    (to port 80). Proxies that deny CONNECT to non-TLS ports (Squid's default)
    or filter by hostname will refuse. Schemeless proxy values are read as
    ``http://``; any other scheme is logged as an error and ignored (direct dial).
    """
    proxies = urllib.request.getproxies_environment()
    proxy = proxies.get("https" if ssl_ctx else "http") or proxies.get("all")
    # Missing from typeshed stubs; present at runtime.
    bypass = urllib.request.proxy_bypass_environment  # type: ignore[missing-attribute]
    if proxy and bypass(f"{host}:{port}", proxies):
        proxy = None
    try:
        parsed_proxy = urlparse(proxy if "://" in proxy else f"http://{proxy}") if proxy else None
        if parsed_proxy and (parsed_proxy.scheme != "http" or not parsed_proxy.hostname):
            logger.error(
                "Unsupported upstream proxy scheme %r; connecting directly", parsed_proxy.scheme
            )
            parsed_proxy = None
        proxy_port = (parsed_proxy.port or 80) if parsed_proxy else 80
    except ValueError:
        # URL parsing errors can contain the credential-bearing authority.
        raise OSError("Invalid upstream proxy configuration") from None
    if parsed_proxy is None:
        return await asyncio.open_connection(
            connect_host, port, ssl=ssl_ctx, server_hostname=host if ssl_ctx else None
        )
    reader, writer = await asyncio.open_connection(parsed_proxy.hostname, proxy_port)
    try:
        auth = b""
        if parsed_proxy.username:  # basic auth only; no NTLM/Kerberos
            cred = (
                f"{unquote(parsed_proxy.username)}:{unquote(parsed_proxy.password or '')}".encode()
            )
            auth = b"Proxy-Authorization: Basic " + base64.b64encode(cred) + b"\r\n"
        target = (
            f"{connect_host}:{port}" if ":" not in connect_host else f"[{connect_host}]:{port}"
        )
        writer.write(f"CONNECT {target} HTTP/1.1\r\nHost: {target}\r\n".encode() + auth + b"\r\n")
        await writer.drain()
        head = await reader.readuntil(b"\r\n\r\n")
        version, _, rest = head.split(b"\r\n", 1)[0].partition(b" ")
        code = rest.partition(b" ")[0]
        if version not in (b"HTTP/1.0", b"HTTP/1.1") or len(code) != 3 or not code.isdigit():
            raise OSError("upstream proxy refused CONNECT: invalid response")
        if not code.startswith(b"2"):
            # Status code only: the proxy's reason text is untrusted.
            raise OSError(f"upstream proxy refused CONNECT: {code.decode('ascii')}")
        if ssl_ctx:
            await writer.start_tls(ssl_ctx, server_hostname=host)
    except BaseException:
        writer.close()
        raise
    return reader, writer


class EgressProxy:
    """Asyncio-based MITM HTTP(S) proxy with rule enforcement.

    :param rules: Parsed egress rules. Empty list means deny-all.
    :param ca_cert_path: Path to the MITM CA certificate PEM.
    :param ca_key_path: Path to the MITM CA private key PEM.
    :param upstream_ca_bundle: Optional path to a CA bundle for
        verifying upstream TLS connections. Defaults to system CAs.
        This file is read EXACTLY ONCE here in ``__init__`` to build
        :attr:`_upstream_ssl_ctx`; it is NOT re-read per request. It
        therefore MUST be a host-side path the sandboxed agent cannot
        write — the controller passes the immutable bundle under
        ``~/.cache/omnigent-egress`` (never mounted into the sandbox),
        NOT the agent-writable scratch copy used for the in-sandbox
        ``SSL_CERT_FILE``. Passing a sandbox-writable path here would
        let the agent append its own CA (MITM of relayed upstream TLS)
        or truncate it (self-DoS).
    :param block_private_destinations: When ``True`` (the default),
        the proxy resolves the upstream host before opening the TCP
        connection and refuses to connect when any resolved IP is
        not globally routable (catches RFC1918, loopback, link-local,
        IPv6 ULA, CGNAT / RFC6598, IETF reserved blocks, TEST-NETs,
        benchmark range, multicast) or belongs to a known
        cloud-provider "trap" endpoint (see ``_CLOUD_TRAP_NETWORKS``,
        which currently lists Azure WireServer ``168.63.129.16`` —
        a public-looking IP that Azure routes only inside the
        tenant). Defends against DNS-rebinding attacks where the
        agent uses a permissive wildcard rule with a domain it
        controls that resolves to ``127.0.0.1`` (parent localhost
        services), ``10.x`` (VPC internals), ``169.254.169.254``
        (cloud IMDS), ``100.100.100.200`` (Alibaba IMDS), or
        ``168.63.129.16`` (Azure WireServer). Set to ``False`` for
        agents that legitimately reach intranet endpoints — wired
        through ``OSEnvSandboxSpec.egress_allow_private_destinations``
        so the opt-in is auditable in the spec.
    :param auth_token: When set, every inbound proxy connection MUST
        carry ``Proxy-Authorization: Basic base64("omnigent:<token>")``
        or it is rejected with ``407 Proxy Authentication Required``.
        Defends against same-UID cross-helper abuse on platforms
        without per-process network isolation (macOS ``darwin_seatbelt``
        — Linux ``bwrap`` is already protected by its own network
        namespace). The token is delivered to the helper via an
        inherited pipe file descriptor (see
        :func:`omnigent.inner.os_env._HelperProcessClient.
        _start_egress_proxy_locked`) and injected into the helper's
        ``HTTP_PROXY`` / ``HTTPS_PROXY`` env vars **in-process**
        after exec, so the token never appears in the execve-time
        kernel snapshot read by ``ps -E`` / ``sysctl
        KERN_PROCARGS2``. The header is stripped before forwarding
        upstream (``Proxy-Authorization`` is hop-by-hop per RFC 7235
        but be paranoid). ``None`` (the default) disables the check.
    :param credential_rewrites: Optional host-scoped real-credential
        rules. By default (swap-on-access) the proxy attaches the real
        credential to a bound-host request that carries no
        ``Authorization`` header — nothing credential-shaped ever enters
        the sandbox. A rule whose entry opted into ``inject_env`` also
        carries a synthetic placeholder; the proxy swaps that placeholder
        for the real secret and rejects the same placeholder sent to any
        other host with ``403`` (the cross-host leak guard).
    :param host_policy_check: Optional trusted synchronous predicate
        ``allows(host: str, port: int) -> bool`` for this sandbox. It runs on the
        event loop, so it must be fast and nonblocking, with no I/O. It may only
        narrow configured rules. Called with the destination host and effective
        port on CONNECT and each request or HTTP/2 stream. The host is passed
        through; a CONNECT host may have mixed case or a trailing dot. Exceptions
        and non-True results deny admission. Decisions apply only at admission:
        work already admitted may finish, including an upstream dial after
        revocation. None preserves static-policy behavior.
    :param network_grants: Optional host-owned state, exclusively bound to this
        proxy lifetime and closed on stop. Only trusted in-process callers update
        it. No production caller supplies it by default.
    :param optional_rules: Additional static ceiling for grant-dependent routes.
        Baseline ``rules`` remain independent, including overlapping routes.
        Neither grants nor optional rules bypass host_policy_check, authentication,
        credential restrictions, TLS verification or destination address policy.
        Losing the last applicable approval retires optional requests and streams.
    """

    def __init__(
        self,
        rules: list[EgressRule],
        ca_cert_path: Path,
        ca_key_path: Path,
        *,
        upstream_ca_bundle: Path | None = None,
        block_private_destinations: bool = True,
        auth_token: str | None = None,
        credential_rewrites: list[CredentialRewriteRule] | None = None,
        mtls_identities: list[MtlsIdentityRule] | None = None,
        request_body_transform: RequestBodyTransform | None = None,
        host_policy_check: HostPolicyCheck | None = None,
        network_grants: SandboxNetworkGrants | None = None,
        optional_rules: list[EgressRule] | None = None,
    ) -> None:
        if optional_rules is not None and network_grants is None:
            raise ValueError("optional rules require host-owned network grants")
        if optional_rules is not None and len(optional_rules) > 256:
            raise ValueError("at most 256 optional rules")
        self._alpn_protocols = ["http/1.1"]
        try:
            importlib.import_module("h2.connection")
        except ImportError:
            logger.warning(
                "HTTP/2 unavailable because h2 isn't installed; using HTTP/1.1 (%s)",
                _H2_INSTALL_HINT,
            )
        else:
            self._alpn_protocols = ["h2", "http/1.1"]
        self._rules = rules
        self._optional_rules = list(optional_rules or [])
        self._host_policy_check = host_policy_check
        self._request_body_transform = request_body_transform
        self._cert_cache = HostCertCache(ca_cert_path, ca_key_path)
        self._upstream_ca_cadata: str | None = (
            upstream_ca_bundle.read_text(encoding="utf-8")
            if upstream_ca_bundle is not None
            else None
        )
        # Build the upstream TLS verification context ONCE, at
        # construction time, from the configured bundle path. The
        # previous implementation re-read ``cafile`` on every
        # ``_forward_https`` call; because the controller handed it a
        # copy of the bundle living in the sandbox-writable scratch
        # tmpdir, a sandboxed agent could append its own CA (so the
        # parent proxy trusts attacker-issued certs for allow-listed
        # upstreams) or truncate the file (self-DoS). Pinning the
        # context here — sourced from the host-only bundle the agent
        # cannot write — removes the per-request read of an
        # agent-controlled trust store entirely.
        if self._upstream_ca_cadata is not None:
            self._upstream_ssl_ctx = ssl.create_default_context(cadata=self._upstream_ca_cadata)
            self._upstream_h2_ssl_ctx = ssl.create_default_context(cadata=self._upstream_ca_cadata)
        else:
            self._upstream_ssl_ctx = ssl.create_default_context()
            self._upstream_h2_ssl_ctx = ssl.create_default_context()
        # Offer h2 when available, with http/1.1 for transparent upstream fallback.
        self._upstream_h2_ssl_ctx.set_alpn_protocols(self._alpn_protocols)
        self._block_private_destinations = block_private_destinations
        self._auth_token = auth_token
        # Two indexes over the rewrite rules:
        #
        # - ``_cred_by_host``: the swap-on-access path. For a request to a
        #   bound host that carries no Authorization header, the proxy
        #   injects the real credential. Exactly one rule per host — the
        #   parser rejects duplicate-host bindings, so this map never
        #   silently drops a rule.
        # - ``_cred_by_synthetic``: the opt-in placeholder path. One
        #   placeholder may intentionally serve several configured hosts.
        self._cred_by_host: dict[str, CredentialRewriteRule] = {}
        self._cred_by_synthetic: dict[str, dict[str, CredentialRewriteRule]] = {}
        self._credential_resolutions: dict[tuple[int, int], asyncio.Future[str]] = {}
        for rule in credential_rewrites or []:
            host = rule.host.lower()
            self._cred_by_host[host] = rule
            if rule.synthetic is not None:
                self._cred_by_synthetic.setdefault(rule.synthetic, {})[host] = rule
        # Per-(host, port) mTLS client-certificate bindings and scoped private CIDRs.
        self._mtls_by_target: dict[tuple[str, int], MtlsIdentityRule] = {}
        self._allowed_cidrs_by_target: dict[
            tuple[str, int], tuple[ipaddress.IPv4Network | ipaddress.IPv6Network, ...]
        ] = {}
        self._public_only_targets: set[tuple[str, int]] = set()
        self._register_mtls_identities(mtls_identities)
        # Precompute the expected header bytes ONCE so the per-request
        # comparison is a constant-time memcmp instead of repeating
        # the base64 round-trip on every connection. Stored as bytes
        # so we can ``hmac.compare_digest`` against the raw header
        # value lifted from the request without re-encoding.
        self._expected_auth_value: bytes | None
        if auth_token is not None:
            self._expected_auth_value = b"Basic " + base64.b64encode(
                f"omnigent:{auth_token}".encode()
            )
        else:
            self._expected_auth_value = None
        self._servers: list[asyncio.AbstractServer] = []
        self._tcp_port: int | None = None
        # In-flight connection handlers, tracked from accept time by
        # ``_client_connected`` (which creates the task itself rather than
        # letting ``asyncio.start_server`` wrap a coroutine in a Task we
        # never see). Without this, a handler parked in a readline/relay
        # read would outlive ``loop.stop()`` and surface as "Task was
        # destroyed but it is pending"; holding the handle lets
        # :meth:`stop` cancel and drain every handler before the loop closes.
        self._client_tasks: set[asyncio.Task[None]] = set()
        self._grant_scopes: dict[asyncio.Task, GrantAdmission] | None = (
            {} if network_grants is not None else None
        )
        self._grant_lifecycle = (
            ProxyGrantLifecycle(network_grants) if network_grants is not None else None
        )
        self._grant_traffic = ProxyGrantTraffic() if network_grants is not None else None

    def _register_mtls_identities(
        self,
        mtls_identities: list[MtlsIdentityRule] | None,
        *,
        forbidden_host: str | None = None,
    ) -> None:
        """Index per-``(host, port)`` mTLS rules and validate any scoped CIDRs."""
        for mtls_rule in mtls_identities or []:
            host_key = mtls_rule.host.lower()
            if forbidden_host is not None and host_key == forbidden_host:
                raise ValueError("mTLS rules cannot overlap the Claude model host")
            target_key = (host_key, mtls_rule.port)
            self._mtls_by_target[target_key] = mtls_rule
            if mtls_rule.allowed_cidrs:
                validated_cidrs = parse_allowed_cidrs(
                    list(mtls_rule.allowed_cidrs),
                    label=f"mtls({mtls_rule.host}:{mtls_rule.port})",
                )
                self._allowed_cidrs_by_target[target_key] = tuple(
                    ipaddress.ip_network(cidr) for cidr in validated_cidrs
                )
            elif mtls_rule.enforce_destination_policy:
                # Host identity declared no private CIDRs: keep it public-only even
                # when a bundle enables egress_allow_private_destinations globally.
                self._public_only_targets.add(target_key)

    @property
    def network_grants(self) -> SandboxNetworkGrants | None:
        """Return the state owned by this lifetime for trusted in-process binding."""
        return self._grant_lifecycle.grants if self._grant_lifecycle is not None else None

    @property
    def network_control_available(self) -> bool:
        """Require owned enforcement running on this caller's event loop."""
        lifecycle = self._grant_lifecycle
        if lifecycle is None or lifecycle._closed or not self._servers:
            return False
        try:
            return lifecycle._loop is asyncio.get_running_loop()
        except RuntimeError:
            return False

    def network_grant_status(
        self, host: str, port: int, grant: GrantSnapshot | None = None
    ) -> GrantEnforcementStatus | None:
        """Observe affected work and transport closure on the serving loop.

        Admission retirement schedules cancellation; handlers and their upstream
        cleanup must finish before a withdrawal can be confirmed.
        """
        lifecycle = self._grant_lifecycle
        if lifecycle is None or lifecycle._loop is not asyncio.get_running_loop():
            return None
        assert self._grant_traffic is not None
        enforcing = self.network_control_available
        policy_allows = self._host_policy_check is None or host_policy_allows(
            self._host_policy_check, host, port
        )
        return GrantEnforcementStatus(
            enforcing=enforcing,
            optional=check_host(self._optional_rules, host, port=port) and policy_allows,
            baseline=enforcing and check_host(self._rules, host, port=port) and policy_allows,
            traffic_stopped=grant is not None
            and self._grant_traffic.stopped(
                _destination(host, port), grant.access_epoch + int(grant.closed)
            ),
        )

    @property
    def port(self) -> int:
        """The TCP port the proxy is listening on (if started via TCP).

        :raises RuntimeError: If the proxy was not started via
            :meth:`start_tcp`.
        """
        if self._tcp_port is None:
            raise RuntimeError("Proxy not started on TCP")
        return self._tcp_port

    async def start_tcp(self, host: str = "127.0.0.1") -> int:
        """Start listening on a TCP port and return the assigned port.

        :param host: Bind address, e.g. ``"127.0.0.1"``.
        :returns: The assigned port number.
        """
        if self._grant_lifecycle is not None:
            self._grant_lifecycle.start()
        server = await asyncio.start_server(self._client_connected, host, 0)
        addr = server.sockets[0].getsockname()
        self._tcp_port = addr[1]
        self._servers.append(server)
        logger.info("Egress proxy listening on %s:%d", host, self._tcp_port)
        return self._tcp_port

    async def start_unix(self, path: str | Path) -> None:
        """Start listening on a Unix socket.

        :param path: Filesystem path for the Unix socket. The parent
            directory must exist. Any existing socket at this path is
            removed first.
        """
        if self._grant_lifecycle is not None:
            self._grant_lifecycle.start()
        sock_path = Path(path)
        sock_path.unlink(missing_ok=True)
        server = await asyncio.start_unix_server(self._client_connected, str(sock_path))
        self._servers.append(server)
        logger.info("Egress proxy listening on unix:%s", sock_path)

    async def stop(self) -> None:
        """Stop all proxy listeners and drain in-flight handlers."""
        servers = self._servers if self._grant_lifecycle is None else self._servers[:]
        for server in servers:
            server.close()
            if self._grant_lifecycle is None:
                await server.wait_closed()
        self._servers.clear()
        self._tcp_port = None
        if self._grant_lifecycle is not None:
            self._grant_lifecycle.stop()
        # Cancel any connection handlers still parked in a read/relay so
        # they run their ``finally`` close blocks and reach a terminal
        # state before the owning loop is stopped, rather than being
        # abandoned mid-await (which surfaces as "Task was destroyed but
        # it is pending"). The listeners are already closed, so no new
        # handlers can appear; every accepted connection is tracked from
        # accept time (see ``_client_connected``), so this single snapshot
        # is complete.
        pending = [task for task in self._client_tasks if not task.done()]
        for task in pending:
            task.cancel()
        if pending:
            await asyncio.gather(*pending, return_exceptions=True)
        self._client_tasks.clear()
        if self._grant_lifecycle is not None:
            # Some asyncio versions also wait for accepted transports to close.
            for server in servers:
                await server.wait_closed()
        logger.info("Egress proxy stopped")

    def _grant_scope(
        self, host: str, port: int, *, baseline: bool, writer: asyncio.StreamWriter | None = None
    ) -> AbstractContextManager[None]:
        if self._grant_lifecycle is None or baseline:
            return _BASELINE_SCOPE
        return self._optional_grant_scope(host, port, writer=writer)

    @contextmanager
    def _optional_grant_scope(
        self, host: str, port: int, *, writer: asyncio.StreamWriter | None = None
    ) -> Iterator[None]:
        task = asyncio.current_task()
        assert (
            task is not None
            and self._grant_scopes is not None
            and self._grant_lifecycle is not None
        )

        def retire_request() -> None:
            task.cancel()

        admission = self._grant_lifecycle.admit(host, port, retire_request)
        assert self._grant_traffic is not None
        self._grant_traffic.track_task(admission.destination, task, admission.access_epoch)
        if writer is not None:
            self._grant_traffic.track_admission_writer(admission, writer)
        previous = self._grant_scopes.get(task)
        self._grant_scopes[task] = admission
        try:
            yield
        finally:
            self._grant_scopes.pop(task, None)
            if previous is not None:
                self._grant_scopes[task] = previous
            admission.close()

    def _open_granted_upstream(
        self,
        host: str,
        connect_host: str,
        port: int,
        ssl_ctx: ssl.SSLContext | None = None,
        *,
        admission: GrantAdmission | None = None,
    ) -> Awaitable[tuple[asyncio.StreamReader, asyncio.StreamWriter]]:
        if admission is None and self._grant_scopes is not None:
            task = asyncio.current_task()
            if task is not None:
                admission = self._grant_scopes.get(task)

        async def open_checked() -> tuple[asyncio.StreamReader, asyncio.StreamWriter]:
            if admission is not None:
                admission.require_active()
                assert self._grant_traffic is not None
                task = asyncio.current_task()
                assert task is not None
                self._grant_traffic.track_task(admission.destination, task, admission.access_epoch)
            reader, writer = await _open_upstream(host, connect_host, port, ssl_ctx)
            if self._grant_traffic is not None and admission is not None:
                self._grant_traffic.track_admission_writer(admission, writer)
            try:
                if admission is not None:
                    admission.require_active()
            except BaseException:
                writer.close()
                raise
            return reader, writer

        return open_checked()

    # ------------------------------------------------------------------
    # Connection handling
    # ------------------------------------------------------------------

    def _client_connected(
        self,
        reader: asyncio.StreamReader,
        writer: asyncio.StreamWriter,
    ) -> None:
        """Server accept callback — create and track the handler task.

        Passed to ``asyncio.start_server`` as a *plain* (non-coroutine)
        callback so asyncio does not wrap the handler itself: we create
        the task here and add it to :attr:`_client_tasks` synchronously,
        the instant the connection is accepted. That closes the race a
        self-registering handler would have — a handler whose task is
        scheduled but has not yet run its first line is invisible to a
        ``_client_tasks`` snapshot in :meth:`stop`, so it would leak past
        ``loop.stop()`` as "Task was destroyed but it is pending". Holding
        the handle from accept time means :meth:`stop` can always cancel
        it.

        :param reader: Stream reader for the accepted client connection,
            handed straight to :meth:`_handle_client`.
        :param writer: Stream writer for the accepted client connection,
            handed straight to :meth:`_handle_client`.
        """
        task = asyncio.ensure_future(self._handle_client(reader, writer))
        self._client_tasks.add(task)
        if self._grant_lifecycle is None:
            task.add_done_callback(self._client_tasks.discard)
            return

        def finished(_future: asyncio.Future[None]) -> None:
            self._client_tasks.discard(task)
            # Cancellation before the coroutine's first step skips its finally block.
            if not writer.is_closing():
                writer.close()

        task.add_done_callback(finished)

    async def _handle_client(
        self,
        reader: asyncio.StreamReader,
        writer: asyncio.StreamWriter,
    ) -> None:
        """Dispatch incoming proxy connection."""
        try:
            first_line = await asyncio.wait_for(reader.readline(), timeout=30)
            if not first_line:
                return

            line = first_line.decode("latin-1", errors="replace").strip()
            parts = line.split()
            if len(parts) < 2:
                writer.close()
                return

            method = parts[0].upper()
            target = parts[1]

            headers = await self._read_headers(reader)

            # S4 (security): auth check runs BEFORE any rule check or
            # upstream connect — a peer that can't prove it's our
            # helper learns nothing about which hosts are allowed
            # and triggers no upstream traffic. Same 407 response
            # for missing and wrong tokens so a probe can't
            # distinguish "no auth configured" from "wrong token".
            if not self._check_proxy_auth(headers):
                logger.warning(
                    "REJECT-AUTH %s %s — missing or invalid Proxy-Authorization",
                    method,
                    target,
                )
                await self._send_proxy_auth_required(writer)
                return

            # Strip the Proxy-Authorization header before any code
            # path that forwards the header block upstream (plain HTTP
            # via _handle_http). CONNECT discards proxy_headers
            # entirely (it MITMs and re-reads inner headers), so it's
            # safe by construction there. Belt-and-braces: strip
            # for both branches so a future refactor that decides
            # to forward proxy_headers can't accidentally leak the
            # token to an external host.
            headers = self._strip_proxy_auth(headers)

            if method == "CONNECT":
                await self._handle_connect(writer, reader, target, headers)
            else:
                await self._handle_http(writer, reader, method, target, first_line, headers)
        except TimeoutError:
            logger.debug("Client connection timed out")
        except (ConnectionResetError, BrokenPipeError):
            pass
        except Exception:
            logger.exception("Unexpected error in proxy handler")
        finally:
            # Task removal from ``_client_tasks`` is handled by the
            # done-callback wired in ``_client_connected``.
            try:
                writer.close()
                await asyncio.wait_for(writer.wait_closed(), timeout=2)
            except Exception:  # noqa: BLE001 — client close is best-effort
                pass

    # ------------------------------------------------------------------
    # HTTPS (CONNECT) handling
    # ------------------------------------------------------------------

    async def _handle_connect(
        self,
        writer: asyncio.StreamWriter,
        reader: asyncio.StreamReader,  # noqa: ARG002
        target: str,
        proxy_headers: bytes,  # noqa: ARG002
    ) -> None:
        """Handle CONNECT — TLS MITM, inspect inner HTTP, enforce rules."""
        host, port = self._parse_host_port(target, default_port=443)
        if not 1 <= port <= 65535:
            await self._send_forbidden(writer, "invalid CONNECT port")
            return
        host_rule = self._cred_by_host.get(host.lower())
        if host_rule is not None and host_rule.required_tls_port is not None:
            if port != host_rule.required_tls_port:
                await self._send_forbidden(writer, "credential-bound host has invalid TLS port")
                return

        # S5 (security): hostname canonicalization. Reject any host
        # carrying a byte outside the DNS grammar ``[A-Za-z0-9.-]``
        # BEFORE any rule match or DNS lookup. This single allowlist
        # forecloses every parser-differential smuggling vector called
        # out by the Anthropic sandbox-runtime 0.0.43 fix: NUL bytes
        # (libc ``getaddrinfo`` truncation vs Python ``str.endswith``
        # differential — leaks data to the attacker's authoritative
        # nameserver via subdomain labels), percent-encoding
        # (``attacker.com%2e.allowed.com`` opens a client-vs-proxy
        # decoder differential), CRLF (HTTP header / request
        # smuggling), and any other non-DNS byte that could feed a
        # downstream parser quirk. Generic 403 body so a probing
        # attacker can't distinguish "invalid host" from "denied by
        # policy" via the response — same oracle hygiene as
        # ``_send_proxy_auth_required``.
        if not is_dns_safe_host(host):
            logger.warning(
                "REJECT-INVALID-HOST CONNECT %r — host contains "
                "characters outside the DNS grammar [A-Za-z0-9.-]",
                target,
            )
            await self._send_forbidden(writer, "host contains forbidden character")
            return

        baseline = check_host(self._rules, host, port=port)
        if not (
            baseline
            or (
                self._grant_lifecycle is not None
                and check_host(self._optional_rules, host, port=port)
                and self._grant_lifecycle.grants.allows(host, port)
            )
        ) or (
            self._host_policy_check is not None
            and not host_policy_allows(self._host_policy_check, host, port)
        ):
            await self._send_forbidden(writer, f"Host {host!r} not allowed")
            return

        try:
            with self._grant_scope(host, port, baseline=baseline):
                await self._serve_connect(writer, host, port)
        except GrantAccessDenied as exc:
            await self._send_forbidden(writer, str(exc))

    async def _serve_connect(self, writer: asyncio.StreamWriter, host: str, port: int) -> None:
        """Inspect a CONNECT tunnel within its admission lifetime."""
        # S2 (security): destination check must run BEFORE the MITM
        # TLS handshake. Two reasons:
        #
        #   1. We don't want to mint a per-host cert and burn a TLS
        #      handshake for a request we're going to reject anyway.
        #
        #   2. The MITM cert for a literal IP destination
        #      (e.g. ``127.0.0.1``) doesn't include an ``IPAddress``
        #      SAN, so the client-side TLS verification fails before
        #      our post-tunnel check fires — the rejection then
        #      surfaces as ``SSLCertVerificationError`` rather than
        #      the meaningful ``403 Forbidden`` the operator needs
        #      to debug a misconfigured agent.
        #
        # ``_forward_https`` and ``_handle_http`` keep the check as
        # defense in depth: a future code path that synthesises an
        # upstream connect without going through CONNECT would still
        # be guarded.
        try:
            await self._assert_destination_allowed(host, port)
        except PermissionError as exc:
            logger.warning("BLOCKED-DEST CONNECT %s:%d - %s", host, port, exc)
            await self._send_forbidden(writer, str(exc))
            return

        admission = None
        if self._grant_scopes is not None:
            task = asyncio.current_task()
            admission = self._grant_scopes.get(task) if task is not None else None
            if admission is not None:
                admission.require_active()
        cast(asyncio.ReadTransport, writer.transport).pause_reading()

        writer.write(_CONNECT_RESPONSE)
        await writer.drain()

        ssl_ctx = self._cert_cache.get_ssl_context(host)
        self._configure_server_ssl_context(host, ssl_ctx)
        if self._allows_http2(host):
            ssl_ctx.set_alpn_protocols(self._alpn_protocols)
        else:
            ssl_ctx.set_alpn_protocols(["http/1.1"])

        # Wire the post-handshake reader / protocol *before* calling
        # ``start_tls`` and pass them in directly, rather than calling
        # ``start_tls(transport, transport.get_protocol(), ...)``
        # followed by a manual ``tls_transport.set_protocol(tls_protocol)``
        # / ``tls_protocol.connection_made(...)`` swap.
        #
        # The previous pattern had a flaky race: ``start_tls`` returns
        # the moment the TLS handshake completes, but the internal
        # ``SSLProtocol`` may already have buffered the client's first
        # application bytes (the inner ``GET ... HTTP/1.1`` line) and
        # delivered them to the *original* protocol (the one
        # ``transport.get_protocol()`` returned, which feeds the
        # plaintext ``reader`` we used to parse the CONNECT line). Any
        # bytes that arrived in the window between ``start_tls``
        # returning and ``set_protocol`` running were lost to the new
        # ``tls_reader``, so ``tls_reader.readline()`` blocked until
        # its 30 s timeout and the request silently died — surfacing
        # to the client as a torn TLS tunnel (``http.client.
        # RemoteDisconnected: Remote end closed connection without
        # response`` / ``curl: (52) Empty reply from server``). This
        # was the dominant flake in our HTTPS egress e2e tests.
        #
        # By passing the new protocol to ``start_tls`` directly, the
        # ``SSLProtocol`` wires it as its app-protocol before resuming
        # reads, so every decrypted byte lands in ``tls_reader`` from
        # the very first one.
        tls_reader = asyncio.StreamReader()
        tls_protocol = asyncio.StreamReaderProtocol(tls_reader)

        transport = writer.transport
        loop = asyncio.get_event_loop()
        try:
            tls_transport = cast(
                asyncio.WriteTransport,
                await loop.start_tls(transport, tls_protocol, ssl_ctx, server_side=True),
            )
        except (ssl.SSLError, ConnectionResetError, OSError) as exc:
            # WARNING (was DEBUG) so a client that drops mid-handshake
            # is visible without raising caplog levels. Broadened from
            # ``ssl.SSLError`` alone because a client TCP reset during
            # the handshake raises ``ConnectionResetError`` / generic
            # ``OSError`` out of ``start_tls``, which previously fell
            # through to the catch-all ``except Exception:
            # logger.exception(...)`` in ``_handle_client`` and
            # polluted logs with a tracebackful "Unexpected error".
            logger.warning(
                "TLS handshake failed for %s: %s: %s",
                host,
                type(exc).__name__,
                exc,
            )
            return

        tls_writer = asyncio.StreamWriter(tls_transport, tls_protocol, tls_reader, loop)
        if self._grant_traffic is not None and admission is not None:
            self._grant_traffic.track_admission_writer(admission, tls_writer)
        self._tls_handshake_completed(tls_writer)

        try:
            while True:
                inner_first = await asyncio.wait_for(tls_reader.readline(), timeout=30)
                if not inner_first:
                    return

                if inner_first == _HTTP2_PREFACE_FIRST_LINE:
                    if not self._allows_http2(host):
                        await self._send_forbidden(
                            tls_writer, "HTTP/2 cannot bypass request inspection"
                        )
                        return
                    # A client can send the preface without negotiating h2 over ALPN.
                    if "h2" not in self._alpn_protocols:
                        logger.warning("BLOCKED-H2 https://%s:%d - h2 isn't installed", host, port)
                        await self._send_forbidden(
                            tls_writer, f"HTTP/2 inspection needs h2 ({_H2_INSTALL_HINT})"
                        )
                        return
                    await self._forward_http2(tls_reader, tls_writer, host, port, inner_first)
                    return

                try:
                    inner_method, inner_path = self._parse_tunnel_request_line(host, inner_first)
                    inner_headers_raw = await self._read_headers(tls_reader)
                    content_length = self._parse_tunnel_content_length(host, inner_headers_raw)
                    self._validate_tunnel_host_binding(
                        inner_method=inner_method,
                        inner_path=inner_path,
                        headers_raw=inner_headers_raw,
                        connect_host=host,
                        connect_port=port,
                    )
                except ValueError as exc:
                    logger.warning("REJECT-MALFORMED-INNER-REQUEST https://%s — %s", host, exc)
                    await self._send_forbidden(tls_writer, "malformed inner request")
                    return

                baseline = check_request(self._rules, inner_method, host, inner_path, port=port)
                if not (
                    baseline
                    or (
                        self._grant_lifecycle is not None
                        and check_request(
                            self._optional_rules, inner_method, host, inner_path, port=port
                        )
                        and self._grant_lifecycle.grants.allows(host, port)
                    )
                ) or (
                    self._host_policy_check is not None
                    and not host_policy_allows(self._host_policy_check, host, port)
                ):
                    logger.warning("BLOCKED %s https://%s%s", inner_method, host, inner_path)
                    msg = f"{inner_method} https://{host}{inner_path} denied by policy"
                    await self._send_forbidden(tls_writer, msg)
                    return

                logger.info("ALLOW %s https://%s%s", inner_method, host, inner_path)

                # Forward a request line re-serialized from the parsed
                # method/path rather than the raw ``inner_first`` bytes, so
                # the upstream always receives exactly the (method, path)
                # the policy authorized. Mirrors the plain-HTTP path in
                # ``_handle_http`` (``relative_line``); closes the
                # policy-vs-forwarded byte differential.
                inner_request_line = f"{inner_method} {inner_path} HTTP/1.1\r\n".encode("latin-1")

                # Max-Forwards conformance (RFC 7231 §5.1.2): terminate an
                # exhausted TRACE / OPTIONS at the proxy over the MITM tunnel
                # (never forwarding it into the credential-injection path);
                # decrement a positive budget on the forwarded headers.
                try:
                    terminate, inner_headers_raw = self._apply_max_forwards(
                        inner_method, inner_headers_raw
                    )
                except ValueError as exc:
                    await self._reject_malformed_headers(
                        tls_writer, inner_method, f"https://{host}{inner_path}", exc
                    )
                    return
                if terminate:
                    logger.info(
                        "MAX-FORWARDS-TERMINATE %s https://%s%s", inner_method, host, inner_path
                    )
                    await self._send_max_forwards_reply(
                        tls_writer, inner_method, inner_request_line, inner_headers_raw
                    )
                    return

                with self._grant_scope(host, port, baseline=baseline, writer=tls_writer):
                    body = b""
                    if content_length > 0:
                        body = await asyncio.wait_for(
                            tls_reader.readexactly(content_length), timeout=30
                        )

                    keep_alive = await self._forward_https(
                        tls_writer,
                        host,
                        port,
                        inner_method,
                        inner_path,
                        inner_request_line,
                        inner_headers_raw,
                        body,
                    )
                if not keep_alive:
                    return
        except TimeoutError:
            # WARNING (was DEBUG) so this is visible without raising
            # caplog levels: with the protocol-swap race fixed above,
            # this branch now only fires on a genuine anomaly (TLS
            # handshake completed but the client never sent an HTTP
            # request inside the tunnel), not on the routine race.
            # Synthesise a 504 over the established TLS tunnel so the
            # client sees a real status instead of an empty reply.
            logger.warning(
                "Inner request timed out for %s after TLS handshake "
                "(client opened CONNECT but sent no HTTP request)",
                host,
            )
            await self._send_gateway_timeout(
                tls_writer,
                f"client sent no inner HTTP request to {host} within 30 s",
            )
        except GrantAccessDenied as exc:
            await self._send_forbidden(tls_writer, str(exc))
        except Exception:
            logger.exception("Error handling CONNECT inner request for %s", host)
        finally:
            self._tls_connection_closed()
            try:
                tls_writer.close()
                await asyncio.wait_for(tls_writer.wait_closed(), timeout=2)
            except Exception:  # noqa: BLE001 — TLS close is best-effort
                pass

    @staticmethod
    def _validate_tunnel_host_binding(
        *,
        inner_method: str,
        inner_path: str,
        headers_raw: bytes,
        connect_host: str,
        connect_port: int,
    ) -> None:
        """Bind inner HTTP/1.1 request-target and Host header to the CONNECT target."""
        if not inner_path.startswith("/") and not (
            inner_method == "OPTIONS" and inner_path == "*"
        ):
            raise ValueError("inner request target must be origin-form")
        msg = _parse_http_headers(headers_raw)
        host_headers = msg.get_all("Host") or []
        if len(host_headers) > 1:
            raise ValueError("multiple Host headers in CONNECT tunnel")
        if host_headers:
            hdr_host, hdr_port = parse_h2_authority(host_headers[0].strip())
            if hdr_host != connect_host.lower():
                raise ValueError("inner Host header does not match CONNECT host")
            if hdr_port is not None and hdr_port != connect_port:
                raise ValueError("inner Host header port does not match CONNECT port")

    def _configure_server_ssl_context(self, host: str, ssl_ctx: ssl.SSLContext) -> None:
        """Allow a specialized relay to observe its inbound TLS handshake."""
        del host, ssl_ctx

    def _tls_handshake_completed(self, writer: asyncio.StreamWriter) -> None:
        """Notify a specialized relay after inbound TLS is established."""
        del writer

    def _tls_connection_closed(self) -> None:
        """Notify a specialized relay when the inbound TLS tunnel ends."""

    def _parse_tunnel_request_line(self, host: str, raw: bytes) -> tuple[str, str]:
        """Parse a CONNECT request line using the relay's existing parser."""
        del host
        return self._parse_inner_request_line(raw)

    def _parse_tunnel_content_length(self, host: str, headers_raw: bytes) -> int:
        """Parse CONNECT body framing using the relay's existing parser."""
        del host
        return self._parse_inner_content_length(headers_raw)

    @staticmethod
    def _parse_inner_request_line(raw: bytes) -> tuple[str, str]:
        """Parse the generic proxy's inner HTTP request line."""
        line = raw.decode("latin-1", errors="replace").strip()
        if any(ord(char) < _MIN_PRINTABLE_BYTE for char in line):
            raise ValueError("inner request line contains a control byte")
        parts = line.split()
        if len(parts) < 2:
            raise ValueError("inner request line is malformed")
        return parts[0].upper(), parts[1]

    @staticmethod
    def _parse_inner_content_length(headers_raw: bytes) -> int:
        """Parse body framing for the generic proxy."""
        headers = EgressProxy._parse_header_dict(headers_raw)
        try:
            return int(headers.get("content-length", "0"))
        except ValueError:
            # Fixed text: callers log this message, and int() would echo the value.
            raise ValueError("Content-Length is not an integer") from None

    def _allows_http2(self, host: str) -> bool:
        """Return whether L7-inspected HTTP/2 MITM is allowed for *host*."""
        return self._request_body_transform is None or (
            isinstance(self._request_body_transform, HostScopedRequestBodyTransform)
            and host.lower() != self._request_body_transform.host.lower()
        )

    async def _get_upstream_ssl_context(
        self, host: str, port: int, *, alpn_h2: bool
    ) -> ssl.SSLContext:
        """Return the upstream TLS context, attaching bound mTLS cert if configured."""
        mtls_rule = self._mtls_by_target.get((host.lower(), port))
        if mtls_rule is None:
            return self._upstream_h2_ssl_ctx if alpn_h2 else self._upstream_ssl_ctx
        return await asyncio.get_running_loop().run_in_executor(
            None,
            lambda: mtls_rule.get_ssl_context(
                alpn_h2=alpn_h2,
                fallback_ca_cadata=self._upstream_ca_cadata,
            ),
        )

    async def _rewrite_h2_authorization_async(
        self,
        method: str,
        host: str,
        regular_headers: tuple[tuple[bytes, bytes], ...],
    ) -> tuple[list[tuple[bytes, bytes]], str | None, int]:
        """Apply host-scoped credential rewriting to HTTP/2 request headers.

        Projects only ``Host`` and ``Authorization`` into a minimal HTTP/1
        header block so HTTP/2 reuses ``_rewrite_authorization_async`` verbatim.
        """
        if not self._cred_by_host:
            return list(regular_headers), None, 200
        lines = [f"Host: {host}\r\n".encode("latin-1")]
        for name, value in regular_headers:
            if name == b"authorization":
                lines.append(b"Authorization: " + value + b"\r\n")
        lines.append(b"\r\n")
        auth_block = b"".join(lines)
        result = await self._rewrite_authorization_async(
            method=method, host=host, headers_raw=auth_block
        )
        if result.error is not None:
            return [], result.error, result.status_code
        if result.headers == auth_block:
            return list(regular_headers), None, 200
        msg = _parse_http_headers(result.headers)
        rewritten = [(name, value) for name, value in regular_headers if name != b"authorization"]
        for auth_value in msg.get_all("Authorization") or []:
            rewritten.append((b"authorization", auth_value.encode("latin-1")))
        return rewritten, None, 200

    def _transform_request_body(
        self, method: str, host: str, port: int, path: str, headers: bytes, body: bytes
    ) -> tuple[bytes, bytes]:
        """Apply a trusted compatibility patch after request policy checks."""
        if self._request_body_transform is None:
            return headers, body
        transformed = self._request_body_transform(method, host, port, path, body)
        if transformed == body:
            return headers, body
        message = _parse_http_headers(headers)
        del message["Content-Length"]
        del message["Transfer-Encoding"]
        message["Content-Length"] = str(len(transformed))
        return _serialize_http_headers(message), transformed

    async def _forward_http2(
        self,
        client_reader: asyncio.StreamReader,
        client_writer: asyncio.StreamWriter,
        host: str,
        port: int,
        initial_data: bytes,
    ) -> None:
        """Terminate inbound HTTP/2, inspect every stream, and relay allowed streams."""

        async def _open_tunnel_upstream(
            admission: GrantAdmission | None, *, alpn_h2: bool
        ) -> tuple[asyncio.StreamReader, asyncio.StreamWriter]:
            pinned_ip = await self._assert_destination_allowed(host, port)
            ssl_ctx = await self._get_upstream_ssl_context(host, port, alpn_h2=alpn_h2)
            connect_host = pinned_ip or host
            return await asyncio.wait_for(
                self._open_granted_upstream(host, connect_host, port, ssl_ctx, admission=admission)
                if self._grant_lifecycle is not None
                else _open_upstream(host, connect_host, port, ssl_ctx),
                timeout=30,
            )

        await forward_http2_tunnel(
            client_reader=client_reader,
            client_writer=client_writer,
            host=host,
            port=port,
            initial_data=initial_data,
            rules=self._rules,
            open_upstream=lambda admission: _open_tunnel_upstream(admission, alpn_h2=True),
            open_http1_upstream=lambda admission: _open_tunnel_upstream(admission, alpn_h2=False),
            rewrite_auth=self._rewrite_h2_authorization_async,
            host_policy_check=self._host_policy_check,
            grant_lifecycle=self._grant_lifecycle,
            optional_rules=self._optional_rules,
            grant_transport_used=self._grant_traffic.track_admission_writer
            if self._grant_traffic is not None
            else None,
        )

    async def _forward_https(
        self,
        client_writer: asyncio.StreamWriter,
        host: str,
        port: int,
        method: str,
        path: str,
        request_line: bytes,
        headers_raw: bytes,
        body: bytes,
    ) -> bool:
        """Open a real TLS connection to the target and relay."""
        try:
            headers_raw, body = self._transform_request_body(
                method, host, port, path, headers_raw, body
            )
        except ValueError as exc:
            await self._reject_malformed_headers(
                client_writer, method, f"https://{host}{path}", exc
            )
            return False
        try:
            pinned_ip = await self._assert_destination_allowed(host, port)
        except PermissionError as exc:
            logger.warning("BLOCKED-DEST https://%s:%d - %s", host, port, exc)
            await self._send_forbidden(client_writer, str(exc))
            return False
        # Reuse the pinned upstream context (or per-(host, port) mTLS context).
        try:
            ssl_ctx = await self._get_upstream_ssl_context(host, port, alpn_h2=False)
        except CredentialSourceUnavailable:
            logger.warning("MTLS-CREDENTIAL-UNAVAILABLE https://%s:%d", host, port)
            await self._send_bad_gateway(client_writer, "mTLS credential source unavailable")
            return False
        # Connect to the IP pinned by the destination check (or the
        # hostname when private-destination blocking is disabled and
        # ``pinned_ip`` is None). Connecting to the pinned IP removes
        # the second, independent DNS lookup that ``open_connection``
        # would otherwise perform — the rebinding window this guard
        # exists to close. ``server_hostname=host`` keeps TLS SNI and
        # certificate verification bound to the original hostname.
        connect_host = pinned_ip or host
        # Swap any synthetic credential placeholder for the real secret,
        # bound to this host (rejects cross-host replay with 403).
        rewrite = await self._rewrite_authorization_async(
            method=method, host=host, headers_raw=headers_raw
        )
        if rewrite.error is not None:
            if rewrite.status_code == 502:
                await self._send_bad_gateway(client_writer, rewrite.error)
                return False
            if not rewrite.malformed:
                logger.warning(
                    "BLOCKED-CREDENTIAL %s https://%s%s — %s", method, host, path, rewrite.error
                )
            await self._send_forbidden(client_writer, rewrite.error)
            return False
        # Single-shot the upstream so ``_relay_response`` gets a prompt EOF
        # instead of blocking on a keep-alive socket — and so pipelining
        # clients (git's libcurl) don't stall waiting to reuse a tunnel the
        # proxy only services once. See ``_force_connection_close``.
        try:
            headers_raw = self._force_connection_close(rewrite.headers)
        except ValueError as exc:
            await self._reject_malformed_headers(
                client_writer, method, f"https://{host}{path}", exc
            )
            return False
        try:
            upstream_reader, upstream_writer = await asyncio.wait_for(
                (
                    self._open_granted_upstream
                    if self._grant_lifecycle is not None
                    else _open_upstream
                )(host, connect_host, port, ssl_ctx),
                timeout=30,
            )
        except GrantAccessDenied:
            raise
        except Exception as exc:  # noqa: BLE001 — upstream connect failure maps to 502
            logger.warning("Cannot connect to %s:%d - %s", host, port, exc)
            await self._send_bad_gateway(client_writer, str(exc))
            return False

        try:
            upstream_writer.write(request_line)
            upstream_writer.write(headers_raw)
            if body:
                upstream_writer.write(body)
            await upstream_writer.drain()

            bytes_relayed, relay_exc = await self._relay_response(upstream_reader, client_writer)
            if bytes_relayed == 0:
                # Upstream accepted the TLS connection but closed
                # without sending a single byte of HTTP response.
                # Without this branch the client would see ``curl: (52)
                # Empty reply from server`` — indistinguishable from a
                # hard proxy block. Synthesise a 502 so the client gets
                # a real HTTP status to act on, and log enough context
                # (EOF vs. specific exception, request bytes sent) to
                # diagnose flaky upstreams from the captured logs.
                cause = type(relay_exc).__name__ if relay_exc else "EOF"
                logger.warning(
                    "Upstream %s:%d closed without response "
                    "(method=%s path=%s, request_bytes=%d, cause=%s)",
                    host,
                    port,
                    method,
                    path,
                    len(request_line) + len(headers_raw) + len(body),
                    cause,
                )
                await self._send_bad_gateway(
                    client_writer,
                    f"upstream {host}:{port} closed without response (cause={cause})",
                )
        finally:
            try:
                upstream_writer.close()
                await upstream_writer.wait_closed()
            except Exception:  # noqa: BLE001 — upstream close is best-effort
                pass
        return False

    # ------------------------------------------------------------------
    # Plain HTTP handling
    # ------------------------------------------------------------------

    async def _handle_http(
        self,
        writer: asyncio.StreamWriter,
        reader: asyncio.StreamReader,
        method: str,
        url: str,
        request_line: bytes,  # noqa: ARG002
        headers_raw: bytes,
    ) -> None:
        """Handle plain HTTP proxy request."""
        # S5 (security): ``urlparse`` raises ``ValueError`` on a few
        # malformed-authority shapes (notably unbalanced brackets, e.g.
        # ``http://attacker.example.com[evil].allowed.com/``). Without
        # this catch the exception escapes ``_handle_http`` and the
        # bare ``except Exception`` in ``_handle_client`` closes the
        # connection silently — a malformed-URL request shouldn't
        # surface as a torn TCP connection that's indistinguishable
        # from a hard proxy block. Treat the same as any other
        # invalid-host case and reply with the canonical 403.
        try:
            parsed = urlparse(url)
        except ValueError as exc:
            logger.warning("REJECT-MALFORMED-URL %s %r — urlparse: %s", method, url, exc)
            await self._send_forbidden(writer, "host contains forbidden character")
            return
        host = parsed.hostname or ""
        port = parsed.port or 80
        path = parsed.path or "/"
        if parsed.query:
            path += "?" + parsed.query

        # S5 (security): same hostname canonicalization defense as
        # ``_handle_connect`` — see the comment there for the full
        # list of parser-differential vectors a strict DNS-grammar
        # allowlist forecloses. ``urlparse`` preserves embedded NULs
        # and percent characters in ``.hostname``, so the check must
        # run BEFORE ``check_request`` (whose wildcard branch uses
        # ``str.endswith``) and BEFORE ``_assert_destination_allowed``
        # (whose ``getaddrinfo`` is the DNS-exfil channel).
        if not is_dns_safe_host(host):
            logger.warning(
                "REJECT-INVALID-HOST %s %r — host contains characters "
                "outside the DNS grammar [A-Za-z0-9.-]",
                method,
                url,
            )
            await self._send_forbidden(writer, "host contains forbidden character")
            return

        if (
            host_rule := self._cred_by_host.get(host.lower())
        ) is not None and host_rule.https_only:
            await self._send_forbidden(writer, "credential-bound hosts require HTTPS")
            return

        if (host.lower(), port) in self._mtls_by_target:
            await self._send_forbidden(writer, "mTLS-bound targets require HTTPS")
            return

        baseline = check_request(self._rules, method, host, path, port=port)
        if not (
            baseline
            or (
                self._grant_lifecycle is not None
                and check_request(self._optional_rules, method, host, path, port=port)
                and self._grant_lifecycle.grants.allows(host, port)
            )
        ) or (
            self._host_policy_check is not None
            and not host_policy_allows(self._host_policy_check, host, port)
        ):
            logger.warning("BLOCKED %s http://%s%s", method, host, path)
            await self._send_forbidden(writer, f"{method} http://{host}{path} denied by policy")
            return

        try:
            with self._grant_scope(host, port, baseline=baseline, writer=writer):
                await self._forward_http(writer, reader, method, host, port, path, headers_raw)
        except GrantAccessDenied as exc:
            await self._send_forbidden(writer, str(exc))

    async def _forward_http(
        self,
        writer: asyncio.StreamWriter,
        reader: asyncio.StreamReader,
        method: str,
        host: str,
        port: int,
        path: str,
        headers_raw: bytes,
    ) -> None:
        """Forward one inspected HTTP request within its admission lifetime."""
        logger.info("ALLOW %s http://%s%s", method, host, path)

        # Max-Forwards conformance (RFC 7231 §5.1.2): a TRACE / OPTIONS
        # request whose hop budget is exhausted terminates at the proxy —
        # answered here as the final recipient, never forwarded (and so
        # never reaching the credential-injection path). A positive budget
        # is decremented on the forwarded header block.
        try:
            # Plain HTTP keeps the generic framing parser: the strict
            # overrides belong to the model hosts' CONNECT path.
            content_length = EgressProxy._parse_inner_content_length(headers_raw)
            terminate, headers_raw = self._apply_max_forwards(method, headers_raw)
        except ValueError as exc:
            await self._reject_malformed_headers(writer, method, f"http://{host}{path}", exc)
            return
        if terminate:
            logger.info("MAX-FORWARDS-TERMINATE %s http://%s%s", method, host, path)
            await self._send_max_forwards_reply(
                writer, method, f"{method} {path} HTTP/1.1\r\n".encode("latin-1"), headers_raw
            )
            return

        try:
            pinned_ip = await self._assert_destination_allowed(host, port)
        except PermissionError as exc:
            logger.warning("BLOCKED-DEST http://%s%s - %s", host, path, exc)
            await self._send_forbidden(writer, str(exc))
            return

        body = b""
        if content_length > 0:
            body = await asyncio.wait_for(reader.readexactly(content_length), timeout=30)

        try:
            headers_raw, body = self._transform_request_body(
                method, host, port, path, headers_raw, body
            )
        except ValueError as exc:
            await self._reject_malformed_headers(writer, method, f"http://{host}{path}", exc)
            return

        relative_line = f"{method} {path} HTTP/1.1\r\n".encode("latin-1")
        rewrite = await self._rewrite_authorization_async(
            method=method, host=host, headers_raw=headers_raw
        )
        if rewrite.error is not None:
            if rewrite.status_code == 502:
                await self._send_bad_gateway(writer, rewrite.error)
                return
            if not rewrite.malformed:
                logger.warning(
                    "BLOCKED-CREDENTIAL %s http://%s%s — %s", method, host, path, rewrite.error
                )
            await self._send_forbidden(writer, rewrite.error)
            return
        # Single-shot the upstream (prompt EOF for the relay, no stalled
        # tunnel reuse). See ``_force_connection_close``.
        try:
            headers_raw = self._force_connection_close(rewrite.headers)
        except ValueError as exc:
            await self._reject_malformed_headers(writer, method, f"http://{host}{path}", exc)
            return

        # Connect to the IP pinned by the destination check (or the
        # hostname when blocking is disabled and ``pinned_ip`` is
        # None) to avoid a second, independent DNS lookup — the
        # rebinding window this guard exists to close. The original
        # ``Host:`` header in ``headers_raw`` is forwarded unchanged,
        # so virtual-host routing still works when connecting by IP.
        connect_host = pinned_ip or host
        try:
            upstream_reader, upstream_writer = await asyncio.wait_for(
                (
                    self._open_granted_upstream
                    if self._grant_lifecycle is not None
                    else _open_upstream
                )(host, connect_host, port),
                timeout=30,
            )
        except GrantAccessDenied:
            raise
        except Exception as exc:  # noqa: BLE001 — upstream connect failure maps to 502
            logger.warning("Cannot connect to %s:%d - %s", host, port, exc)
            await self._send_bad_gateway(writer, str(exc))
            return

        try:
            upstream_writer.write(relative_line)
            upstream_writer.write(headers_raw)
            if body:
                upstream_writer.write(body)
            await upstream_writer.drain()

            bytes_relayed, relay_exc = await self._relay_response(upstream_reader, writer)
            if bytes_relayed == 0:
                cause = type(relay_exc).__name__ if relay_exc else "EOF"
                logger.warning(
                    "Upstream %s:%d closed without response "
                    "(method=%s path=%s, request_bytes=%d, cause=%s)",
                    host,
                    port,
                    method,
                    path,
                    len(relative_line) + len(headers_raw) + len(body),
                    cause,
                )
                await self._send_bad_gateway(
                    writer,
                    f"upstream {host}:{port} closed without response (cause={cause})",
                )
        finally:
            try:
                upstream_writer.close()
                await upstream_writer.wait_closed()
            except Exception:  # noqa: BLE001 — upstream close is best-effort
                pass

    # ------------------------------------------------------------------
    # Helpers
    # ------------------------------------------------------------------

    async def _read_headers(self, reader: asyncio.StreamReader) -> bytes:
        """Read header block until CRLFCRLF, return raw bytes."""
        buf = b""
        while True:
            line = await asyncio.wait_for(reader.readline(), timeout=30)
            buf += line
            if line == b"\r\n" or line == b"\n" or not line:
                break
            if len(buf) > _HEADER_MAX:
                break
        return buf

    @staticmethod
    def _parse_header_dict(raw: bytes) -> dict[str, str]:
        """
        Parse raw header bytes into a lowercase-keyed dict.

        :param raw: Raw request header block (CRLF-separated,
            terminated by a blank line), e.g.
            ``b"Host: github.com\\r\\nContent-Length: 12\\r\\n\\r\\n"``.
        :returns: A dict mapping each lowercased header name to its
            value (last value wins on repeats), e.g.
            ``{"host": "github.com", "content-length": "12"}``.
        """
        msg = _parse_http_headers(raw)
        # Last value wins on repeated header names, matching the prior
        # hand-rolled parser; the only consumer reads single-valued
        # headers (e.g. ``content-length``).
        return {key.lower(): value for key, value in msg.items()}

    async def _assert_destination_allowed(self, host: str, port: int) -> str | None:
        """
        Resolve *host*, validate every resolved address, and return a
        single pinned IP the caller MUST connect to, when
        :attr:`_block_private_destinations` is set.

        Raises :exc:`PermissionError` if any resolved address is
        non-globally-routable, multicast, or matches a known CSP
        "trap" endpoint.

        Uses ``ipaddress.ip_address(...).is_global`` rather than the
        narrower ``is_private`` flag so the check picks up CGNAT /
        RFC 6598 (``100.64.0.0/10``) — notably Alibaba Cloud's IMDS
        at ``100.100.100.200`` — in addition to the usual private,
        loopback, link-local, ULA, reserved, and TEST-NET blocks
        ``is_private`` already covers. Multicast (``224.0.0.0/4`` /
        ``ff00::/8``) is still marked ``is_global=True`` by Python,
        so it's checked separately.

        Cloud "trap" endpoints (``_CLOUD_TRAP_NETWORKS``) are public-
        looking IPs that vendors route only inside their own tenant
        — currently just Azure WireServer ``168.63.129.16``. These
        leak metadata and serve as cloud-host control planes, so
        they're refused regardless of ``is_global``.

        **Fail closed + pin the IP (DNS-rebinding defense).** This
        method resolves the host ONCE and returns the validated IP so
        the caller connects to that exact address instead of letting
        ``asyncio.open_connection`` perform an independent second
        lookup. Without pinning, the check and the connect are two
        separate resolutions (check-then-use / TOCTOU): an attacker
        who controls DNS for an allowed/wildcard host could fail the
        first lookup and return a private IP on the second, slipping
        past the guard. A DNS resolution failure (``socket.gaierror``)
        or an empty result therefore raises :exc:`PermissionError`
        (fail closed) rather than allowing the connect to proceed.

        :param host: Upstream hostname or IP literal to resolve and
            validate, e.g. ``"api.example.com"`` or ``"203.0.113.7"``.
        :param port: Upstream TCP port, e.g. ``443``. Passed to
            ``getaddrinfo`` to select the service.
        :returns: The validated IP string the caller must connect to
            (e.g. ``"203.0.113.7"``) when blocking is enabled, or
            ``None`` when :attr:`_block_private_destinations` is
            ``False`` (caller connects to the hostname directly).
        :raises PermissionError: when blocking is enabled and the
            host fails to resolve, resolves to no usable address, or
            resolves to a non-public / multicast / cloud-trap address.
        """
        target_key = (host.lower(), port)
        allowed_networks = self._allowed_cidrs_by_target.get(target_key)
        public_only = target_key in self._public_only_targets
        if not self._block_private_destinations and not allowed_networks and not public_only:
            return None
        try:
            infos = await asyncio.get_event_loop().getaddrinfo(host, port, type=socket.SOCK_STREAM)
        except socket.gaierror as exc:
            # Fail closed. A re-resolution at connect time is the
            # rebinding channel this guard exists to close: if we
            # returned here, the subsequent ``asyncio.open_connection``
            # would resolve the name a second time and could land on a
            # private IP that this lookup never saw. Refuse instead of
            # deferring to the connect path.
            raise PermissionError(
                f"host {host!r} DNS resolution failed ({exc}) — blocked "
                "because egress_allow_private_destinations is False"
            ) from exc
        pinned_ip: str | None = None
        for family, _type, _proto, _canon, sockaddr in infos:
            if family not in (socket.AF_INET, socket.AF_INET6):
                continue
            raw_ip = sockaddr[0]
            if not isinstance(raw_ip, str):
                raise PermissionError(
                    f"unparseable address {raw_ip!r} for host {host!r}"
                ) from None
            ip_str = raw_ip
            if family == socket.AF_INET6:
                # IPv6 stores the address as the first tuple element
                # already; strip any zone-id suffix like "%en0".
                if "%" in ip_str:
                    ip_str = ip_str.split("%", 1)[0]
            try:
                addr = ipaddress.ip_address(ip_str)
            except ValueError:
                # Unparseable address: refuse to connect. This is the
                # paranoid choice and matches deny-by-default.
                raise PermissionError(
                    f"unparseable address {ip_str!r} for host {host!r}"
                ) from None
            for trap_net in _CLOUD_TRAP_NETWORKS:
                if addr.version == trap_net.version and addr in trap_net:
                    raise PermissionError(
                        f"host {host!r} resolves to cloud-internal "
                        f"endpoint {ip_str} ({trap_net}) — blocked "
                        "because egress_allow_private_destinations "
                        "is False"
                    )
            if is_blocked_tcp_address(addr):
                raise PermissionError(
                    f"host {host!r} resolves to blocked address {ip_str} "
                    "— blocked because egress_allow_private_destinations is False"
                )
            if allowed_networks:
                if not any(
                    addr.version == net.version and addr in net for net in allowed_networks
                ):
                    raise PermissionError(
                        f"host {host!r} resolves to {ip_str}, outside allowed_cidrs "
                        f"for {host}:{port}"
                    )
            elif not is_public_tcp_address(addr):
                raise PermissionError(
                    f"host {host!r} resolves to non-public address "
                    f"{ip_str} — blocked because "
                    "egress_allow_private_destinations is False"
                )
            # First address that passed every check becomes the pinned
            # connect target. We keep validating the rest so a list
            # mixing public and private addresses still fails closed.
            if pinned_ip is None:
                pinned_ip = ip_str
        if pinned_ip is None:
            # getaddrinfo returned only address families we don't
            # connect over (no AF_INET / AF_INET6 entry). Fail closed
            # rather than fall through to a hostname re-resolution.
            raise PermissionError(
                f"host {host!r} resolved to no usable IPv4/IPv6 address "
                "— blocked because egress_allow_private_destinations is False"
            )
        return pinned_ip

    @staticmethod
    def _parse_host_port(target: str, default_port: int = 443) -> tuple[str, int]:
        """Parse 'host:port' from a CONNECT target; invalid ports return -1."""
        if ":" in target:
            host, port_str = target.rsplit(":", 1)
            if not port_str or not port_str.isascii() or not port_str.isdigit():
                return target, -1
            return host, int(port_str)
        return target, default_port

    @staticmethod
    async def _relay_response(
        upstream_reader: asyncio.StreamReader,
        client_writer: asyncio.StreamWriter,
    ) -> tuple[int, BaseException | None]:
        """Stream the upstream response back to the client.

        Returns ``(bytes_written, exception)`` where ``bytes_written``
        is the total number of upstream bytes forwarded to the client
        and ``exception`` is the swallowed exception that ended the
        relay (or ``None`` on a clean EOF). ``bytes_written == 0``
        means the upstream produced no response at all — EOF on the
        first read or a connection error before any data arrived. The
        caller uses this to synthesise a 502 instead of letting the
        client see an empty stream (``curl: (52) Empty reply from
        server``). The exception is logged for diagnostics only.
        """
        bytes_written = 0
        exc: BaseException | None = None
        try:
            while True:
                data = await asyncio.wait_for(upstream_reader.read(_BUF_SIZE), timeout=60)
                if not data:
                    break
                client_writer.write(data)
                await client_writer.drain()
                bytes_written += len(data)
        except (TimeoutError, ConnectionResetError, BrokenPipeError) as e:
            exc = e
        return bytes_written, exc

    async def _reject_malformed_headers(
        self, writer: asyncio.StreamWriter, method: str, url: str, exc: ValueError
    ) -> None:
        """Log a refused header block and answer 403 without echoing it."""
        _log_malformed_headers(method, url, exc)
        await self._send_forbidden(writer, _MALFORMED_HEADERS)

    @staticmethod
    async def _send_forbidden(writer: asyncio.StreamWriter, message: str) -> None:
        """Send HTTP 403 response."""
        body = f"403 Forbidden: {message}\r\n".encode()
        resp = (
            b"HTTP/1.1 403 Forbidden\r\n"
            b"Content-Type: text/plain\r\n"
            b"Content-Length: " + str(len(body)).encode() + b"\r\n"
            b"Connection: close\r\n"
            b"\r\n" + body
        )
        try:
            writer.write(resp)
            await writer.drain()
        except Exception:  # noqa: BLE001 — response write is best-effort
            pass

    async def _rewrite_authorization_async(
        self, *, method: str, host: str, headers_raw: bytes
    ) -> _AuthRewriteResult:
        """
        Async wrapper around :meth:`_rewrite_authorization`.

        Resolve matching secrets off-loop. Concurrent requests share one
        in-flight resolution per provider, including its failure; waiting
        requests do not occupy executor threads.

        :param method: HTTP method (case-insensitive), e.g. ``"GET"``.
        :param host: Upstream request host (case-insensitive).
        :param headers_raw: Raw HTTP header block (CRLF-separated).
        :returns: The rewrite result.
        """
        if not self._cred_by_host:
            return _AuthRewriteResult(headers=headers_raw, error=None)
        pending: dict[int, CredentialRewriteRule] = {}

        def defer_auth(rule: CredentialRewriteRule) -> str:
            pending[id(rule)] = rule
            return ""

        result = self._rewrite_authorization(
            method=method, host=host, headers_raw=headers_raw, format_auth=defer_auth
        )
        if result.error is not None or not pending:
            return result
        try:
            auth_values = {
                key: self._format_real_auth(rule, secret=await self._resolve_credential(rule))
                for key, rule in pending.items()
            }
            return self._rewrite_authorization(
                method=method,
                host=host,
                headers_raw=headers_raw,
                format_auth=lambda rule: auth_values[id(rule)],
            )
        except CredentialSourceUnavailable:
            logger.warning("CREDENTIAL-REFRESH-FAILED %s %s", method, host)
            return _AuthRewriteResult(
                headers=b"", error="Credential source unavailable", status_code=502
            )

    async def _resolve_credential(self, rule: CredentialRewriteRule) -> str:
        provider = rule.secret_provider
        if provider is None:
            return rule.resolve_secret()
        key = (
            id(getattr(provider, "__self__", provider)),
            id(getattr(provider, "__func__", None)),
        )
        future = self._credential_resolutions.get(key)
        if future is None:
            future = asyncio.get_running_loop().run_in_executor(None, rule.resolve_secret)
            self._credential_resolutions[key] = future

            def completed(result: asyncio.Future[str]) -> None:
                if self._credential_resolutions.get(key) is result:
                    self._credential_resolutions.pop(key)
                if not result.cancelled():
                    result.exception()

            future.add_done_callback(completed)
        return await asyncio.shield(future)

    def _rewrite_authorization(
        self,
        *,
        method: str,
        host: str,
        headers_raw: bytes,
        format_auth: Callable[[CredentialRewriteRule], str] | None = None,
    ) -> _AuthRewriteResult:
        """
        Attach the real credential to a bound-host request.

        Two paths, both keyed on the request host:

        - **Swap-on-access (default).** When a rule binds *host* and the
          request carries no ``Authorization`` header, the proxy injects
          ``Authorization: <scheme> <real>`` on the way out. The sandbox
          never held anything credential-shaped.
        - **Placeholder swap (opt-in).** When the request's
          ``Authorization`` header carries one of this proxy's synthetic
          placeholders (recognised by
          :data:`~omnigent.inner.credential_proxy.SYNTHETIC_CREDENTIAL_PREFIX`
          across the ``Basic`` / ``Bearer`` / ``token`` schemes), the
          header is rewritten to the real credential. A placeholder that
          is unknown or bound to a *different* host is rejected with
          ``403`` — the cross-host leak guard for a compromised sandbox.

        A non-synthetic ``Authorization`` header the client set itself is
        left untouched (and suppresses injection), so the proxy never
        clobbers an unrelated credential a tool deliberately sent. When the
        request also carries a placeholder, only the placeholder is swapped:
        the client's other ``Authorization`` values are dropped, not
        re-serialized, because the serializer would emit their decoded form.

        No injection or swap happens on the loopback/diagnostic verbs in
        :data:`_CREDENTIAL_INJECTION_FORBIDDEN_METHODS` (``TRACE`` /
        ``OPTIONS``) — TRACE would reflect the injected secret back into
        the sandbox, and neither verb can legitimately carry a bound-host
        credential. The headers are forwarded untouched so any synthetic
        placeholder the sandbox holds (a harmless fake) passes through
        without being upgraded to the real secret.

        :param method: HTTP method (case-insensitive), e.g. ``"GET"``.
        :param host: Upstream request host (case-insensitive).
        :param headers_raw: Raw HTTP header block (CRLF-separated).
        :returns: An :class:`_AuthRewriteResult` carrying either the
            (possibly rewritten / injected) headers or a rejection reason.
        """
        if method.upper() in _CREDENTIAL_INJECTION_FORBIDDEN_METHODS:
            # Independent of the allowlist and of whether a rule binds this
            # host: these verbs never receive the real credential.
            return _AuthRewriteResult(headers=headers_raw, error=None)
        if not self._cred_by_host:
            return _AuthRewriteResult(headers=headers_raw, error=None)

        format_auth = format_auth or self._format_real_auth
        host_key = host.lower()
        host_rule = self._cred_by_host.get(host_key)
        try:
            msg = _parse_http_headers(headers_raw)
        except ValueError as exc:
            _log_malformed_headers(method, host, exc)
            return _AuthRewriteResult(
                headers=headers_raw, error=_MALFORMED_HEADERS, malformed=True
            )
        existing = msg.get_all("Authorization")
        changed = False
        if existing:
            rewritten: list[str] = []
            foreign = 0
            for value in existing:
                synthetic = self._extract_synthetic(value)
                if synthetic is None:
                    # A non-placeholder value the client set: kept when the request
                    # has no placeholder (below), dropped alongside one (see docstring).
                    foreign += 1
                    continue
                rules = self._cred_by_synthetic.get(synthetic)
                rule = rules.get(host_key) if rules is not None else None
                if rule is None:
                    # A value carrying our placeholder prefix that we don't
                    # recognise for this host. Refuse rather than forward —
                    # this is the leak guard for a compromised sandbox that
                    # tries to send a placeholder to an attacker host.
                    return _AuthRewriteResult(
                        headers=headers_raw,
                        error="synthetic credential is not allowed for this host",
                    )
                rewritten.append(format_auth(rule))
                changed = True
            if changed:
                if foreign:
                    logger.warning("DROP-FOREIGN-AUTHORIZATION %s %s — %d", method, host, foreign)
                del msg["Authorization"]
                for value in rewritten:
                    msg["Authorization"] = value
        elif host_rule is not None and host_rule.inject_on_missing:
            # Swap-on-access: the request reached a bound host with no
            # Authorization header, so attach the real credential now.
            msg["Authorization"] = format_auth(host_rule)
            changed = True
        if not changed:
            # Nothing matched — forward the client's bytes untouched rather
            # than round-tripping them through the serializer.
            return _AuthRewriteResult(headers=headers_raw, error=None)
        try:
            return _AuthRewriteResult(headers=_serialize_http_headers(msg), error=None)
        except ValueError as exc:
            _log_malformed_headers(method, host, exc)
            return _AuthRewriteResult(
                headers=headers_raw, error=_MALFORMED_HEADERS, malformed=True
            )

    @staticmethod
    def _extract_synthetic(auth_value: str) -> str | None:
        """
        Extract a synthetic placeholder from an ``Authorization`` value.

        :param auth_value: The header value after ``Authorization:``,
            e.g. ``"Bearer oa_cred_..."`` or
            ``"Basic <base64(user:oa_cred_...)>"``.
        :returns: The placeholder string when the value carries one (in
            the Bearer/token token position or the Basic password field),
            else ``None``.
        """
        lowered = auth_value.lower()
        if lowered.startswith("basic "):
            encoded = auth_value[6:].strip()
            try:
                decoded = base64.b64decode(encoded, validate=True).decode("utf-8")
            except (binascii.Error, UnicodeDecodeError):
                return None
            _, sep, password = decoded.partition(":")
            if not sep:
                return None
            candidate = password
        elif lowered.startswith("bearer "):
            candidate = auth_value[7:].strip()
        elif lowered.startswith("token "):
            candidate = auth_value[6:].strip()
        else:
            return None
        return candidate if candidate.startswith(SYNTHETIC_CREDENTIAL_PREFIX) else None

    @staticmethod
    def _format_real_auth(rule: CredentialRewriteRule, *, secret: str | None = None) -> str:
        """
        Format the real ``Authorization`` value for a matched rule.

        Returns a ``str`` because the value is set on an
        :class:`email.message.Message` header, which the ``policy.HTTP``
        serializer renders back to bytes. All three schemes use the same
        encoding path: tokens / PATs are ASCII in practice, and Basic
        base64-encodes the ``username:secret`` pair as UTF-8 (permitted by
        RFC 7617), so there is no scheme-specific encoding divergence.

        :param rule: The matched synthetic-to-real rewrite rule.
        :returns: The header value string, e.g.
            ``"Bearer <real>"``, ``"token <real>"``, or
            ``"Basic <base64(username:real)>"``.
        :raises ValueError: If the rule carries an unsupported scheme.
        """
        real_secret = rule.resolve_secret() if secret is None else secret
        if rule.scheme == "bearer":
            return f"Bearer {real_secret}"
        if rule.scheme == "token":
            return f"token {real_secret}"
        if rule.scheme == "basic":
            # The parser always populates ``username`` for Basic
            # bindings; fail loud rather than invent one if a malformed
            # rule reaches the emit path.
            if rule.username is None:
                raise ValueError(
                    f"basic credential rewrite for host {rule.host!r} is missing a username"
                )
            pair = f"{rule.username}:{real_secret}".encode()
            return "Basic " + base64.b64encode(pair).decode("ascii")
        raise ValueError(f"unsupported credential rewrite scheme: {rule.scheme!r}")

    @staticmethod
    async def _send_bad_gateway(writer: asyncio.StreamWriter, message: str) -> None:
        """Send HTTP 502 response."""
        body = f"502 Bad Gateway: {message}\r\n".encode()
        resp = (
            b"HTTP/1.1 502 Bad Gateway\r\n"
            b"Content-Type: text/plain\r\n"
            b"Content-Length: " + str(len(body)).encode() + b"\r\n"
            b"Connection: close\r\n"
            b"\r\n" + body
        )
        try:
            writer.write(resp)
            await writer.drain()
        except Exception:  # noqa: BLE001 — response write is best-effort
            pass

    @staticmethod
    async def _send_gateway_timeout(writer: asyncio.StreamWriter, message: str) -> None:
        """Send HTTP 504 response.

        Used after a CONNECT tunnel is established but the client
        never sends an inner HTTP request within the deadline. Writing
        the 504 over the (now TLS-wrapped) writer gives the client a
        real status to act on instead of a torn tunnel.
        """
        body = f"504 Gateway Timeout: {message}\r\n".encode()
        resp = (
            b"HTTP/1.1 504 Gateway Timeout\r\n"
            b"Content-Type: text/plain\r\n"
            b"Content-Length: " + str(len(body)).encode() + b"\r\n"
            b"Connection: close\r\n"
            b"\r\n" + body
        )
        try:
            writer.write(resp)
            await writer.drain()
        except Exception:  # noqa: BLE001 — response write is best-effort
            pass

    @staticmethod
    async def _send_proxy_auth_required(writer: asyncio.StreamWriter) -> None:
        """Send HTTP 407 Proxy Authentication Required.

        The ``Proxy-Authenticate`` header advertises Basic with the
        realm ``omnigent`` so any HTTP client following RFC 7235
        will resend with credentials lifted from the proxy URL's
        userinfo component. Body is intentionally generic — leaking
        "you forgot the token" vs "you sent the wrong one" gives a
        probing same-UID attacker free oracle bits.
        """
        body = b"407 Proxy Authentication Required\r\n"
        resp = (
            b"HTTP/1.1 407 Proxy Authentication Required\r\n"
            b'Proxy-Authenticate: Basic realm="omnigent"\r\n'
            b"Content-Type: text/plain\r\n"
            b"Content-Length: " + str(len(body)).encode() + b"\r\n"
            b"Connection: close\r\n"
            b"\r\n" + body
        )
        try:
            writer.write(resp)
            await writer.drain()
        except Exception:  # noqa: BLE001 — response write is best-effort
            pass

    def _check_proxy_auth(self, headers_raw: bytes) -> bool:
        """
        Return ``True`` iff the request is allowed by the auth policy.

        - When :attr:`_auth_token` is ``None``, all requests pass (the
          proxy was constructed without auth — relied on by tests and
          by deployments that don't run the in-helper config FD path).
        - When set, the request MUST carry ``Proxy-Authorization:
          Basic <base64(omnigent:<token>)>``. Compared with
          :func:`hmac.compare_digest` so the time-to-mismatch doesn't
          leak the prefix.
        """
        if self._expected_auth_value is None:
            return True
        # Header parsing: walk CRLF-separated lines, case-insensitive
        # match on the field name. Don't trust ``_parse_header_dict``
        # here because we need the raw value with its exact byte
        # representation for the constant-time compare.
        target = b"proxy-authorization:"
        for line in headers_raw.split(b"\r\n"):
            if line[: len(target)].lower() == target:
                value = line[len(target) :].strip()
                return hmac.compare_digest(value, self._expected_auth_value)
        return False

    @staticmethod
    def _strip_proxy_auth(headers_raw: bytes) -> bytes:
        """
        Return *headers_raw* with any ``Proxy-Authorization`` line
        removed. The header is hop-by-hop (RFC 7235 §4) so MUST NOT
        be forwarded upstream, but we don't rely on the upstream
        server to honor that — we drop it ourselves so a logged
        upstream request can never accidentally carry the token to
        a remote host.
        """
        target = b"proxy-authorization:"
        kept: list[bytes] = []
        for line in headers_raw.split(b"\r\n"):
            if line[: len(target)].lower() == target:
                continue
            kept.append(line)
        return b"\r\n".join(kept)

    @staticmethod
    def _force_connection_close(headers_raw: bytes) -> bytes:
        """
        Force ``Connection: close`` on a request's forwarded header block.

        The proxy serves exactly one inner HTTP request per upstream
        connection and relays the reply by reading until EOF
        (:meth:`_relay_response`). An HTTP/1.1 upstream defaults to
        keep-alive and holds the socket open after the response, so the
        relay would otherwise block on its read until the 60 s timeout
        rather than finishing the moment the body is done.

        That stall also breaks clients that pipeline requests on a single
        connection. ``git``'s libcurl sends its unauthenticated
        ``/info/refs`` probe, receives ``401``, then sends the
        authenticated retry **on the same tunnel**. Because the proxy is
        still parked in the relay read (no upstream EOF), it never reads
        git's second request and git hangs until the caller's timeout.
        ``curl`` happened to dodge this: it consumed a
        ``Content-Length``-framed body and exited while the orphaned relay
        read lingered invisibly.

        Rewriting the hop-by-hop connection headers to a single
        ``Connection: close`` makes the upstream close after one response
        (a prompt, clean EOF for the relay) and signals the client that
        the tunnel is single-shot, so git transparently opens a fresh
        ``CONNECT`` for its retry. ``Connection``, ``Proxy-Connection``,
        and ``Keep-Alive`` are all hop-by-hop (RFC 7230 §6.1), so dropping
        the client's originals and substituting our own is correct rather
        than merely expedient.

        :param headers_raw: Raw request header block (CRLF-separated,
            terminated by a blank line).
        :returns: The header block with any ``Connection`` /
            ``Proxy-Connection`` / ``Keep-Alive`` headers dropped and a
            single ``Connection: close`` appended in the header section.
        """
        msg = _parse_http_headers(headers_raw)
        # ``del`` removes every instance of each hop-by-hop header
        # (RFC 7230 §6.1) before we substitute our own single directive.
        del msg["Connection"]
        del msg["Proxy-Connection"]
        del msg["Keep-Alive"]
        msg["Connection"] = "close"
        return _serialize_http_headers(msg)

    @staticmethod
    def _apply_max_forwards(method: str, headers_raw: bytes) -> tuple[bool, bytes]:
        """
        Enforce ``Max-Forwards`` (RFC 7231 §5.1.2) for TRACE / OPTIONS.

        ``Max-Forwards`` bounds how many intermediaries a TRACE or OPTIONS
        request may traverse. A conformant intermediary that receives one
        of these verbs MUST inspect the header before forwarding:

        - value ``0`` (or a malformed value): the proxy is the final
          recipient and MUST NOT forward — it answers directly.
        - value ``> 0``: decrement by one, then forward.

        The header is ignored on every other method, so those requests
        pass through untouched.

        :param method: HTTP method (case-insensitive), e.g. ``"TRACE"``.
        :param headers_raw: Raw request header block (CRLF-separated).
        :returns: ``(terminate, headers)``. ``terminate`` is ``True`` when
            the proxy must answer as the final recipient (the caller must
            not forward upstream); otherwise ``headers`` is the block to
            forward, with ``Max-Forwards`` decremented when it was present.
        """
        # Normalize here so the guard holds even if a future caller forgets
        # to upper-case the verb (both current callers already do).
        if method.upper() not in _MAX_FORWARDS_METHODS:
            return False, headers_raw
        msg = _parse_http_headers(headers_raw)
        raw = msg.get("Max-Forwards")
        if raw is None:
            # No hop limit expressed — forward as a transparent hop.
            return False, headers_raw
        try:
            remaining = int(raw.strip())
        except ValueError:
            # A malformed count is treated as exhausted: terminate at the
            # proxy rather than forward an ambiguous hop budget upstream.
            remaining = 0
        if remaining <= 0:
            return True, headers_raw
        del msg["Max-Forwards"]
        msg["Max-Forwards"] = str(remaining - 1)
        return False, _serialize_http_headers(msg)

    @staticmethod
    def _build_trace_echo(request_line: bytes, headers_raw: bytes) -> bytes:
        """
        Reflect a TRACE request as a ``message/http`` payload.

        RFC 7231 §4.3.8 has the final recipient echo the received request
        so the client can see what arrived. We drop the headers that could
        carry a secret (``Authorization`` / ``Cookie`` /
        ``Proxy-Authorization``) so the reflection can never hand a
        credential back to the caller — the exact leak this hardening
        exists to prevent.

        :param request_line: The origin-form request line to echo, e.g.
            ``b"TRACE /path HTTP/1.1\\r\\n"``.
        :param headers_raw: Raw request header block (CRLF-separated).
        :returns: The ``message/http`` body: the request line followed by
            the (sensitive-stripped) header block.
        """
        msg = _parse_http_headers(headers_raw)
        del msg["Authorization"]
        del msg["Cookie"]
        del msg["Proxy-Authorization"]
        return request_line + _serialize_http_headers(msg)

    async def _send_max_forwards_reply(
        self,
        writer: asyncio.StreamWriter,
        method: str,
        request_line: bytes,
        headers_raw: bytes,
    ) -> None:
        """
        Answer a TRACE / OPTIONS request as the final recipient.

        Called when ``Max-Forwards`` reached zero and the proxy must halt
        the request instead of forwarding (see :meth:`_apply_max_forwards`).
        TRACE reflects the received message (``message/http``) with any
        sensitive headers stripped; OPTIONS reports the proxy's own
        communication options via ``Allow``.

        Any request body (e.g. an ``OPTIONS`` with ``Content-Length``) is
        intentionally left undrained: the reply sets ``Connection: close``
        and the caller tears the connection down, so leftover bytes are
        discarded rather than mistaken for a pipelined request.

        :param writer: Stream to write the response to (the plaintext
            client writer, or the MITM ``tls_writer`` inside CONNECT).
        :param method: ``"TRACE"`` or ``"OPTIONS"`` (upper-case).
        :param request_line: Origin-form request line, echoed for TRACE.
        :param headers_raw: Raw request header block, echoed for TRACE.
        """
        if method == "TRACE":
            try:
                body = self._build_trace_echo(request_line, headers_raw)
            except ValueError as exc:
                await self._reject_malformed_headers(
                    writer, method, request_line.decode("latin-1").split(" ")[1], exc
                )
                return
            resp = (
                b"HTTP/1.1 200 OK\r\n"
                b"Content-Type: message/http\r\n"
                b"Content-Length: " + str(len(body)).encode() + b"\r\n"
                b"Connection: close\r\n"
                b"\r\n" + body
            )
        else:  # OPTIONS
            # This ``Allow`` list is intentionally static and proxy-scoped:
            # it advertises the verbs the proxy itself answers for as the
            # final recipient of a ``Max-Forwards: 0`` request, NOT the
            # origin's capabilities (which are never queried on this path).
            resp = (
                b"HTTP/1.1 200 OK\r\n"
                b"Allow: GET, HEAD, POST, PUT, DELETE, PATCH, OPTIONS, TRACE\r\n"
                b"Content-Length: 0\r\n"
                b"Connection: close\r\n"
                b"\r\n"
            )
        try:
            writer.write(resp)
            await writer.drain()
        except Exception:  # noqa: BLE001 — response write is best-effort
            pass
