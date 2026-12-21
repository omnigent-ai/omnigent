"""Shared ephemeral EC P-256 PKI helpers for mTLS egress tests."""

from __future__ import annotations

import datetime
from pathlib import Path
from typing import Any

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
