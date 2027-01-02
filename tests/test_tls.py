"""Tests for :mod:`omnigent.util.tls` client-TLS trust resolution."""

from __future__ import annotations

import datetime
import ssl
from pathlib import Path

import certifi
import pytest
from cryptography import x509
from cryptography.hazmat.primitives import hashes, serialization
from cryptography.hazmat.primitives.asymmetric import ec
from cryptography.x509.oid import NameOID

import omnigent.util.tls as tls_module
from omnigent.inner.egress.certs import HostCertCache
from omnigent.util.tls import client_ssl_context, resolve_ca_file


def _verify_paths(cafile: str | None, openssl_cafile: str | None) -> ssl.DefaultVerifyPaths:
    """Build a :class:`ssl.DefaultVerifyPaths` with the two fields we read."""
    return ssl.DefaultVerifyPaths(
        cafile=cafile,
        capath=None,
        openssl_cafile_env="SSL_CERT_FILE",
        openssl_cafile=openssl_cafile,
        openssl_capath_env="SSL_CERT_DIR",
        openssl_capath=None,
    )


@pytest.fixture(autouse=True)
def _reset_context_cache() -> None:
    """Reset the module-level cached context around each test."""
    tls_module._client_ssl_context = None
    yield
    tls_module._client_ssl_context = None


def test_resolve_ca_file_prefers_os_bundle(monkeypatch: pytest.MonkeyPatch, tmp_path) -> None:
    """A present, non-empty OS bundle (e.g. SSL_CERT_FILE) wins over certifi."""
    bundle = tmp_path / "os-ca.pem"
    bundle.write_text("-----dummy non-empty-----\n")
    monkeypatch.setattr(
        ssl, "get_default_verify_paths", lambda: _verify_paths(str(bundle), str(bundle))
    )
    assert resolve_ca_file() == str(bundle)


