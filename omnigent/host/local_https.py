"""Local HTTPS for the managed loopback server: certificates and trust.

``omnigent start --https`` serves the web UI over HTTPS so browsers negotiate
HTTP/2 and multiplex every request on one connection, instead of queueing
behind HTTP/1.1's six-connection-per-origin cap. This module owns the local
certificate authority, the loopback server certificate it signs, and adding
or removing that authority from the user's trust store.

The authority is name-constrained to ``localhost`` and the loopback address
ranges, so even a leaked key cannot vouch for any other site.
"""

from __future__ import annotations

import contextlib
import datetime
import getpass
import hashlib
import ipaddress
import os
import shutil
import socket
import subprocess
import sys
from dataclasses import dataclass
from pathlib import Path

import click

#: Environment opinion on whether the managed local server serves HTTPS
#: (``"1"`` on, ``"0"`` off). Unset means "keep whatever is running".
LOCAL_HTTPS_ENV_VAR = "OMNIGENT_LOCAL_HTTPS"

#: Preferred HTTPS port for the managed local server, next to the plain 6767.
DEFAULT_LOCAL_HTTPS_PORT = 6768

_LOOPBACK_DNS_NAMES = ("localhost",)
_LOOPBACK_IP_ADDRESSES = ("127.0.0.1", "::1")
_CA_VALIDITY = datetime.timedelta(days=3650)
# Apple platforms reject TLS server certificates valid for more than 825 days.
_LEAF_VALIDITY = datetime.timedelta(days=365)
_LEAF_RENEW_BEFORE = datetime.timedelta(days=30)
# X.509 caps a common name at 64 characters; the CA name stays within it in bytes.
_COMMON_NAME_MAX_BYTES = 64

_CA_CERT_NAME = "ca.pem"
_CA_KEY_NAME = "ca-key.pem"
_LEAF_CERT_NAME = "localhost.pem"
_LEAF_KEY_NAME = "localhost-key.pem"
_TRUST_MARKER_NAME = "trusted"
# Replaced authorities that were trusted, kept until the trust store drops them.
_RETIRED_DIR_NAME = "retired"


@dataclass(frozen=True)
class LocalCertificate:
    """Files the HTTPS listener and trust commands use.

    :param ca_cert_path: PEM authority certificate, e.g. ``~/.omnigent/tls/ca.pem``.
    :param cert_path: PEM loopback server certificate signed by the authority.
    :param key_path: PEM private key for *cert_path* (mode ``0600``).
    """

    ca_cert_path: Path
    cert_path: Path
    key_path: Path


def tls_dir() -> Path:
    """Return the directory holding the local authority and server certificate.

    :returns: ``<data-dir>/tls``, e.g. ``~/.omnigent/tls``.
    """
    from omnigent.host.local_server import _local_data_dir

    return _local_data_dir() / "tls"


def parse_https_opinion(raw: str | None) -> bool | None:
    """Interpret :data:`LOCAL_HTTPS_ENV_VAR`.

    :param raw: The variable's value, e.g. ``"1"``, or ``None`` when unset.
    :returns: ``True``/``False`` for an explicit opinion, ``None`` when unset or blank.
    :raises click.ClickException: For a value that is neither truthy nor falsy.
    """
    if raw is None or not raw.strip():
        return None
    value = raw.strip().lower()
    if value in ("1", "true", "yes", "on"):
        return True
    if value in ("0", "false", "no", "off"):
        return False
    raise click.ClickException(f"{LOCAL_HTTPS_ENV_VAR} must be 1 or 0, got {raw!r}.")


def https_opinion_from_env() -> bool | None:
    """Return this invocation's HTTPS opinion from :data:`LOCAL_HTTPS_ENV_VAR`."""
    return parse_https_opinion(os.environ.get(LOCAL_HTTPS_ENV_VAR))


def https_url(port: int) -> str:
    """Return the browser origin for the local HTTPS listener on *port*."""
    return f"https://127.0.0.1:{port}"


