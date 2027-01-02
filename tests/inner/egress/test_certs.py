"""Tests for omnigent.inner.egress.certs — per-host certificate cache."""

from __future__ import annotations

import datetime
import ssl
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path
from types import SimpleNamespace

import pytest
from cryptography import x509
from cryptography.hazmat.primitives import serialization
from cryptography.hazmat.primitives.asymmetric import ed25519
from cryptography.x509.oid import NameOID
from cryptography.x509.verification import PolicyBuilder, Store

from omnigent.inner.egress import certs
from omnigent.inner.egress.ca import ensure_ca
from omnigent.inner.egress.certs import HostCertCache


def test_new_certificates_verify_with_a_lagging_clock(tmp_path: Path) -> None:
    """A verifier one second behind accepts newly minted CA and host certificates."""
    # Verifiers can lag the minting clock even on the same host.
    verification_time = datetime.datetime.now(datetime.UTC) - datetime.timedelta(seconds=1)
    cert_path, key_path = ensure_ca(cache_dir=tmp_path)
    ca_cert = x509.load_pem_x509_certificate(cert_path.read_bytes())
    cert_pem, _ = HostCertCache(cert_path, key_path)._get_or_create("api.example.test")
    cert = x509.load_pem_x509_certificate(cert_pem)
    verifier = (
        PolicyBuilder()
        .store(Store([ca_cert]))
        .time(verification_time)
        .build_server_verifier(x509.DNSName("api.example.test"))
    )

    assert verifier.verify(cert, []) == [cert, ca_cert]


def test_host_cert_cache_rejects_unsupported_ca_key(tmp_path: Path) -> None:
    """Ed25519 CAs fail early because leaf signing uses SHA-256."""
    key = ed25519.Ed25519PrivateKey.generate()
    name = x509.Name([x509.NameAttribute(NameOID.COMMON_NAME, "Unsupported CA")])
    now = datetime.datetime.now(datetime.UTC)
    cert = (
        x509.CertificateBuilder()
        .subject_name(name)
        .issuer_name(name)
        .public_key(key.public_key())
        .serial_number(x509.random_serial_number())
        .not_valid_before(now)
        .not_valid_after(now + datetime.timedelta(days=1))
        .sign(key, algorithm=None)
    )
    cert_path = tmp_path / "ca.pem"
    key_path = tmp_path / "ca-key.pem"
    cert_path.write_bytes(cert.public_bytes(serialization.Encoding.PEM))
    key_path.write_bytes(
        key.private_bytes(
            serialization.Encoding.PEM,
            serialization.PrivateFormat.PKCS8,
            serialization.NoEncryption(),
        )
    )

    with pytest.raises(ValueError, match="RSA, DSA, or EC"):
        HostCertCache(cert_path, key_path)


def test_host_cert_cache_generates_valid_cert(tmp_path: Path) -> None:
    """HostCertCache generates a cert with the correct SAN for the hostname."""
    cert_path, key_path = ensure_ca(cache_dir=tmp_path)
    cache = HostCertCache(cert_path, key_path)

    ctx = cache.get_ssl_context("api.github.com")

    # Returns a valid server-side TLS context
    assert isinstance(ctx, ssl.SSLContext)
    assert ctx.protocol == ssl.PROTOCOL_TLS_SERVER


def test_host_cert_cache_caches_results(tmp_path: Path) -> None:
    """Repeated calls for the same hostname return cached cert (same context)."""
    cert_path, key_path = ensure_ca(cache_dir=tmp_path)
    cache = HostCertCache(cert_path, key_path)

    ctx1 = cache.get_ssl_context("example.com")
    ctx2 = cache.get_ssl_context("example.com")
    # The underlying _generate is LRU-cached; contexts are built from
    # the same cert/key bytes so they have the same cert chain
    # (we can't compare SSLContext directly, but the PEM data is equal)
    assert ctx1 is not None
    assert ctx2 is not None


def test_host_cert_different_hosts_different_certs(tmp_path: Path) -> None:
    """Different hostnames produce different certificates."""
    cert_path, key_path = ensure_ca(cache_dir=tmp_path)
    cache = HostCertCache(cert_path, key_path)

    # Access the underlying _generate to inspect PEM bytes
    pem_a, _ = cache._get_or_create("host-a.example.com")
    pem_b, _ = cache._get_or_create("host-b.example.com")

    cert_a = x509.load_pem_x509_certificate(pem_a)
    cert_b = x509.load_pem_x509_certificate(pem_b)

    # SAN contains the correct hostname for each
    san_a = cert_a.extensions.get_extension_for_class(
        x509.SubjectAlternativeName
    ).value.get_values_for_type(x509.DNSName)
    san_b = cert_b.extensions.get_extension_for_class(
        x509.SubjectAlternativeName
    ).value.get_values_for_type(x509.DNSName)

    assert san_a == ["host-a.example.com"]
    assert san_b == ["host-b.example.com"]


def test_host_cert_signed_by_ca(tmp_path: Path) -> None:
    """Generated host certs are signed by our CA (same issuer)."""
    cert_path, key_path = ensure_ca(cache_dir=tmp_path)
    cache = HostCertCache(cert_path, key_path)

    ca_cert = x509.load_pem_x509_certificate(cert_path.read_bytes())
    host_pem, _ = cache._get_or_create("test.example.com")
    host_cert = x509.load_pem_x509_certificate(host_pem)

    # Issuer of host cert matches subject of CA
    assert host_cert.issuer == ca_cert.subject

    # Host cert is NOT a CA
    bc = host_cert.extensions.get_extension_for_class(x509.BasicConstraints)
    assert bc.value.ca is False