def test_resolve_ca_file_falls_back_to_certifi_when_unset(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """The uv / python-build-standalone case: no OS cert path -> certifi."""
    monkeypatch.setattr(ssl, "get_default_verify_paths", lambda: _verify_paths(None, None))
    assert resolve_ca_file() == certifi.where()


def test_resolve_ca_file_skips_empty_os_bundle(monkeypatch: pytest.MonkeyPatch, tmp_path) -> None:
    """A zero-byte OS bundle is ignored in favor of certifi."""
    empty = tmp_path / "empty.pem"
    empty.write_text("")
    monkeypatch.setattr(
        ssl, "get_default_verify_paths", lambda: _verify_paths(str(empty), str(empty))
    )
    assert resolve_ca_file() == certifi.where()


def test_client_ssl_context_loads_certs_and_verifies(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """With no OS default path, the context still loads roots and verifies.

    This is the regression: a bare ``ssl.create_default_context()`` would load
    zero certs on the affected interpreters, so handshake verification failed.
    """
    monkeypatch.setattr(ssl, "get_default_verify_paths", lambda: _verify_paths(None, None))
    ctx = client_ssl_context()
    assert isinstance(ctx, ssl.SSLContext)
    assert ctx.verify_mode == ssl.CERT_REQUIRED
    assert ctx.check_hostname is True
    assert len(ctx.get_ca_certs()) > 0


def test_client_ssl_context_is_cached(monkeypatch: pytest.MonkeyPatch) -> None:
    """The context is built once and reused across reconnect attempts."""
    monkeypatch.setattr(ssl, "get_default_verify_paths", lambda: _verify_paths(None, None))
    assert client_ssl_context() is client_ssl_context()


def _write_ca_without_key_usage(directory: Path) -> tuple[Path, Path]:
    """Write a self-signed CA lacking Key Usage, as some TLS-inspection proxies issue."""
    now = datetime.datetime.now(datetime.UTC)
    key = ec.generate_private_key(ec.SECP256R1())
    name = x509.Name([x509.NameAttribute(NameOID.COMMON_NAME, "Example TLS Inspection CA")])
    cert = (
        x509.CertificateBuilder()
        .subject_name(name)
        .issuer_name(name)
        .public_key(key.public_key())
        .serial_number(x509.random_serial_number())
        .not_valid_before(now - datetime.timedelta(hours=1))
        .not_valid_after(now + datetime.timedelta(days=1))
        .add_extension(x509.BasicConstraints(ca=True, path_length=None), critical=True)
        .add_extension(x509.SubjectKeyIdentifier.from_public_key(key.public_key()), critical=False)
        .sign(key, hashes.SHA256())
    )
    cert_path = directory / "ca.pem"
    key_path = directory / "ca.key"
    cert_path.write_bytes(cert.public_bytes(serialization.Encoding.PEM))
    key_path.write_bytes(
        key.private_bytes(
            serialization.Encoding.PEM,
            serialization.PrivateFormat.PKCS8,
            serialization.NoEncryption(),
        )
    )
    return cert_path, key_path


def _handshake(client_context: ssl.SSLContext, server_context: ssl.SSLContext) -> None:
    """Complete an in-memory TLS handshake to ``localhost``, raising on verification failure."""
    client_incoming, client_outgoing = ssl.MemoryBIO(), ssl.MemoryBIO()
    server_incoming, server_outgoing = ssl.MemoryBIO(), ssl.MemoryBIO()
    client = client_context.wrap_bio(client_incoming, client_outgoing, server_hostname="localhost")
    server = server_context.wrap_bio(server_incoming, server_outgoing, server_side=True)
    finished = {client: False, server: False}
    for _ in range(10):
        for endpoint in (client, server):
            if not finished[endpoint]:
                try:
                    endpoint.do_handshake()
                    finished[endpoint] = True
                except ssl.SSLWantReadError:
                    pass
        server_incoming.write(client_outgoing.read())
        client_incoming.write(server_outgoing.read())
        if all(finished.values()):
            return
    raise AssertionError("TLS handshake did not complete")


@pytest.fixture
def python_313_default_verify_flags(monkeypatch: pytest.MonkeyPatch) -> None:
    """Add the strict verify flags Python 3.13+ sets in ``ssl.create_default_context``."""
    create_default_context = ssl.create_default_context

    def python_313_default_context(*args, **kwargs) -> ssl.SSLContext:
        context = create_default_context(*args, **kwargs)
        context.verify_flags |= ssl.VERIFY_X509_STRICT | ssl.VERIFY_X509_PARTIAL_CHAIN
        return context

    monkeypatch.setattr(ssl, "create_default_context", python_313_default_context)


@pytest.mark.usefixtures("python_313_default_verify_flags")
def test_client_ssl_context_trusts_ca_without_key_usage_under_strict_defaults(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    """A CA trusted through SSL_CERT_FILE still verifies when Python 3.13+ enables strict X.509."""
    ca_cert, ca_key = _write_ca_without_key_usage(tmp_path)
    server_context = HostCertCache(ca_cert, ca_key).get_ssl_context("localhost")
    with pytest.raises(ssl.SSLCertVerificationError) as strict_rejection:
        _handshake(ssl.create_default_context(cafile=str(ca_cert)), server_context)
    # OpenSSL X509_V_ERR_CA_CERT_MISSING_KEY_USAGE.
    assert strict_rejection.value.verify_code == 92
    monkeypatch.setattr(
        ssl, "get_default_verify_paths", lambda: _verify_paths(str(ca_cert), str(ca_cert))
    )
    context = client_ssl_context()

    assert context.verify_mode == ssl.CERT_REQUIRED
    assert context.check_hostname is True
    _handshake(context, server_context)
    strict_defaults = ssl.create_default_context().verify_flags
    assert strict_defaults & ssl.VERIFY_X509_PARTIAL_CHAIN
    assert context.verify_flags == strict_defaults & ~ssl.VERIFY_X509_STRICT


@pytest.mark.usefixtures("python_313_default_verify_flags")
# OpenSSL X509_V_ERR_UNABLE_TO_GET_ISSUER_CERT_LOCALLY (20) and X509_V_ERR_HOSTNAME_MISMATCH (62).
@pytest.mark.parametrize(
    ("server_ca_trusted", "certificate_hostname", "verify_code"),
    [
        pytest.param(False, "localhost", 20, id="untrusted-ca"),
        pytest.param(True, "other.example.com", 62, id="hostname-mismatch"),
    ],
)
def test_client_ssl_context_without_strict_checks_still_rejects_bad_certificates(
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
    server_ca_trusted: bool,
    certificate_hostname: str,
    verify_code: int,
) -> None:
    """Relaxing strict X.509 checks keeps chain and hostname verification."""
    trusted_cert, trusted_key = _write_ca_without_key_usage(tmp_path)
    server_ca = (trusted_cert, trusted_key)
    if not server_ca_trusted:
        (tmp_path / "untrusted").mkdir()
        server_ca = _write_ca_without_key_usage(tmp_path / "untrusted")
    monkeypatch.setattr(
        ssl,
        "get_default_verify_paths",
        lambda: _verify_paths(str(trusted_cert), str(trusted_cert)),
    )

    with pytest.raises(ssl.SSLCertVerificationError) as rejected:
        _handshake(
            client_ssl_context(), HostCertCache(*server_ca).get_ssl_context(certificate_hostname)
        )
    assert rejected.value.verify_code == verify_code