def ensure_local_certificate(directory: Path | None = None) -> LocalCertificate:
    """Create the local authority and loopback certificate when needed.

    The authority is created once and replaced when its files are missing or
    unreadable, or when it would expire before a new server certificate. A
    replaced authority that was trusted is kept under ``retired/`` so
    :func:`untrust_local_authority` can still remove it. The server
    certificate is reissued when it is missing, expires within 30 days, does
    not match its key, or was not signed by the current authority. Concurrent
    callers serialize on a lock file.

    :param directory: Certificate directory; defaults to :func:`tls_dir`.
    :returns: The certificate paths.
    :raises click.ClickException: If the files cannot be read or written.
    """
    directory = directory if directory is not None else tls_dir()
    try:
        return _ensure_local_certificate(directory)
    except OSError as exc:
        raise click.ClickException(
            f"Could not prepare the local HTTPS certificate in {directory}: {exc}"
        ) from exc


def _ensure_local_certificate(directory: Path) -> LocalCertificate:
    from filelock import FileLock

    directory.mkdir(parents=True, exist_ok=True)
    with contextlib.suppress(OSError):
        directory.chmod(0o700)
    files = LocalCertificate(
        ca_cert_path=directory / _CA_CERT_NAME,
        cert_path=directory / _LEAF_CERT_NAME,
        key_path=directory / _LEAF_KEY_NAME,
    )
    with FileLock(str(directory / ".lock")):
        ca_key_path = directory / _CA_KEY_NAME
        if not _authority_is_current(files.ca_cert_path, ca_key_path):
            _retire_trusted_authority(directory)
            _write_authority(files.ca_cert_path, ca_key_path)
            # A new authority invalidates any recorded trust and the old leaf.
            with contextlib.suppress(OSError):
                (directory / _TRUST_MARKER_NAME).unlink()
            with contextlib.suppress(OSError):
                files.cert_path.unlink()
        if not _leaf_is_current(files.cert_path, files.key_path, files.ca_cert_path):
            _write_leaf(files.cert_path, files.key_path, files.ca_cert_path, ca_key_path)
    return files


def leaf_fingerprint(directory: Path | None = None) -> str:
    """Return the SHA-256 of the loopback server certificate file.

    :param directory: Certificate directory; defaults to :func:`tls_dir`.
    :returns: Lowercase hex digest, or ``""`` when the certificate is missing.
    """
    directory = directory if directory is not None else tls_dir()
    try:
        return hashlib.sha256((directory / _LEAF_CERT_NAME).read_bytes()).hexdigest()
    except OSError:
        return ""


def _now() -> datetime.datetime:
    return datetime.datetime.now(datetime.UTC)


def _authority_is_current(cert_path: Path, key_path: Path) -> bool:
    from cryptography import x509

    if not _certificate_matches_key(cert_path, key_path):
        return False
    authority = x509.load_pem_x509_certificate(cert_path.read_bytes())
    # A server certificate must not outlive the authority that signed it.
    return authority.not_valid_after_utc - _now() > _LEAF_VALIDITY


def _retire_trusted_authority(directory: Path) -> None:
    """Keep the outgoing authority's certificate when the trust store holds it."""
    if not authority_marked_trusted(directory):
        return
    from omnigent.host.local_server import _atomic_write

    ca_cert_path = directory / _CA_CERT_NAME
    retired = directory / _RETIRED_DIR_NAME
    retired.mkdir(exist_ok=True)
    sha256 = authority_info(ca_cert_path).sha256
    _atomic_write(retired / f"{sha256}.pem", ca_cert_path.read_text())