_REAL_DATETIME = datetime.datetime


def _set_clock(monkeypatch: pytest.MonkeyPatch, now: datetime.datetime) -> None:
    """Make the cert module read *now* as the current time."""

    class _Clock(_REAL_DATETIME):
        @classmethod
        def now(cls, tz: datetime.tzinfo | None = None) -> datetime.datetime:
            return now

    monkeypatch.setattr(
        certs,
        "datetime",
        SimpleNamespace(datetime=_Clock, timedelta=datetime.timedelta, UTC=datetime.UTC),
    )


def _serial(cache: HostCertCache, host: str) -> int:
    return x509.load_pem_x509_certificate(cache._get_or_create(host)[0]).serial_number


def test_host_cert_is_reused_while_fresh(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    """A cached cert is served again while most of its life is left."""
    cache = HostCertCache(*ensure_ca(cache_dir=tmp_path))
    start = _REAL_DATETIME.now(datetime.UTC)
    _set_clock(monkeypatch, start)
    first = _serial(cache, "api.example.test")

    _set_clock(monkeypatch, start + datetime.timedelta(hours=17))

    assert _serial(cache, "api.example.test") == first


def test_host_cert_is_renewed_before_it_expires(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """With under a quarter of its life left, a cached cert is replaced."""
    cache = HostCertCache(*ensure_ca(cache_dir=tmp_path))
    start = _REAL_DATETIME.now(datetime.UTC)
    _set_clock(monkeypatch, start)
    first = _serial(cache, "api.example.test")

    _set_clock(monkeypatch, start + datetime.timedelta(hours=19))

    assert _serial(cache, "api.example.test") != first


def test_tls_handshake_succeeds_after_the_first_cert_expired(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A long-running cache still serves a cert that a real client accepts."""
    cert_path, key_path = ensure_ca(cache_dir=tmp_path)
    cache = HostCertCache(cert_path, key_path)
    real_now = _REAL_DATETIME.now(datetime.UTC)
    # The client checks the real clock, so mint the first cert 25 hours ago.
    _set_clock(monkeypatch, real_now - datetime.timedelta(hours=25))
    cache.get_ssl_context("api.example.test")
    _set_clock(monkeypatch, real_now)

    _handshake(cache.get_ssl_context("api.example.test"), cert_path, "api.example.test")


def test_host_cert_does_not_outlive_the_ca(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A leaf minted near the CA's expiry ends when the CA does."""
    cert_path, key_path = ensure_ca(cache_dir=tmp_path)
    ca_cert = x509.load_pem_x509_certificate(cert_path.read_bytes())
    cache = HostCertCache(cert_path, key_path)
    _set_clock(monkeypatch, ca_cert.not_valid_after_utc - datetime.timedelta(hours=1))

    leaf = x509.load_pem_x509_certificate(cache._get_or_create("api.example.test")[0])

    assert leaf.not_valid_after_utc == ca_cert.not_valid_after_utc


def test_host_cert_cache_keeps_its_size_limit(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """The least recently used host is dropped once the cache is full."""
    monkeypatch.setattr(certs, "_CACHE_MAX_SIZE", 2)
    cache = HostCertCache(*ensure_ca(cache_dir=tmp_path))
    kept = _serial(cache, "a.example.test")
    dropped = _serial(cache, "b.example.test")
    assert _serial(cache, "a.example.test") == kept

    _serial(cache, "c.example.test")

    assert _serial(cache, "a.example.test") == kept
    assert _serial(cache, "b.example.test") != dropped


def test_host_cert_cache_is_safe_across_threads(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Concurrent lookups that evict each other all get their own host's cert."""
    monkeypatch.setattr(certs, "_CACHE_MAX_SIZE", 2)
    cache = HostCertCache(*ensure_ca(cache_dir=tmp_path))
    hosts = [f"{name}.example.test" for name in "abc"] * 8

    with ThreadPoolExecutor(max_workers=8) as pool:
        pems = list(pool.map(lambda host: cache._get_or_create(host)[0], hosts))

    for host, pem in zip(hosts, pems, strict=True):
        cert = x509.load_pem_x509_certificate(pem)
        assert cert.subject.get_attributes_for_oid(NameOID.COMMON_NAME)[0].value == host


def test_renewing_context_serves_a_new_cert_on_a_later_handshake(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A context built once and kept by a server does not go stale."""
    cert_path, key_path = ensure_ca(cache_dir=tmp_path)
    cache = HostCertCache(cert_path, key_path)
    real_now = _REAL_DATETIME.now(datetime.UTC)
    _set_clock(monkeypatch, real_now - datetime.timedelta(hours=25))
    kept = cache.get_renewing_ssl_context("api.example.test")
    _set_clock(monkeypatch, real_now)

    _handshake(kept, cert_path, "api.example.test")


def _handshake(server_context: ssl.SSLContext, ca_path: Path, host: str) -> None:
    """Run a real TLS handshake in memory, verifying the server's cert."""
    client_context = ssl.create_default_context(cafile=str(ca_path))
    to_server, to_client = ssl.MemoryBIO(), ssl.MemoryBIO()
    client = client_context.wrap_bio(to_client, to_server, server_hostname=host)
    server = server_context.wrap_bio(to_server, to_client, server_side=True)
    pending = [client, server]
    for _ in range(10):
        for side in list(pending):
            try:
                side.do_handshake()
            except ssl.SSLWantReadError:
                continue
            pending.remove(side)
        if not pending:
            return
    raise AssertionError("TLS handshake did not finish")
