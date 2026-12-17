"""Shared ephemeral mTLS PKI and HTTP/2 client helpers for egress tests."""

from __future__ import annotations

import datetime
import socket
import ssl
from collections.abc import Sequence
from pathlib import Path
from typing import Any

import h2.config
import h2.connection
import h2.events
from cryptography import x509
from cryptography.hazmat.primitives import hashes, serialization
from cryptography.hazmat.primitives.asymmetric import ec
from cryptography.x509.oid import ExtendedKeyUsageOID, NameOID


def generate_mtls_ca(
    tmp_dir: Path, name: str = "test-ca"
) -> tuple[x509.Certificate, ec.EllipticCurvePrivateKey, Path]:
    """Generate an ephemeral EC P-256 CA certificate and write its PEM to *tmp_dir*."""
    key = ec.generate_private_key(ec.SECP256R1())
    now = datetime.datetime.now(datetime.UTC)
    subject = x509.Name([x509.NameAttribute(NameOID.COMMON_NAME, name)])
    cert = (
        x509.CertificateBuilder()
        .subject_name(subject)
        .issuer_name(subject)
        .public_key(key.public_key())
        .serial_number(x509.random_serial_number())
        .not_valid_before(now - datetime.timedelta(minutes=5))
        .not_valid_after(now + datetime.timedelta(hours=1))
        .add_extension(x509.BasicConstraints(ca=True, path_length=None), critical=True)
        .sign(key, hashes.SHA256())
    )
    tmp_dir.mkdir(parents=True, exist_ok=True)
    ca_path = tmp_dir / f"{name}.pem"
    ca_path.write_bytes(cert.public_bytes(serialization.Encoding.PEM))
    return cert, key, ca_path


def issue_mtls_leaf(
    tmp_dir: Path,
    ca_cert: x509.Certificate,
    ca_key: ec.EllipticCurvePrivateKey,
    *,
    common_name: str,
    dns_names: tuple[str, ...] = (),
    client_auth: bool = False,
    prefix: str | None = None,
) -> tuple[Path, Path]:
    """Issue an ephemeral EC P-256 leaf certificate and key signed by *ca_cert*."""
    leaf_key = ec.generate_private_key(ec.SECP256R1())
    now = datetime.datetime.now(datetime.UTC)
    builder = (
        x509.CertificateBuilder()
        .subject_name(x509.Name([x509.NameAttribute(NameOID.COMMON_NAME, common_name)]))
        .issuer_name(ca_cert.subject)
        .public_key(leaf_key.public_key())
        .serial_number(x509.random_serial_number())
        .not_valid_before(now - datetime.timedelta(minutes=5))
        .not_valid_after(now + datetime.timedelta(hours=1))
        .add_extension(x509.BasicConstraints(ca=False, path_length=None), critical=True)
    )
    if dns_names:
        builder = builder.add_extension(
            x509.SubjectAlternativeName([x509.DNSName(h) for h in dns_names]),
            critical=False,
        )
    eku = ExtendedKeyUsageOID.CLIENT_AUTH if client_auth else ExtendedKeyUsageOID.SERVER_AUTH
    builder = builder.add_extension(x509.ExtendedKeyUsage([eku]), critical=False)
    cert = builder.sign(ca_key, hashes.SHA256())
    cert_pem = cert.public_bytes(serialization.Encoding.PEM)
    key_pem = leaf_key.private_bytes(
        serialization.Encoding.PEM,
        serialization.PrivateFormat.PKCS8,
        serialization.NoEncryption(),
    )
    tmp_dir.mkdir(parents=True, exist_ok=True)
    stem = prefix or common_name.replace(".", "_")
    cert_path = tmp_dir / f"{stem}.crt"
    key_path = tmp_dir / f"{stem}.key"
    cert_path.write_bytes(cert_pem)
    key_path.write_bytes(key_pem)
    return cert_path, key_path


def write_combined_pem(cert_path: Path, key_path: Path, dest: Path) -> Path:
    """Write a combined cert+key PEM file for single-file mTLS tests."""
    dest.write_bytes(cert_path.read_bytes() + key_path.read_bytes())
    return dest


def peer_common_name(peercert: dict[str, Any] | None) -> str | None:
    """Extract the ``commonName`` RDN from an ``SSLSocket.getpeercert()`` dict."""
    if not peercert:
        return None
    for rdn in peercert.get("subject", ()):
        for attr_name, attr_val in rdn:
            if attr_name == "commonName":
                return str(attr_val)
    return None