def _authority_common_name(key_id: str) -> str:
    """Name the authority by owner and key, within the common-name length limit.

    :param key_id: Short hex digest of the authority's public key, e.g. ``"1a2b3c4d"``.
    :returns: E.g. ``"Omnigent local CA 1a2b3c4d (alice@laptop)"``.
    """
    try:
        user = getpass.getuser()
    except (KeyError, OSError):
        user = "user"
    prefix = f"Omnigent local CA {key_id} ("
    budget = _COMMON_NAME_MAX_BYTES - len(prefix.encode()) - len(")")
    owner = f"{user}@{socket.gethostname()}".encode()[:budget].decode("utf-8", "ignore")
    return f"{prefix}{owner})"


def _write_authority(cert_path: Path, key_path: Path) -> None:
    from cryptography import x509
    from cryptography.hazmat.primitives import hashes
    from cryptography.hazmat.primitives.asymmetric import ec
    from cryptography.x509.oid import NameOID

    key = ec.generate_private_key(ec.SECP256R1())
    public_key = key.public_key()
    key_id = x509.SubjectKeyIdentifier.from_public_key(public_key).digest.hex()[:8]
    name = x509.Name(
        [
            x509.NameAttribute(NameOID.ORGANIZATION_NAME, "Omnigent local development"),
            x509.NameAttribute(NameOID.COMMON_NAME, _authority_common_name(key_id)),
        ]
    )
    now = _now()
    certificate = (
        x509.CertificateBuilder()
        .subject_name(name)
        .issuer_name(name)
        .public_key(public_key)
        .serial_number(x509.random_serial_number())
        .not_valid_before(now - datetime.timedelta(minutes=5))
        .not_valid_after(now + _CA_VALIDITY)
        .add_extension(x509.BasicConstraints(ca=True, path_length=0), critical=True)
        .add_extension(
            x509.KeyUsage(
                digital_signature=False,
                content_commitment=False,
                key_encipherment=False,
                data_encipherment=False,
                key_agreement=False,
                key_cert_sign=True,
                crl_sign=True,
                encipher_only=False,
                decipher_only=False,
            ),
            critical=True,
        )
        .add_extension(
            x509.NameConstraints(
                permitted_subtrees=[
                    *(x509.DNSName(name) for name in _LOOPBACK_DNS_NAMES),
                    x509.IPAddress(ipaddress.ip_network("127.0.0.0/8")),
                    x509.IPAddress(ipaddress.ip_network("::1/128")),
                ],
                excluded_subtrees=None,
            ),
            critical=True,
        )
        .add_extension(x509.SubjectKeyIdentifier.from_public_key(public_key), critical=False)
        .sign(key, hashes.SHA256())
    )
    _write_private_key(key_path, key)
    _write_certificate(cert_path, certificate)


def _write_leaf(cert_path: Path, key_path: Path, ca_cert_path: Path, ca_key_path: Path) -> None:
    from cryptography import x509
    from cryptography.hazmat.primitives import hashes, serialization
    from cryptography.hazmat.primitives.asymmetric import ec
    from cryptography.x509.oid import ExtendedKeyUsageOID, NameOID

    authority = x509.load_pem_x509_certificate(ca_cert_path.read_bytes())
    authority_key = serialization.load_pem_private_key(ca_key_path.read_bytes(), password=None)
    if not isinstance(authority_key, ec.EllipticCurvePrivateKey):
        raise click.ClickException(f"Unexpected key type in {ca_key_path}.")
    key = ec.generate_private_key(ec.SECP256R1())
    now = _now()
    certificate = (
        x509.CertificateBuilder()
        .subject_name(x509.Name([x509.NameAttribute(NameOID.COMMON_NAME, "localhost")]))
        .issuer_name(authority.subject)
        .public_key(key.public_key())
        .serial_number(x509.random_serial_number())
        .not_valid_before(now - datetime.timedelta(minutes=5))
        .not_valid_after(now + _LEAF_VALIDITY)
        .add_extension(x509.BasicConstraints(ca=False, path_length=None), critical=True)
        .add_extension(
            x509.KeyUsage(
                digital_signature=True,
                content_commitment=False,
                key_encipherment=False,
                data_encipherment=False,
                key_agreement=False,
                key_cert_sign=False,
                crl_sign=False,
                encipher_only=False,
                decipher_only=False,
            ),
            critical=True,
        )
        .add_extension(x509.ExtendedKeyUsage([ExtendedKeyUsageOID.SERVER_AUTH]), critical=False)
        .add_extension(
            x509.SubjectAlternativeName(
                [
                    *(x509.DNSName(name) for name in _LOOPBACK_DNS_NAMES),
                    *(
                        x509.IPAddress(ipaddress.ip_address(address))
                        for address in _LOOPBACK_IP_ADDRESSES
                    ),
                ]
            ),
            critical=False,
        )
        .add_extension(
            x509.AuthorityKeyIdentifier.from_issuer_public_key(authority_key.public_key()),
            critical=False,
        )
        .sign(authority_key, hashes.SHA256())
    )
    _write_private_key(key_path, key)
    _write_certificate(cert_path, certificate)


