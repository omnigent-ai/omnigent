"""The egress proxy must never move an injected credential out of the header block.

The proxy parses a client's header block, edits it (credential injection, the
``Connection: close`` rewrite) and serializes it again. If the serialized block
gains a blank line before its end, the upstream reads everything after it,
including an injected ``Authorization``, as the request body and can echo it
back into the sandbox.
"""

import asyncio
import email.policy
import inspect
import logging
import ssl
from pathlib import Path
from types import SimpleNamespace

import pytest

from omnigent.inner.credential_proxy import CredentialRewriteRule
from omnigent.inner.egress import proxy as egress_proxy

SECRET = "real-upstream-secret"
HOST = "api.example.com"
OTHER_HOST = "other.example.com"

# A non-ASCII byte followed by an RFC 2047 encoded line feed: email.policy.HTTP
# parses this Message-ID as InvalidMessageID and wrote the decoded LF back raw.
POISONED_MESSAGE_ID = b"\xff=?utf-8?q?=0A?="


def _block(*lines: bytes) -> bytes:
    return b"".join(line + b"\r\n" for line in lines) + b"\r\n"


@pytest.fixture
def proxy(monkeypatch: pytest.MonkeyPatch) -> egress_proxy.EgressProxy:
    # The MITM certificate cache loads CA files at construction; header
    # rewriting never touches it, so a stand-in keeps the test file-free.
    monkeypatch.setattr(egress_proxy, "HostCertCache", lambda *_: None)
    return egress_proxy.EgressProxy(
        [],
        Path("unused-ca.pem"),
        Path("unused-ca.key"),
        credential_rewrites=[
            CredentialRewriteRule(host=HOST, scheme="bearer", real_secret=SECRET)
        ],
    )


@pytest.fixture
def unverified_serializer(monkeypatch: pytest.MonkeyPatch) -> None:
    # Python 3.12's generator refuses a folded value itself (verify_generated_headers),
    # which would hide the proxy's own checks. Turn that off so these tests reach them.
    monkeypatch.setattr(
        egress_proxy,
        "_HTTP_HEADER_POLICY",
        email.policy.HTTP.clone(utf8=True, verify_generated_headers=False),
    )


def test_poisoned_message_id_never_moves_injected_credential_into_body(proxy) -> None:
    headers = _block(
        f"Host: {HOST}".encode(),
        b"Content-Length: 120",
        b"Message-ID: " + POISONED_MESSAGE_ID,
        b"Content-Type: application/x-www-form-urlencoded",
    )

    result = proxy._rewrite_authorization(method="POST", host=HOST, headers_raw=headers)

    assert result.error is None
    assert result.headers == _block(
        f"Host: {HOST}".encode(),
        b"Content-Length: 120",
        b"Message-ID: " + POISONED_MESSAGE_ID,
        b"Content-Type: application/x-www-form-urlencoded",
        f"Authorization: Bearer {SECRET}".encode(),
    )


def test_refolding_policy_refuses_the_poisoned_message_id_instead_of_forwarding_it(
    proxy, monkeypatch: pytest.MonkeyPatch
) -> None:
    # email.policy.HTTP (utf8=False) refolds the value and writes the decoded line
    # feed raw. Verification is off so the proxy's own serializer checks do the refusing.
    monkeypatch.setattr(
        egress_proxy,
        "_HTTP_HEADER_POLICY",
        email.policy.HTTP.clone(verify_generated_headers=False),
    )
    headers = _block(f"Host: {HOST}".encode(), b"Message-ID: " + POISONED_MESSAGE_ID)

    result = proxy._rewrite_authorization(method="POST", host=HOST, headers_raw=headers)

    assert result.error == "malformed request headers"
    assert result.malformed
    assert SECRET.encode() not in result.headers


def test_serializer_rejects_a_value_that_would_split_the_block(unverified_serializer) -> None:
    msg = egress_proxy._parse_http_headers(_block(b"Host: example.com"))
    # set_raw skips the setter's CR/LF check, like a value the parser produced.
    msg.set_raw("X-Split", "a\r\n\r\nAuthorization: Bearer leaked")

    with pytest.raises(ValueError):
        egress_proxy._serialize_http_headers(msg)