def resolve_to_ips(ips: Sequence[str]):
    """Build a ``loop.getaddrinfo`` stub returning one entry per IP in *ips*."""

    async def _fake_getaddrinfo(
        host: str, port: int, family: int = 0, type: int = 0, proto: int = 0, flags: int = 0
    ):
        del host, family, type, proto, flags
        results = []
        for ip in ips:
            af = socket.AF_INET6 if ":" in ip else socket.AF_INET
            sockaddr = (ip, port, 0, 0) if af == socket.AF_INET6 else (ip, port)
            results.append((af, socket.SOCK_STREAM, 6, "", sockaddr))
        return results

    return _fake_getaddrinfo


def h2_client_exchange(
    proxy_port: int,
    connect_target: str,
    server_hostname: str,
    ca_bundle_path: Path,
    request_headers: list[tuple[str, str]],
    request_body: bytes = b"",
    request_trailers: list[tuple[str, str]] | None = None,
) -> tuple[dict[str, str], bytes, dict[str, str]]:
    """Open an HTTP/2 CONNECT MITM tunnel and exchange one request/response stream."""
    sock = socket.create_connection(("127.0.0.1", proxy_port), timeout=10)
    try:
        sock.sendall(
            f"CONNECT {connect_target} HTTP/1.1\r\nHost: {connect_target}\r\n\r\n".encode()
        )
        head = b""
        while b"\r\n\r\n" not in head:
            chunk = sock.recv(4096)
            if not chunk:
                break
            head += chunk
        assert head.startswith(b"HTTP/1.1 200"), f"CONNECT rejected: {head!r}"

        ctx = ssl.create_default_context(cafile=str(ca_bundle_path))
        ctx.set_alpn_protocols(["h2"])
        tls = ctx.wrap_socket(sock, server_hostname=server_hostname)
        try:
            assert tls.selected_alpn_protocol() == "h2"
            conn = h2.connection.H2Connection(
                config=h2.config.H2Configuration(client_side=True, header_encoding="utf-8")
            )
            conn.initiate_connection()
            stream_id = conn.get_next_available_stream_id()
            has_more = bool(request_body) or bool(request_trailers)
            conn.send_headers(stream_id, request_headers, end_stream=not has_more)
            tls.sendall(conn.data_to_send())

            pending_body = bytearray(request_body)
            pending_trailers = list(request_trailers) if request_trailers else None
            sent_end = not has_more

            def _pump_outbound() -> None:
                nonlocal pending_trailers, sent_end
                while pending_body:
                    window = conn.local_flow_control_window(stream_id)
                    if window <= 0:
                        break
                    chunk_len = min(len(pending_body), window, conn.max_outbound_frame_size)
                    piece = bytes(pending_body[:chunk_len])
                    del pending_body[:chunk_len]
                    end_now = not pending_body and pending_trailers is None
                    conn.send_data(stream_id, piece, end_stream=end_now)
                    if end_now:
                        sent_end = True
                if not pending_body and not sent_end and pending_trailers is not None:
                    conn.send_headers(stream_id, pending_trailers, end_stream=True)
                    pending_trailers = None
                    sent_end = True

            _pump_outbound()
            out = conn.data_to_send()
            if out:
                tls.sendall(out)

            resp_headers: dict[str, str] = {}
            resp_trailers: dict[str, str] = {}
            resp_body = bytearray()
            done = False
            while not done:
                data = tls.recv(65536)
                if not data:
                    break
                for event in conn.receive_data(data):
                    if isinstance(event, h2.events.ResponseReceived):
                        resp_headers = dict(event.headers)
                    elif isinstance(event, h2.events.DataReceived):
                        resp_body.extend(event.data)
                        if event.flow_controlled_length > 0:
                            conn.acknowledge_received_data(
                                event.flow_controlled_length, event.stream_id
                            )
                    elif isinstance(event, h2.events.TrailersReceived):
                        resp_trailers = dict(event.headers)
                    elif isinstance(event, h2.events.WindowUpdated):
                        _pump_outbound()
                    elif isinstance(event, (h2.events.StreamEnded, h2.events.StreamReset)):
                        done = True
                _pump_outbound()
                out = conn.data_to_send()
                if out:
                    tls.sendall(out)
            return resp_headers, bytes(resp_body), resp_trailers
        finally:
            tls.close()
    finally:
        sock.close()