def _certificate_matches_key(cert_path: Path, key_path: Path) -> bool:
    """Whether *cert_path* loads and certifies the EC private key at *key_path*."""
    from cryptography import x509
    from cryptography.hazmat.primitives import serialization
    from cryptography.hazmat.primitives.asymmetric import ec

    try:
        certificate = x509.load_pem_x509_certificate(cert_path.read_bytes())
        key = serialization.load_pem_private_key(key_path.read_bytes(), password=None)
    except (OSError, ValueError, TypeError):
        return False
    if not isinstance(key, ec.EllipticCurvePrivateKey):
        return False
    encoding = serialization.Encoding.DER
    public_format = serialization.PublicFormat.SubjectPublicKeyInfo
    return certificate.public_key().public_bytes(encoding, public_format) == (
        key.public_key().public_bytes(encoding, public_format)
    )


def _leaf_is_current(cert_path: Path, key_path: Path, ca_cert_path: Path) -> bool:
    from cryptography import x509
    from cryptography.exceptions import InvalidSignature

    # The key and certificate are written separately, so an interrupted
    # reissue can leave a new key beside the old certificate.
    if not _certificate_matches_key(cert_path, key_path):
        return False
    try:
        leaf = x509.load_pem_x509_certificate(cert_path.read_bytes())
        authority = x509.load_pem_x509_certificate(ca_cert_path.read_bytes())
        leaf.verify_directly_issued_by(authority)
    except (OSError, ValueError, TypeError, InvalidSignature):
        return False
    return leaf.not_valid_after_utc - _now() > _LEAF_RENEW_BEFORE


def _write_private_key(path: Path, key: object) -> None:
    from cryptography.hazmat.primitives import serialization
    from cryptography.hazmat.primitives.asymmetric import ec

    from omnigent.host.local_server import _atomic_write

    assert isinstance(key, ec.EllipticCurvePrivateKey)
    pem = key.private_bytes(
        serialization.Encoding.PEM,
        serialization.PrivateFormat.PKCS8,
        serialization.NoEncryption(),
    )
    # The atomic writer stages through mkstemp, so the file is created 0600.
    _atomic_write(path, pem.decode("ascii"))


def _write_certificate(path: Path, certificate: object) -> None:
    from cryptography import x509
    from cryptography.hazmat.primitives import serialization

    from omnigent.host.local_server import _atomic_write

    assert isinstance(certificate, x509.Certificate)
    _atomic_write(path, certificate.public_bytes(serialization.Encoding.PEM).decode("ascii"))


@dataclass(frozen=True)
class AuthorityInfo:
    """Identity of the local authority used to address it in trust stores.

    :param common_name: Certificate subject CN, also the NSS nickname.
    :param sha1: Uppercase SHA-1 fingerprint (macOS ``security -Z``).
    :param sha256: Lowercase SHA-256 fingerprint recorded in the trust marker.
    :param serial_hex: Serial number in hex (Windows ``certutil -delstore``).
    """

    common_name: str
    sha1: str
    sha256: str
    serial_hex: str


