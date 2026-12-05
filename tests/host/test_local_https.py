"""Tests for the local HTTPS certificate authority and trust-store commands."""

from __future__ import annotations

import datetime
import ipaddress
import os
import subprocess
from collections.abc import Callable
from pathlib import Path

import click
import pytest
from cryptography import x509
from cryptography.hazmat.primitives.asymmetric import ec
from cryptography.x509.oid import ExtendedKeyUsageOID

from omnigent.host import local_https


def _load(path: Path) -> x509.Certificate:
    return x509.load_pem_x509_certificate(path.read_bytes())


def test_certificate_covers_only_loopback_names(tmp_path: Path) -> None:
    files = local_https.ensure_local_certificate(tmp_path)

    authority = _load(files.ca_cert_path)
    constraints = authority.extensions.get_extension_for_class(x509.NameConstraints)
    assert constraints.critical
    assert set(constraints.value.permitted_subtrees or ()) == {
        x509.DNSName("localhost"),
        x509.IPAddress(ipaddress.ip_network("127.0.0.0/8")),
        x509.IPAddress(ipaddress.ip_network("::1/128")),
    }
    assert authority.extensions.get_extension_for_class(x509.BasicConstraints).value.ca

    leaf = _load(files.cert_path)
    leaf.verify_directly_issued_by(authority)
    names = leaf.extensions.get_extension_for_class(x509.SubjectAlternativeName).value
    assert names.get_values_for_type(x509.DNSName) == ["localhost"]
    assert names.get_values_for_type(x509.IPAddress) == [
        ipaddress.ip_address("127.0.0.1"),
        ipaddress.ip_address("::1"),
    ]
    usage = leaf.extensions.get_extension_for_class(x509.ExtendedKeyUsage).value
    assert list(usage) == [ExtendedKeyUsageOID.SERVER_AUTH]
    # Apple platforms reject server certificates valid longer than 825 days.
    assert leaf.not_valid_after_utc - leaf.not_valid_before_utc < datetime.timedelta(days=825)

    if os.name == "posix":
        for key in (files.key_path, tmp_path / "ca-key.pem"):
            assert key.stat().st_mode & 0o077 == 0


@pytest.mark.parametrize("user", ["u" * 40, "\u00fc" * 40])
def test_authority_name_fits_long_owner_names(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, user: str
) -> None:
    monkeypatch.setattr(local_https.getpass, "getuser", lambda: user)
    monkeypatch.setattr(local_https.socket, "gethostname", lambda: "h" * 60 + ".example.com")

    files = local_https.ensure_local_certificate(tmp_path)

    name = local_https.authority_info(files.ca_cert_path).common_name
    assert len(name.encode()) <= 64
    assert name.startswith("Omnigent local CA ")