def test_stdlib_refusal_is_reported_as_value_error() -> None:
    # With verification on, the stdlib raises HeaderWriteError first; the proxy must still
    # answer with ValueError, which the callers turn into a 403.
    msg = egress_proxy._parse_http_headers(_block(b"Host: example.com"))
    msg.set_raw("X-Split", "a\r\n\r\nAuthorization: Bearer leaked")

    with pytest.raises(ValueError):
        egress_proxy._serialize_http_headers(msg)


def test_serializer_requires_the_block_to_end_with_a_blank_line(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    # A headers-only message from the stdlib always ends with a blank line, so no
    # real input reaches this guard. A stand-in that stops after the last field line
    # shows the proxy refuses it on its own.
    msg = egress_proxy._parse_http_headers(_block(b"Host: example.com", b"X-A: b"))
    monkeypatch.setattr(msg, "as_bytes", lambda **_: b"Host: example.com\r\nX-A: b\r\n")

    with pytest.raises(ValueError, match="not terminated by one blank line"):
        egress_proxy._serialize_http_headers(msg)


def test_parser_rejects_a_line_that_is_not_a_header_field() -> None:
    with pytest.raises(ValueError):
        egress_proxy._parse_http_headers(
            b"Host: example.com\r\nnot a header field\r\nAccept: */*\r\n\r\n"
        )


def test_connection_close_keeps_poisoned_message_id_byte_for_byte() -> None:
    headers = _block(b"Host: example.com", b"Message-ID: " + POISONED_MESSAGE_ID)

    assert egress_proxy.EgressProxy._force_connection_close(headers) == _block(
        b"Host: example.com", b"Message-ID: " + POISONED_MESSAGE_ID, b"Connection: close"
    )


def test_injection_keeps_ordinary_and_non_ascii_values_as_sent(proxy) -> None:
    headers = _block(
        f"Host: {HOST}".encode(),
        b"User-Agent: curl/8.5.0",
        "X-Title: café".encode(),
    )

    result = proxy._rewrite_authorization(method="GET", host=HOST, headers_raw=headers)

    assert result.error is None
    assert result.headers == _block(
        f"Host: {HOST}".encode(),
        b"User-Agent: curl/8.5.0",
        "X-Title: café".encode(),
        f"Authorization: Bearer {SECRET}".encode(),
    )


@pytest.mark.parametrize("byte", [b"\x0b", b"\x0c", b"\x1c", b"\x1d", b"\x1e"])
def test_parser_rejects_control_bytes_serialization_would_split_at(proxy, byte: bytes) -> None:
    # str.splitlines breaks at these too, so folding on the way out would turn
    # the rest of the value into a header field the proxy never saw.
    headers = _block(f"Host: {HOST}".encode(), b"X-Note: a" + byte + b"Content-Length: 0")

    with pytest.raises(ValueError):
        egress_proxy._parse_http_headers(headers)
    result = proxy._rewrite_authorization(method="POST", host=HOST, headers_raw=headers)
    assert result.error == "malformed request headers"
    assert SECRET.encode() not in result.headers


def test_serializer_rejects_a_value_folded_into_extra_lines(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    # Python 3.12.3 folds a value at \x0b into extra lines that look like header
    # fields, and the field-line check passes them, so only the one-line-per-header
    # count refuses this. The stand-in emits that folded output on any interpreter,
    # since 3.12.11 and 3.12.3 differ in what they fold.
    msg = egress_proxy._parse_http_headers(_block(b"Host: example.com"))
    msg.set_raw("X-Fold", "a\x0bContent-Length: 0")
    monkeypatch.setattr(
        msg, "as_bytes", lambda **_: b"Host: example.com\r\nX-Fold: a\r\nContent-Length: 0\r\n\r\n"
    )

    with pytest.raises(ValueError, match="one line per header"):
        egress_proxy._serialize_http_headers(msg)


class _StrictFramingProxy(egress_proxy.EgressProxy):
    """Stands in for the model relays, whose strict framing parser 403s ordinary headers."""

    @staticmethod
    def _parse_inner_content_length(headers_raw: bytes) -> int:
        raise ValueError("strict model-host framing")

    async def _assert_destination_allowed(self, host: str, port: int) -> str | None:
        raise PermissionError("destination check reached")


class _RecordingWriter:
    def __init__(self) -> None:
        self.data = b""

    def write(self, data: bytes) -> None:
        self.data += data

    async def drain(self) -> None:
        pass


class _ConnectWriter(_RecordingWriter):
    """The outer CONNECT socket; the handler pauses reading on its transport."""

    def __init__(self) -> None:
        super().__init__()
        self.transport = SimpleNamespace(pause_reading=lambda: None)


def test_plain_http_keeps_the_generic_framing_parser(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(egress_proxy, "HostCertCache", lambda *_: None)
    monkeypatch.setattr(egress_proxy, "check_request", lambda *_, **__: True)
    proxy = _StrictFramingProxy([], Path("unused-ca.pem"), Path("unused-ca.key"))
    writer = _RecordingWriter()
    headers = _block(
        b"Host: example.com", b"Proxy-Connection: Keep-Alive", b"X-Forwarded-For: 10.0.0.1"
    )

    async def handle() -> None:
        await proxy._handle_http(
            writer,
            asyncio.StreamReader(),
            "GET",
            "http://example.com/",
            b"GET http://example.com/ HTTP/1.1\r\n",
            headers,
        )

    asyncio.run(handle())

    assert b"destination check reached" in writer.data


@pytest.mark.parametrize("byte", [b"\x01", b"\x08", b"\x0e", b"\x1b", b"\x1f", b"\x7f"])
def test_control_bytes_that_cannot_end_a_line_forward_unchanged(proxy, byte: bytes) -> None:
    # h11 and requests send these in values; refusing them 403s every such request.
    value = b"X-Trace: a" + byte + b"b"
    headers = _block(f"Host: {HOST}".encode(), value)

    result = proxy._rewrite_authorization(method="GET", host=HOST, headers_raw=headers)

    assert result.error is None
    assert result.headers == _block(
        f"Host: {HOST}".encode(), value, f"Authorization: Bearer {SECRET}".encode()
    )
    assert value + b"\r\n" in egress_proxy.EgressProxy._force_connection_close(headers)


@pytest.mark.parametrize("value", ["a\x00b", "a\rb", "a\nb"])
def test_serializer_refuses_nul_and_line_breaks_in_a_value(
    unverified_serializer, value: str
) -> None:
    msg = egress_proxy._parse_http_headers(_block(b"Host: example.com"))
    # set_raw skips the setter's checks, like a value the parser produced.
    msg.set_raw("X-Note", value)

    with pytest.raises(ValueError):
        egress_proxy._serialize_http_headers(msg)


def test_obs_fold_is_joined_with_one_space_and_cannot_add_a_header() -> None:
    # RFC 9112 §5.2: a proxy may replace each obs-fold with a space. The forged
    # Authorization line stays inside the value, so the upstream sees one header.
    raw = b"Host: example.com\r\nX-Folded: a\r\n b\r\n Authorization: forged\r\n\r\n"

    forwarded = egress_proxy.EgressProxy._force_connection_close(raw)

    assert forwarded == _block(
        b"Host: example.com", b"X-Folded: a b Authorization: forged", b"Connection: close"
    )


def test_field_names_with_rfc_delimiters_are_forwarded() -> None:
    # Clients send these in names (requests does). None of them can end a line.
    name = b'X(a),b/c;d<e=f>g?h@i[j\\k]l{m}"n'

    forwarded = egress_proxy.EgressProxy._force_connection_close(
        _block(b"Host: example.com", name + b": 1")
    )

    assert name + b": 1\r\n" in forwarded


def test_trace_echo_refuses_a_header_it_cannot_serialize(proxy) -> None:
    # The echo re-serializes the block and refuses this name. The reply must be
    # a 403, not an exception that drops the connection.
    headers = _block(b"Host: example.com", b"Max-Forwards: 0", b"Bad Name: x")
    writer = _RecordingWriter()

    asyncio.run(proxy._send_max_forwards_reply(writer, "TRACE", b"TRACE / HTTP/1.1\r\n", headers))

    assert writer.data.startswith(b"HTTP/1.1 403 Forbidden")
    assert b"malformed request headers" in writer.data


def test_refused_block_logs_a_fixed_reason_without_the_header_value(proxy, caplog) -> None:
    caplog.set_level(logging.WARNING, logger=egress_proxy.logger.name)
    headers = _block(f"Host: {HOST}".encode(), b"X-Note: leaked-value\x0bTail")

    result = proxy._rewrite_authorization(method="POST", host=HOST, headers_raw=headers)

    assert result.error == "malformed request headers"
    messages = [record.getMessage() for record in caplog.records]
    assert any("REJECT-MALFORMED-HEADERS" in message for message in messages)
    assert not any("leaked-value" in message for message in messages)


def test_content_length_error_does_not_echo_the_header_value() -> None:
    with pytest.raises(ValueError) as excinfo:
        egress_proxy.EgressProxy._parse_inner_content_length(
            _block(b"Content-Length: leaked-value")
        )

    assert "leaked-value" not in str(excinfo.value)


PLACEHOLDER = "oa_cred_test-placeholder"


@pytest.fixture
def placeholder_proxy(monkeypatch: pytest.MonkeyPatch) -> egress_proxy.EgressProxy:
    monkeypatch.setattr(egress_proxy, "HostCertCache", lambda *_: None)
    return egress_proxy.EgressProxy(
        [],
        Path("unused-ca.pem"),
        Path("unused-ca.key"),
        credential_rewrites=[
            CredentialRewriteRule(
                host=HOST, scheme="bearer", real_secret=SECRET, synthetic=PLACEHOLDER
            )
        ],
    )


def test_placeholder_swap_drops_the_clients_other_authorization_value(placeholder_proxy) -> None:
    headers = _block(
        f"Host: {HOST}".encode(),
        f"Authorization: Bearer {PLACEHOLDER}".encode(),
        b"Authorization: Bearer client-own",
        b"Content-Type: application/json",
    )

    result = placeholder_proxy._rewrite_authorization(
        method="POST", host=HOST, headers_raw=headers
    )

    assert result.error is None
    assert result.headers == _block(
        f"Host: {HOST}".encode(),
        b"Content-Type: application/json",
        f"Authorization: Bearer {SECRET}".encode(),
    )


def test_placeholder_swap_drops_every_other_authorization_value(placeholder_proxy) -> None:
    # The encoded word would be re-emitted in decoded form if it were kept.
    headers = _block(
        f"Host: {HOST}".encode(),
        f"Authorization: Bearer {PLACEHOLDER}".encode(),
        b"Authorization: Basic Y2xpZW50OnB3",
        b"Authorization: =?utf-8?q?Bearer=20client-own?=",
    )

    result = placeholder_proxy._rewrite_authorization(
        method="POST", host=HOST, headers_raw=headers
    )

    assert result.error is None
    assert result.headers == _block(
        f"Host: {HOST}".encode(), f"Authorization: Bearer {SECRET}".encode()
    )
    assert b"client-own" not in result.headers
    assert b"Y2xpZW50" not in result.headers


def test_default_path_forwards_client_authorization_values_unchanged(placeholder_proxy) -> None:
    # No placeholder in the request: the client's own values pass through byte for byte.
    headers = _block(
        f"Host: {HOST}".encode(),
        b"Authorization: Basic Y2xpZW50OnB3",
        b"Authorization: =?utf-8?q?Bearer=20client-own?=",
    )

    result = placeholder_proxy._rewrite_authorization(method="GET", host=HOST, headers_raw=headers)

    assert result.error is None
    assert result.headers == headers


def test_bound_host_injection_that_cannot_be_serialized_is_refused_without_the_secret(
    proxy,
) -> None:
    # No Authorization in the client's block, so the bound host's credential is injected
    # and the serializer refuses the NUL. The refusal must come from this pass, not later.
    headers = _block(f"Host: {HOST}".encode(), b"X-Note: a\x00b")

    result = proxy._rewrite_authorization(method="POST", host=HOST, headers_raw=headers)

    assert result.error == "malformed request headers"
    assert result.malformed
    assert SECRET.encode() not in result.headers


# Handler-level checks. The upstream dial is replaced by a recorder, so a refused
# request is shown to stop before any connection, not just to return an error.


class _UpstreamRecorder:
    def __init__(self) -> None:
        self.attempts: list[str] = []

    async def __call__(self, host: str, connect_host: str, port: int, ssl_ctx=None):
        self.attempts.append(f"{host}:{port}")
        raise ConnectionError("upstream dialed")


@pytest.fixture
def upstream(monkeypatch: pytest.MonkeyPatch) -> _UpstreamRecorder:
    recorder = _UpstreamRecorder()
    monkeypatch.setattr(egress_proxy, "_open_upstream", recorder)
    monkeypatch.setattr(egress_proxy, "check_request", lambda *_, **__: True)
    monkeypatch.setattr(egress_proxy, "check_host", lambda *_, **__: True)
    return recorder


def _allow_destination(proxy: egress_proxy.EgressProxy, monkeypatch: pytest.MonkeyPatch) -> None:
    async def allowed(host: str, port: int) -> None:
        return None

    monkeypatch.setattr(proxy, "_assert_destination_allowed", allowed)


async def _drive_http(proxy: egress_proxy.EgressProxy, host: str, headers: bytes) -> bytes:
    writer = _RecordingWriter()
    await proxy._handle_http(
        writer, asyncio.StreamReader(), "GET", f"http://{host}/", b"GET / HTTP/1.1\r\n", headers
    )
    return writer.data


async def _drive_https(proxy: egress_proxy.EgressProxy, host: str, headers: bytes) -> bytes:
    writer = _RecordingWriter()
    await proxy._forward_https(writer, host, 443, "GET", "/", b"GET / HTTP/1.1\r\n", headers, b"")
    return writer.data


class _FakeCertCache:
    def get_ssl_context(self, host: str) -> ssl.SSLContext:
        return ssl.create_default_context()


class _MitmTransport:
    """The transport start_tls returns; records what the proxy writes back to the client."""

    def __init__(self, protocol: asyncio.StreamReaderProtocol) -> None:
        self._protocol = protocol
        self.written = b""
        self._closing = False

    def write(self, data: bytes) -> None:
        self.written += data

    def is_closing(self) -> bool:
        return self._closing

    def close(self) -> None:
        if not self._closing:
            self._closing = True
            self._protocol.connection_lost(None)

    def get_extra_info(self, name: str, default=None):
        return default

    def pause_reading(self) -> None:
        pass

    def resume_reading(self) -> None:
        pass


async def _drive_connect(proxy: egress_proxy.EgressProxy, host: str, inner: bytes) -> bytes:
    """Run CONNECT with the TLS handshake stubbed; the MITM side receives ``inner`` at once."""
    loop = asyncio.get_running_loop()
    mitm: list[_MitmTransport] = []

    async def start_tls(transport, protocol, ssl_ctx, *, server_side):
        tls = _MitmTransport(protocol)
        protocol.connection_made(tls)
        protocol.data_received(inner)
        mitm.append(tls)
        return tls

    loop.start_tls = start_tls  # the loop is per-test under asyncio.run
    proxy._cert_cache = _FakeCertCache()
    await proxy._handle_connect(_ConnectWriter(), asyncio.StreamReader(), f"{host}:443", b"")
    return b"".join(tls.written for tls in mitm)


async def _drive_connect_get(proxy: egress_proxy.EgressProxy, host: str, headers: bytes) -> bytes:
    return await _drive_connect(proxy, host, b"GET / HTTP/1.1\r\n" + headers)


_DRIVERS = {"http": _drive_http, "https": _drive_https, "connect": _drive_connect_get}


@pytest.mark.parametrize("transport", ["http", "https", "connect"])
def test_well_formed_block_reaches_the_upstream(proxy, upstream, monkeypatch, transport) -> None:
    # Control: the recorder is reached on a good block, so the refusals below are not vacuous.
    _allow_destination(proxy, monkeypatch)

    data = asyncio.run(_DRIVERS[transport](proxy, HOST, _block(f"Host: {HOST}".encode())))

    assert upstream.attempts == [f"{HOST}:{80 if transport == 'http' else 443}"]
    assert data.startswith(b"HTTP/1.1 502")


@pytest.mark.parametrize("transport", ["http", "https"])
@pytest.mark.parametrize(
    "host, value",
    [
        # Parses and needs no rewrite, so only the serializer refuses it.
        (OTHER_HOST, b"X-Note: a\x00b"),
        # Refused by the parser that the rewrite runs first.
        (OTHER_HOST, b"X-Note: a\x0bb"),
        # Bound host: refused while the credential is being injected.
        (HOST, b"X-Note: a\x00b"),
    ],
)
def test_malformed_block_gets_403_and_never_reaches_upstream(
    proxy, upstream, monkeypatch, transport, host, value
) -> None:
    _allow_destination(proxy, monkeypatch)
    headers = _block(f"Host: {host}".encode(), value)

    data = asyncio.run(_DRIVERS[transport](proxy, host, headers))

    assert data.startswith(b"HTTP/1.1 403 Forbidden")
    assert b"malformed request headers" in data
    assert SECRET.encode() not in data
    assert upstream.attempts == []


@pytest.mark.parametrize(
    "method, host, lines, reason",
    [
        # Max-Forwards makes CONNECT re-serialize an OPTIONS block with a NUL in it.
        (
            "OPTIONS",
            OTHER_HOST,
            (b"Max-Forwards: 1", b"X-Note: a\x00b"),
            b"malformed request headers",
        ),
        # Bound host: the injected Authorization cannot be serialized next to the NUL.
        ("GET", HOST, (b"X-Note: a\x00b",), b"malformed request headers"),
        # Refused by the inner Host and framing check before any rewrite runs.
        ("GET", OTHER_HOST, (b"X-Note: a\x0bb",), b"malformed inner request"),
    ],
)
def test_malformed_connect_inner_request_gets_403_and_never_reaches_upstream(
    proxy, upstream, monkeypatch, method, host, lines, reason
) -> None:
    _allow_destination(proxy, monkeypatch)
    inner = f"{method} / HTTP/1.1\r\n".encode() + _block(f"Host: {host}".encode(), *lines)

    data = asyncio.run(_drive_connect(proxy, host, inner))

    assert data.startswith(b"HTTP/1.1 403 Forbidden")
    assert reason in data
    assert SECRET.encode() not in data
    assert upstream.attempts == []


@pytest.fixture
def transformed_proxy(monkeypatch: pytest.MonkeyPatch) -> egress_proxy.EgressProxy:
    # Only the MITM copy of the proxy has a request body transform; the other copy has none.
    if "request_body_transform" not in inspect.signature(egress_proxy.EgressProxy).parameters:
        pytest.skip("this proxy copy has no request body transform")
    monkeypatch.setattr(egress_proxy, "HostCertCache", lambda *_: None)
    return egress_proxy.EgressProxy(
        [],
        Path("unused-ca.pem"),
        Path("unused-ca.key"),
        credential_rewrites=[
            CredentialRewriteRule(host=HOST, scheme="bearer", real_secret=SECRET)
        ],
        # Any change to the body makes the transform re-serialize the header block.
        request_body_transform=lambda method, host, port, path, body: body + b"!",
    )


@pytest.mark.parametrize("transport", ["http", "https", "connect"])
def test_malformed_block_gets_403_when_a_body_transform_rewrites_it(
    transformed_proxy, upstream, monkeypatch, transport
) -> None:
    _allow_destination(transformed_proxy, monkeypatch)
    headers = _block(f"Host: {OTHER_HOST}".encode(), b"X-Note: a\x00b")

    data = asyncio.run(_DRIVERS[transport](transformed_proxy, OTHER_HOST, headers))

    assert data.startswith(b"HTTP/1.1 403 Forbidden")
    assert b"malformed request headers" in data
    assert upstream.attempts == []


@pytest.mark.parametrize("transport", ["http", "https"])
def test_placeholder_for_another_host_gets_403_and_never_reaches_upstream(
    placeholder_proxy, upstream, monkeypatch, transport
) -> None:
    # The cross-host leak guard: a placeholder sent to an unbound host is refused, not forwarded.
    _allow_destination(placeholder_proxy, monkeypatch)
    headers = _block(
        f"Host: {OTHER_HOST}".encode(), f"Authorization: Bearer {PLACEHOLDER}".encode()
    )

    data = asyncio.run(_DRIVERS[transport](placeholder_proxy, OTHER_HOST, headers))

    assert data.startswith(b"HTTP/1.1 403 Forbidden")
    assert upstream.attempts == []