def authority_info(ca_cert_path: Path) -> AuthorityInfo:
    """Read the identifiers trust stores use for the authority at *ca_cert_path*."""
    from cryptography import x509
    from cryptography.hazmat.primitives import serialization
    from cryptography.x509.oid import NameOID

    certificate = x509.load_pem_x509_certificate(ca_cert_path.read_bytes())
    der = certificate.public_bytes(serialization.Encoding.DER)
    names = certificate.subject.get_attributes_for_oid(NameOID.COMMON_NAME)
    common_name = str(names[0].value) if names else "Omnigent local CA"
    return AuthorityInfo(
        common_name=common_name,
        sha1=hashlib.sha1(der, usedforsecurity=False).hexdigest().upper(),
        sha256=hashlib.sha256(der).hexdigest(),
        serial_hex=format(certificate.serial_number, "x"),
    )


def authority_marked_trusted(directory: Path | None = None) -> bool:
    """Whether ``omnigent https trust`` recorded trust for the current authority."""
    directory = directory if directory is not None else tls_dir()
    try:
        recorded = (directory / _TRUST_MARKER_NAME).read_text().strip()
        current = authority_info(directory / _CA_CERT_NAME).sha256
    except (OSError, ValueError):
        return False
    return recorded == current


def _nss_database() -> Path:
    return Path.home() / ".pki" / "nssdb"


def _login_keychain() -> Path:
    return Path.home() / "Library" / "Keychains" / "login.keychain-db"


def _require_tool(name: str, hint: str) -> str:
    path = shutil.which(name)
    if path is None:
        raise click.ClickException(f"`{name}` was not found. {hint}")
    return path


_NSS_HINT = (
    "Install the NSS tools (`libnss3-tools` on Debian/Ubuntu, `nss-tools` on Fedora) "
    "and run the command again."
)


def trust_commands(ca_cert_path: Path, info: AuthorityInfo, platform: str) -> list[list[str]]:
    """Commands that add the authority to the user trust store.

    :param ca_cert_path: Authority PEM path.
    :param info: Its identifiers from :func:`authority_info`.
    :param platform: ``sys.platform`` value, e.g. ``"darwin"``.
    :returns: argv lists to run in order.
    :raises click.ClickException: On an unsupported platform or a missing tool.
    """
    if platform == "darwin":
        return [
            [
                "security",
                "add-trusted-cert",
                "-r",
                "trustRoot",
                "-k",
                str(_login_keychain()),
                str(ca_cert_path),
            ]
        ]
    if platform == "win32":
        return [["certutil", "-user", "-addstore", "Root", str(ca_cert_path)]]
    if platform.startswith("linux"):
        certutil = _require_tool("certutil", _NSS_HINT)
        database = _nss_database()
        commands: list[list[str]] = []
        if not (database / "cert9.db").is_file():
            database.mkdir(parents=True, exist_ok=True)
            commands.append([certutil, "-d", f"sql:{database}", "-N", "--empty-password"])
        commands.append(
            [
                certutil,
                "-d",
                f"sql:{database}",
                "-A",
                "-t",
                "C,,",
                "-n",
                info.common_name,
                "-i",
                str(ca_cert_path),
            ]
        )
        return commands
    raise click.ClickException(
        f"Adding the certificate authority is not supported on {platform}; "
        f"trust {ca_cert_path} manually."
    )


def untrust_commands(info: AuthorityInfo, platform: str) -> list[list[str]]:
    """Commands that remove the authority from the user trust store.

    :param info: Authority identifiers from :func:`authority_info`.
    :param platform: ``sys.platform`` value, e.g. ``"linux"``.
    :returns: argv lists to run in order.
    :raises click.ClickException: On an unsupported platform or a missing tool.
    """
    if platform == "darwin":
        return [["security", "delete-certificate", "-Z", info.sha1, str(_login_keychain())]]
    if platform == "win32":
        return [["certutil", "-user", "-delstore", "Root", info.serial_hex]]
    if platform.startswith("linux"):
        certutil = _require_tool("certutil", _NSS_HINT)
        return [[certutil, "-d", f"sql:{_nss_database()}", "-D", "-n", info.common_name]]
    raise click.ClickException(
        f"Removing the certificate authority is not supported on {platform}."
    )