def test_certificate_is_reused_until_close_to_expiry(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    files = local_https.ensure_local_certificate(tmp_path)
    first_leaf = files.cert_path.read_bytes()
    first_authority = files.ca_cert_path.read_bytes()

    assert local_https.ensure_local_certificate(tmp_path).cert_path.read_bytes() == first_leaf

    real_now = local_https._now()
    monkeypatch.setattr(local_https, "_now", lambda: real_now + datetime.timedelta(days=340))
    local_https.ensure_local_certificate(tmp_path)

    assert files.cert_path.read_bytes() != first_leaf
    # Renewing the server certificate keeps the trusted authority.
    assert files.ca_cert_path.read_bytes() == first_authority


def _lose_key(directory: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    (directory / "ca-key.pem").unlink()


def _corrupt_key(directory: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    (directory / "ca-key.pem").write_text("truncated")


def _lose_authority(directory: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    (directory / "ca.pem").unlink()


def _corrupt_authority(directory: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    (directory / "ca.pem").write_text("truncated")


def _near_authority_expiry(directory: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    real_now = local_https._now()
    monkeypatch.setattr(local_https, "_now", lambda: real_now + datetime.timedelta(days=3300))


def _trusted_authority(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(local_https, "tls_dir", lambda: tmp_path)
    monkeypatch.setattr(
        local_https, "_run", lambda command: subprocess.CompletedProcess(command, 0, "", "")
    )
    local_https.trust_local_authority(platform="win32")


@pytest.mark.parametrize(
    "damage",
    [_lose_key, _corrupt_key, _lose_authority, _corrupt_authority, _near_authority_expiry],
)
def test_replaced_authority_reissues_leaf_and_keeps_its_trust_record(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    damage: Callable[[Path, pytest.MonkeyPatch], None],
) -> None:
    """A new authority invalidates the old leaf and is not itself trusted, but
    the old authority's copy is kept so untrust can still remove it."""
    _trusted_authority(tmp_path, monkeypatch)
    files = local_https.ensure_local_certificate(tmp_path)
    old = local_https.authority_info(files.ca_cert_path)
    assert local_https.authority_marked_trusted(tmp_path)

    damage(tmp_path, monkeypatch)
    local_https.ensure_local_certificate(tmp_path)

    authority = _load(files.ca_cert_path)
    assert local_https.authority_info(files.ca_cert_path).sha256 != old.sha256
    leaf = _load(files.cert_path)
    leaf.verify_directly_issued_by(authority)
    assert leaf.not_valid_after_utc < authority.not_valid_after_utc
    assert not local_https.authority_marked_trusted(tmp_path)
    kept = tmp_path / "trusted-authorities" / f"{old.sha256}.pem"
    assert local_https.authority_info(kept) == old


def test_untrusted_authority_is_replaced_without_a_trust_record(tmp_path: Path) -> None:
    local_https.ensure_local_certificate(tmp_path)
    (tmp_path / "ca-key.pem").unlink()

    local_https.ensure_local_certificate(tmp_path)

    assert not (tmp_path / "trusted-authorities").exists()


def test_leaf_is_reissued_when_its_key_does_not_match(tmp_path: Path) -> None:
    files = local_https.ensure_local_certificate(tmp_path)
    first_leaf = files.cert_path.read_bytes()
    authority = files.ca_cert_path.read_bytes()
    # An interrupted reissue: the new key was written but not its certificate.
    local_https._write_private_key(files.key_path, ec.generate_private_key(ec.SECP256R1()))

    local_https.ensure_local_certificate(tmp_path)

    assert files.cert_path.read_bytes() != first_leaf
    assert local_https._certificate_matches_key(files.cert_path, files.key_path)
    assert files.ca_cert_path.read_bytes() == authority


def _info() -> local_https.AuthorityInfo:
    return local_https.AuthorityInfo(
        common_name="Omnigent local CA (user@example)",
        sha1="AB12",
        sha256="ab12",
        serial_hex="1f",
    )


def test_trust_commands_per_platform(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(Path, "home", classmethod(lambda _cls: tmp_path))
    monkeypatch.setattr(local_https.shutil, "which", lambda name: f"/usr/bin/{name}")
    ca = tmp_path / "ca.pem"

    assert local_https.trust_commands(ca, _info(), "darwin") == [
        [
            "security",
            "add-trusted-cert",
            "-r",
            "trustRoot",
            "-k",
            str(tmp_path / "Library/Keychains/login.keychain-db"),
            str(ca),
        ]
    ]
    assert local_https.untrust_commands(_info(), "darwin") == [
        [
            "security",
            "delete-certificate",
            "-Z",
            "AB12",
            str(tmp_path / "Library/Keychains/login.keychain-db"),
        ]
    ]
    assert local_https.trust_commands(ca, _info(), "win32") == [
        ["certutil", "-user", "-addstore", "Root", str(ca)]
    ]
    assert local_https.untrust_commands(_info(), "win32") == [
        ["certutil", "-user", "-delstore", "Root", "1f"]
    ]

    database = f"sql:{tmp_path / '.pki/nssdb'}"
    add = [
        "/usr/bin/certutil",
        "-d",
        database,
        "-A",
        "-t",
        "C,,",
        "-n",
        "Omnigent local CA (user@example)",
        "-i",
        str(ca),
    ]
    # A missing NSS database is created first.
    assert local_https.trust_commands(ca, _info(), "linux") == [
        ["/usr/bin/certutil", "-d", database, "-N", "--empty-password"],
        add,
    ]
    (tmp_path / ".pki/nssdb/cert9.db").touch()
    assert local_https.trust_commands(ca, _info(), "linux") == [add]
    assert local_https.untrust_commands(_info(), "linux") == [
        ["/usr/bin/certutil", "-d", database, "-D", "-n", "Omnigent local CA (user@example)"]
    ]


def test_linux_trust_names_the_missing_nss_tools(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(local_https.shutil, "which", lambda name: None)
    with pytest.raises(click.ClickException, match="libnss3-tools"):
        local_https.trust_commands(Path("ca.pem"), _info(), "linux")


def test_trust_records_the_trusted_authority(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(local_https, "tls_dir", lambda: tmp_path)
    ran: list[list[str]] = []

    def _run(command: list[str]) -> subprocess.CompletedProcess[str]:
        ran.append(command)
        return subprocess.CompletedProcess(command, 0, "", "")

    monkeypatch.setattr(local_https, "_run", _run)

    files = local_https.trust_local_authority(platform="win32")

    assert ran == [["certutil", "-user", "-addstore", "Root", str(files.ca_cert_path)]]
    assert local_https.authority_marked_trusted(tmp_path)

    assert local_https.untrust_local_authority(platform="win32") is True
    assert ran[-1][:4] == ["certutil", "-user", "-delstore", "Root"]
    assert not local_https.authority_marked_trusted(tmp_path)


def test_failed_trust_reports_the_command_and_records_nothing(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(local_https, "tls_dir", lambda: tmp_path)
    monkeypatch.setattr(
        local_https,
        "_run",
        lambda command: subprocess.CompletedProcess(command, 1, "", "user canceled"),
    )

    with pytest.raises(click.ClickException, match="user canceled"):
        local_https.trust_local_authority(platform="darwin")
    assert not local_https.authority_marked_trusted(tmp_path)


def test_untrust_without_an_authority_is_a_no_op(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(local_https, "tls_dir", lambda: tmp_path)

    def _must_not_run(command: list[str]) -> subprocess.CompletedProcess[str]:
        raise AssertionError(f"ran {command}")

    monkeypatch.setattr(local_https, "_run", _must_not_run)
    assert local_https.untrust_local_authority(platform="linux") is False


def test_failed_untrust_of_a_trusted_authority_keeps_the_record(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    _trusted_authority(tmp_path, monkeypatch)
    monkeypatch.setattr(
        local_https,
        "_run",
        lambda command: subprocess.CompletedProcess(command, 1, "", "user canceled"),
    )

    with pytest.raises(click.ClickException, match="user canceled"):
        local_https.untrust_local_authority(platform="win32")
    assert local_https.authority_marked_trusted(tmp_path)


def _replace_trusted_authority(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    damage: Callable[[Path, pytest.MonkeyPatch], None] = _lose_key,
) -> str:
    """Trust an authority, damage it so it is replaced, and return its serial in hex."""
    _trusted_authority(tmp_path, monkeypatch)
    old_serial = local_https.authority_info(tmp_path / "ca.pem").serial_hex
    damage(tmp_path, monkeypatch)
    local_https.ensure_local_certificate(tmp_path)
    return old_serial


@pytest.mark.parametrize("damage", [_lose_key, _lose_authority])
def test_untrust_removes_a_replaced_authority(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    damage: Callable[[Path, pytest.MonkeyPatch], None],
) -> None:
    old_serial = _replace_trusted_authority(tmp_path, monkeypatch, damage)
    new_serial = local_https.authority_info(tmp_path / "ca.pem").serial_hex
    removed: list[str] = []
    old_removal_fails = True

    def _run(command: list[str]) -> subprocess.CompletedProcess[str]:
        if command[-1] == old_serial and old_removal_fails:
            return subprocess.CompletedProcess(command, 1, "", "user canceled")
        if command[-1] == new_serial:
            # The replacement was never trusted.
            return subprocess.CompletedProcess(command, 1, "", "not found")
        removed.append(command[-1])
        return subprocess.CompletedProcess(command, 0, "", "")

    monkeypatch.setattr(local_https, "_run", _run)

    with pytest.raises(click.ClickException, match="user canceled"):
        local_https.untrust_local_authority(platform="win32")
    assert len(list((tmp_path / "trusted-authorities").glob("*.pem"))) == 1

    old_removal_fails = False
    assert local_https.untrust_local_authority(platform="win32") is True
    assert removed == [old_serial]
    assert list((tmp_path / "trusted-authorities").glob("*.pem")) == []


def test_trust_also_removes_a_replaced_authority(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    old_serial = _replace_trusted_authority(tmp_path, monkeypatch)
    ran: list[list[str]] = []

    def _run(command: list[str]) -> subprocess.CompletedProcess[str]:
        ran.append(command)
        return subprocess.CompletedProcess(command, 0, "", "")

    monkeypatch.setattr(local_https, "_run", _run)

    files = local_https.trust_local_authority(platform="win32")

    assert ran == [
        ["certutil", "-user", "-addstore", "Root", str(files.ca_cert_path)],
        ["certutil", "-user", "-delstore", "Root", old_serial],
    ]
    assert local_https.authority_marked_trusted(tmp_path)
    # Only the current authority's record remains.
    [record] = (tmp_path / "trusted-authorities").glob("*.pem")
    assert record.read_bytes() == files.ca_cert_path.read_bytes()


def test_untrust_of_an_untrusted_authority_reports_not_in_the_store(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(local_https, "tls_dir", lambda: tmp_path)
    local_https.ensure_local_certificate(tmp_path)
    monkeypatch.setattr(
        local_https,
        "_run",
        lambda command: subprocess.CompletedProcess(command, 1, "", "not found"),
    )

    assert local_https.untrust_local_authority(platform="win32") is False


def test_unwritable_certificate_directory_is_a_cli_error(tmp_path: Path) -> None:
    blocker = tmp_path / "not-a-directory"
    blocker.write_text("")

    with pytest.raises(click.ClickException, match="Could not prepare"):
        local_https.ensure_local_certificate(blocker / "tls")


def test_trust_store_command_timeout_is_a_cli_error(monkeypatch: pytest.MonkeyPatch) -> None:
    def _timeout(*args: object, **kwargs: object) -> subprocess.CompletedProcess[str]:
        raise subprocess.TimeoutExpired(["certutil"], 120)

    monkeypatch.setattr(local_https.subprocess, "run", _timeout)

    with pytest.raises(click.ClickException, match="timed out"):
        local_https._run(["certutil", "-user", "-delstore", "Root", "1f"])


@pytest.mark.parametrize(
    ("raw", "expected"),
    [(None, None), ("", None), ("1", True), ("true", True), ("0", False), ("off", False)],
)
def test_parse_https_opinion(raw: str | None, expected: bool | None) -> None:
    assert local_https.parse_https_opinion(raw) is expected


def test_parse_https_opinion_rejects_unknown_values() -> None:
    with pytest.raises(click.ClickException, match="OMNIGENT_LOCAL_HTTPS"):
        local_https.parse_https_opinion("maybe")