def _run(command: list[str]) -> subprocess.CompletedProcess[str]:
    """Run a trust-store command, turning launch failures and timeouts into CLI errors."""
    try:
        return subprocess.run(command, capture_output=True, text=True, check=False, timeout=120)
    except subprocess.TimeoutExpired as exc:
        raise click.ClickException(f"`{' '.join(command)}` timed out.") from exc
    except OSError as exc:
        raise click.ClickException(f"`{' '.join(command)}` could not run: {exc}") from exc


def _command_failure(command: list[str], result: subprocess.CompletedProcess[str]) -> str:
    detail = (result.stderr or result.stdout).strip()
    return f"`{' '.join(command)}` failed (exit {result.returncode}): {detail}"


def trust_local_authority(platform: str = sys.platform) -> LocalCertificate:
    """Create the authority if needed and add it to the user trust store.

    :param platform: ``sys.platform`` value; injectable for tests.
    :returns: The certificate paths.
    :raises click.ClickException: If a trust-store command fails.
    """
    files = ensure_local_certificate()
    info = authority_info(files.ca_cert_path)
    for command in trust_commands(files.ca_cert_path, info, platform):
        result = _run(command)
        if result.returncode != 0:
            raise click.ClickException(_command_failure(command, result))
    from omnigent.host.local_server import _atomic_write

    _atomic_write(files.ca_cert_path.parent / _TRUST_MARKER_NAME, f"{info.sha256}\n")
    # Best effort: a retired authority that cannot be removed now stays
    # recorded, and `omnigent https untrust` reports the failure.
    with contextlib.suppress(click.ClickException):
        _untrust_retired_authorities(files.ca_cert_path.parent, platform)
    return files


def _untrust(info: AuthorityInfo, platform: str) -> str | None:
    """Run the removal commands for *info*; describe the first failure, if any."""
    for command in untrust_commands(info, platform):
        result = _run(command)
        if result.returncode != 0:
            return _command_failure(command, result)
    return None


def _untrust_retired_authorities(directory: Path, platform: str) -> bool:
    """Remove every retired authority from the store, forgetting each one removed.

    :returns: Whether any retired authority was removed.
    :raises click.ClickException: If a retired authority cannot be removed.
    """
    retired = sorted((directory / _RETIRED_DIR_NAME).glob("*.pem"))
    for ca_cert_path in retired:
        failure = _untrust(authority_info(ca_cert_path), platform)
        if failure is not None:
            raise click.ClickException(failure)
        ca_cert_path.unlink()
    return bool(retired)


def untrust_local_authority(platform: str = sys.platform) -> bool:
    """Remove the authority from the user trust store.

    Authorities replaced after being trusted are removed too. A failed
    removal is reported as "not in the store" only when ``omnigent https
    trust`` never recorded trusting that authority; otherwise it raises and
    keeps the trust record, since the store may still trust it.

    :param platform: ``sys.platform`` value; injectable for tests.
    :returns: ``True`` when the store removed an authority, ``False`` when there
        was none or it was never trusted and the store did not hold it.
    :raises click.ClickException: If removing a trusted authority fails.
    """
    directory = tls_dir()
    removed = _untrust_retired_authorities(directory, platform)
    ca_cert_path = directory / _CA_CERT_NAME
    if not ca_cert_path.is_file():
        return removed
    marked_trusted = authority_marked_trusted(directory)
    failure = _untrust(authority_info(ca_cert_path), platform)
    if failure is not None:
        if not marked_trusted:
            return removed
        raise click.ClickException(failure)
    with contextlib.suppress(OSError):
        (directory / _TRUST_MARKER_NAME).unlink()
    return True
