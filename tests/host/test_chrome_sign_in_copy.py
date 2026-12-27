"""Copying cookies from an everyday Chrome, against synthetic cookie databases.

No test reads a real Chrome profile or the Keychain. Each builds an "everyday
Chrome" folder under ``tmp_path`` with a cookie database in Chrome's schema,
its values encrypted as Chrome's ``v10`` scheme does with a test password.
"""

from __future__ import annotations

import asyncio
import hashlib
import json
import os
import sqlite3
import sys
import tempfile
import threading
from collections.abc import Iterable
from pathlib import Path
from typing import Any

import pytest
from cryptography.hazmat.primitives import padding
from cryptography.hazmat.primitives.ciphers import Cipher, algorithms, modes

from omnigent.host import chrome_sign_in_copy
from omnigent.host.chrome_browser_host import ChromeBrowserMode
from omnigent.host.chrome_sign_in_copy import (
    REFUSED_KEYCHAIN_COOLDOWN,
    REFUSED_KEYCHAIN_DENIED,
    REFUSED_KEYCHAIN_MISSING,
    REFUSED_KEYCHAIN_NO_SCREEN,
    REFUSED_KEYCHAIN_TIMEOUT,
    REFUSED_KEYCHAIN_WAITING,
    REFUSED_NO_SOURCE,
    REFUSED_SOURCE_BUSY,
    REFUSED_SOURCE_NOT_OWNED,
    REFUSED_SOURCE_UNREADABLE,
    REFUSED_UNSUPPORTED_PLATFORM,
    CookieDecryptError,
    CookieRow,
    SignInCopier,
    SignInCopyRefused,
    cookie_in_site,
    cookie_key,
    decrypt_cookie_value,
    devtools_cookie,
    everyday_chrome_dir,
    find_cookie_source,
    keychain_refusal,
    read_cookie_rows,
    read_keychain_password,
    read_safe_storage_password,
    snapshot_cookie_files,
    valid_profile_name,
)
from omnigent.host.frames import MAX_REPORTED_COPY_SITES
from omnigent.runner.chrome_browser import CdpCommandError
from tests._helpers.polling import poll_until_async

pytestmark = pytest.mark.skipif(sys.platform == "win32", reason="POSIX file modes and scripts")

_PASSWORD = "test-safe-storage-password"
_KEY = cookie_key(_PASSWORD)

# Chrome's cookie table, as of its schema version 24.
_SCHEMA = (
    "CREATE TABLE meta(key LONGVARCHAR NOT NULL UNIQUE PRIMARY KEY, value LONGVARCHAR)",
    "CREATE TABLE cookies(creation_utc INTEGER NOT NULL, host_key TEXT NOT NULL, "
    "top_frame_site_key TEXT NOT NULL, name TEXT NOT NULL, value TEXT NOT NULL, "
    "encrypted_value BLOB NOT NULL, path TEXT NOT NULL, expires_utc INTEGER NOT NULL, "
    "is_secure INTEGER NOT NULL, is_httponly INTEGER NOT NULL, "
    "last_access_utc INTEGER NOT NULL, has_expires INTEGER NOT NULL, "
    "is_persistent INTEGER NOT NULL, priority INTEGER NOT NULL, samesite INTEGER NOT NULL, "
    "source_scheme INTEGER NOT NULL, source_port INTEGER NOT NULL, "
    "last_update_utc INTEGER NOT NULL, source_type INTEGER NOT NULL, "
    "has_cross_site_ancestor INTEGER NOT NULL)",
)
# Microseconds since 1601: 2044, and 2012.
_FUTURE = 14_000_000_000_000_000
_FUTURE_UNIX = 14_000_000_000 - 11_644_473_600
_PAST = 13_000_000_000_000_000


def _encrypt(
    value: str, host_key: str, *, domain_hash: bool = True, prefix: bytes = b"v10"
) -> bytes:
    """Encrypt as Chrome does on macOS; Chrome 130+ also prefixes SHA-256(host_key)."""
    plaintext = value.encode("utf-8")
    if domain_hash:
        plaintext = hashlib.sha256(host_key.encode("utf-8")).digest() + plaintext
    padder = padding.PKCS7(128).padder()
    padded = padder.update(plaintext) + padder.finalize()
    encryptor = Cipher(algorithms.AES(_KEY), modes.CBC(b" " * 16)).encryptor()
    return prefix + encryptor.update(padded) + encryptor.finalize()


def _cookie(
    host_key: str,
    name: str = "sid",
    *,
    value: str = "secret",
    path: str = "/",
    expires: int = _FUTURE,
    encrypted: bytes | None = None,
    samesite: int = 1,
    top_frame_site_key: str = "",
) -> dict[str, Any]:
    return {
        "creation_utc": 1,
        "host_key": host_key,
        "top_frame_site_key": top_frame_site_key,
        "name": name,
        "value": "",
        "encrypted_value": _encrypt(value, host_key) if encrypted is None else encrypted,
        "path": path,
        "expires_utc": expires,
        "is_secure": 1,
        "is_httponly": 1,
        "last_access_utc": 1,
        "has_expires": 1 if expires else 0,
        "is_persistent": 1 if expires else 0,
        "priority": 1,
        "samesite": samesite,
        "source_scheme": 2,
        "source_port": 443,
        "last_update_utc": 1,
        "source_type": 0,
        "has_cross_site_ancestor": 0,
    }


def _insert(connection: sqlite3.Connection, cookies: Iterable[dict[str, Any]]) -> None:
    for cookie in cookies:
        columns = ", ".join(cookie)
        placeholders = ", ".join("?" for _ in cookie)
        connection.execute(
            f"INSERT INTO cookies ({columns}) VALUES ({placeholders})", list(cookie.values())
        )


def _cookie_db(path: Path, cookies: Iterable[dict[str, Any]] = ()) -> Path:
    path.parent.mkdir(parents=True, exist_ok=True)
    connection = sqlite3.connect(path)
    with connection:
        for statement in _SCHEMA:
            connection.execute(statement)
        connection.executemany(
            "INSERT INTO meta (key, value) VALUES (?, ?)",
            [("version", "24"), ("last_compatible_version", "24")],
        )
        _insert(connection, cookies)
    connection.close()
    return path


def _everyday_chrome(
    root: Path,
    cookies: Iterable[dict[str, Any]] = (),
    *,
    profile: str = "Profile 2",
    name: str = "Work",
) -> Path:
    """An everyday Chrome folder whose last-used profile is *profile*."""
    root.mkdir(parents=True, exist_ok=True)
    (root / "Local State").write_text(
        json.dumps({"profile": {"last_used": profile, "info_cache": {profile: {"name": name}}}}),
        encoding="utf-8",
    )
    _cookie_db(root / profile / "Network" / "Cookies", cookies)
    return root


def _rows(
    tmp_path: Path, cookies: Iterable[dict[str, Any]], domains: list[str]
) -> list[CookieRow]:
    database = _cookie_db(tmp_path / "chrome" / "Cookies", cookies)
    destination = tmp_path / "snapshot"
    destination.mkdir()
    return read_cookie_rows(snapshot_cookie_files(database, destination), domains)


def _row(encrypted: bytes, *, host_key: str = ".example.com", value: str = "") -> CookieRow:
    return CookieRow(host_key, "sid", "/", value, encrypted, _FUTURE, True, True, 1)


# ── Reading and decrypting ──────────────────────────────────────────


def test_a_site_takes_itself_its_subdomains_and_its_parents_domain_cookies(
    tmp_path: Path,
) -> None:
    rows = _rows(
        tmp_path,
        [
            _cookie("app.example.com", "host-only"),
            _cookie(".app.example.com", "domain"),
            _cookie(".deep.app.example.com", "deeper"),
            # Single sign-on usually sets its cookie on the parent domain.
            _cookie(".example.com", "parent-domain"),
            # A parent's host-only cookie never applies to a subdomain.
            _cookie("example.com", "parent-host-only"),
            _cookie("other.example.com", "sibling"),
            _cookie("evilapp.example.com", "look-alike"),
            _cookie("app.example.com.evil.test", "suffix-trick"),
            _cookie(".com", "top-level"),
        ],
        ["app.example.com"],
    )

    assert sorted(row.name for row in rows) == ["deeper", "domain", "host-only", "parent-domain"]


def test_look_alikes_and_other_addresses_never_match() -> None:
    assert cookie_in_site("example.com", "example.com")
    assert cookie_in_site(".a.example.com", "example.com")
    assert not cookie_in_site("evilexample.com", "example.com")
    assert not cookie_in_site(".evilexample.com", "example.com")
    assert not cookie_in_site(".com", "example.com")
    assert cookie_in_site("10.0.1.1", "10.0.1.1")
    assert not cookie_in_site("110.0.1.1", "10.0.1.1")


def test_expired_and_partitioned_cookies_are_left_out_and_session_cookies_kept(
    tmp_path: Path,
) -> None:
    rows = _rows(
        tmp_path,
        [
            _cookie("example.com", "expired", expires=_PAST),
            _cookie("example.com", "session", expires=0),
            _cookie("example.com", "lasting"),
            _cookie("example.com", "partitioned", top_frame_site_key="https://a.example"),
        ],
        ["example.com"],
    )

    assert sorted(row.name for row in rows) == ["lasting", "session"]


@pytest.mark.parametrize("domain_hash", [True, False], ids=["chrome-130-plus", "older"])
def test_a_v10_value_decrypts_with_the_keychain_password(domain_hash: bool) -> None:
    row = _row(_encrypt("café=1; tok", ".example.com", domain_hash=domain_hash))

    assert decrypt_cookie_value(row, _KEY) == "café=1; tok"


@pytest.mark.parametrize(
    "encrypted",
    [
        _encrypt("secret", ".example.com", prefix=b"v11"),
        b"v10" + b"\0" * 5,
        b"v10",
        b"x" * 32,
    ],
    ids=["v11", "not-a-block", "empty-body", "no-prefix"],
)
def test_values_that_arent_v10_dont_decrypt(encrypted: bytes) -> None:
    with pytest.raises(CookieDecryptError):
        decrypt_cookie_value(_row(encrypted), _KEY)


def test_a_wrong_password_doesnt_decrypt() -> None:
    with pytest.raises(CookieDecryptError):
        decrypt_cookie_value(_row(_encrypt("secret", ".example.com")), cookie_key("wrong"))


def test_a_value_stored_unencrypted_is_kept() -> None:
    assert decrypt_cookie_value(_row(b"", value="plain"), _KEY) == "plain"


def test_cookies_map_to_devtools_cookies() -> None:
    domain_cookie = CookieRow(
        ".example.com", "sid", "/app", "", b"", _FUTURE, True, True, 0, 2, 2, 443
    )
    host_cookie = CookieRow("app.example.com", "tok", "", "", b"", 0, False, False, -1)

    assert devtools_cookie(domain_cookie, "v") == {
        "name": "sid",
        "value": "v",
        "path": "/app",
        "secure": True,
        "httpOnly": True,
        "domain": ".example.com",
        "sameSite": "None",
        "priority": "High",
        "sourceScheme": "Secure",
        "sourcePort": 443,
        "expires": pytest.approx(_FUTURE_UNIX),
    }
    # A host-only cookie is set by URL so it stays host-only; a session cookie has no expiry.
    assert devtools_cookie(host_cookie, "w") == {
        "name": "tok",
        "value": "w",
        "path": "/",
        "secure": False,
        "httpOnly": False,
        "url": "http://app.example.com/",
        "priority": "Medium",
        "sourceScheme": "Unset",
        "sourcePort": -1,
    }


def test_a_row_never_shows_its_value() -> None:
    row = CookieRow("a.example", "n", "/", "secret", b"secret", 0, True, True, 1)

    assert "secret" not in repr(row)


# ── Snapshots and the everyday profile ──────────────────────────────


def test_cookies_still_in_the_write_ahead_log_are_copied(tmp_path: Path) -> None:
    cookies = _cookie_db(tmp_path / "chrome" / "Cookies")
    # Chrome keeps its database open, so recent writes sit in the -wal file.
    writer = sqlite3.connect(cookies)
    try:
        writer.execute("PRAGMA journal_mode = WAL")
        writer.execute("PRAGMA wal_autocheckpoint = 0")
        with writer:
            _insert(writer, [_cookie("example.com", "in-wal")])
        assert cookies.with_name("Cookies-wal").stat().st_size > 0
        destination = tmp_path / "snapshot"
        destination.mkdir()
        rows = read_cookie_rows(snapshot_cookie_files(cookies, destination), ["example.com"])
    finally:
        writer.close()

    # Only the -wal file has this cookie, so reading it proves the copy took the log too.
    assert [row.name for row in rows] == ["in-wal"]


def test_a_snapshot_is_taken_again_when_chrome_writes_during_the_copy(tmp_path: Path) -> None:
    cookies = _cookie_db(tmp_path / "chrome" / "Cookies", [_cookie("example.com")])
    copies: list[Path] = []

    def copy_while_chrome_writes(source: Path, destination: Path) -> None:
        copies.append(source)
        if len(copies) == 1:
            with open(source, "ab") as handle:
                handle.write(b"\0")
        destination.write_bytes(source.read_bytes())

    destination = tmp_path / "snapshot"
    destination.mkdir()
    snapshot_cookie_files(
        cookies, destination, copy=copy_while_chrome_writes, sleep=lambda _: None
    )

    assert copies == [cookies, cookies]
    assert (destination / "Cookies").read_bytes() == cookies.read_bytes()


def test_a_database_that_never_stops_changing_is_refused(tmp_path: Path) -> None:
    cookies = _cookie_db(tmp_path / "chrome" / "Cookies")

    def always_writing(source: Path, destination: Path) -> None:
        with open(source, "ab") as handle:
            handle.write(b"\0")
        destination.write_bytes(source.read_bytes())

    destination = tmp_path / "snapshot"
    destination.mkdir()
    with pytest.raises(SignInCopyRefused) as refused:
        snapshot_cookie_files(cookies, destination, copy=always_writing, sleep=lambda _: None)

    assert refused.value.code == REFUSED_SOURCE_BUSY


def test_the_last_used_profile_and_its_name_are_found(tmp_path: Path) -> None:
    root = _everyday_chrome(tmp_path / "Chrome", profile="Profile 2", name="Work")

    source = find_cookie_source(root)

    assert (source.profile, source.display_name) == ("Profile 2", "Work")
    assert source.cookies == root / "Profile 2" / "Network" / "Cookies"


def test_without_a_last_used_profile_default_and_its_older_cookie_file_are_used(
    tmp_path: Path,
) -> None:
    root = tmp_path / "Chrome"
    _cookie_db(root / "Default" / "Cookies")

    source = find_cookie_source(root)

    assert (source.profile, source.display_name) == ("Default", "Default")
    assert source.cookies == root / "Default" / "Cookies"


@pytest.mark.parametrize("name", ["../elsewhere", "a/b", "..", ".", "a\\b", "x\0y"])
def test_a_last_used_profile_that_isnt_one_folder_is_refused(tmp_path: Path, name: str) -> None:
    root = _everyday_chrome(tmp_path / "Chrome")
    (root / "Local State").write_text(json.dumps({"profile": {"last_used": name}}), "utf-8")

    assert not valid_profile_name(name)
    with pytest.raises(SignInCopyRefused) as refused:
        find_cookie_source(root)

    assert refused.value.code == REFUSED_SOURCE_UNREADABLE


def test_no_everyday_chrome_or_no_cookies_is_refused(tmp_path: Path) -> None:
    with pytest.raises(SignInCopyRefused) as missing:
        find_cookie_source(tmp_path / "absent")
    (tmp_path / "Chrome" / "Default").mkdir(parents=True)
    with pytest.raises(SignInCopyRefused) as empty:
        find_cookie_source(tmp_path / "Chrome")

    assert (missing.value.code, empty.value.code) == (REFUSED_NO_SOURCE, REFUSED_NO_SOURCE)


def test_an_everyday_chrome_of_another_user_is_refused(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    root = _everyday_chrome(tmp_path / "Chrome")
    monkeypatch.setattr(os, "getuid", lambda: os.stat(root).st_uid + 1)

    with pytest.raises(SignInCopyRefused) as refused:
        find_cookie_source(root)

    assert refused.value.code == REFUSED_SOURCE_NOT_OWNED


def test_only_macos_has_an_everyday_chrome_for_now(tmp_path: Path) -> None:
    assert everyday_chrome_dir("darwin", tmp_path) == (
        tmp_path / "Library" / "Application Support" / "Google" / "Chrome"
    )
    for system in ("linux", "win32"):
        with pytest.raises(SignInCopyRefused) as refused:
            everyday_chrome_dir(system, tmp_path)
        assert refused.value.code == REFUSED_UNSUPPORTED_PLATFORM
        assert "Linux and Windows aren't supported yet" in refused.value.message


# ── The Keychain ────────────────────────────────────────────────────


@pytest.mark.parametrize(
    ("status", "reason"),
    [
        (-25300, REFUSED_KEYCHAIN_MISSING),
        (-25308, REFUSED_KEYCHAIN_NO_SCREEN),
        (-128, REFUSED_KEYCHAIN_DENIED),
        (-25293, REFUSED_KEYCHAIN_DENIED),
    ],
    ids=["not-found", "no-one-at-the-screen", "user-cancelled", "auth-failed"],
)
def test_keychain_statuses_map_to_refusals(status: int, reason: str) -> None:
    refusal = keychain_refusal(status)

    assert refusal is not None and refusal.code == reason
    assert keychain_refusal(0) is None


@pytest.mark.skipif(sys.platform != "darwin", reason="Security.framework is macOS-only")
def test_an_item_that_doesnt_exist_reads_as_missing_without_a_prompt() -> None:
    # Never Chrome's item: a made-up one, which macOS answers without asking anyone.
    with pytest.raises(SignInCopyRefused) as refused:
        read_keychain_password("omnigent-test-no-such-item", "nobody")

    assert refused.value.code == REFUSED_KEYCHAIN_MISSING


async def test_an_unanswered_prompt_times_out_and_blocks_a_second_one(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    answer = threading.Event()

    def waiting_on_the_user(service: str, account: str) -> str:
        answer.wait(timeout=10)
        return _PASSWORD

    monkeypatch.setattr(chrome_sign_in_copy, "read_keychain_password", waiting_on_the_user)

    with pytest.raises(SignInCopyRefused) as timed_out:
        await read_safe_storage_password(timeout_s=0.1)
    # The prompt is still up: no second one is stacked on top of it.
    with pytest.raises(SignInCopyRefused) as waiting:
        await read_safe_storage_password(timeout_s=0.1)
    answer.set()
    await poll_until_async(lambda: not chrome_sign_in_copy._keychain_reading.locked())

    assert (timed_out.value.code, waiting.value.code) == (
        REFUSED_KEYCHAIN_TIMEOUT,
        REFUSED_KEYCHAIN_WAITING,
    )
    assert await read_safe_storage_password(timeout_s=1) == _PASSWORD


async def test_a_cancelled_copy_drops_the_late_answer(monkeypatch: pytest.MonkeyPatch) -> None:
    answer = threading.Event()
    calls: list[str] = []

    def waiting_on_the_user(service: str, account: str) -> str:
        calls.append(service)
        answer.wait(timeout=10)
        return _PASSWORD

    monkeypatch.setattr(chrome_sign_in_copy, "read_keychain_password", waiting_on_the_user)
    reading = asyncio.create_task(read_safe_storage_password(timeout_s=5))
    await poll_until_async(lambda: calls)
    reading.cancel()
    with pytest.raises(asyncio.CancelledError):
        await reading
    answer.set()

    await poll_until_async(lambda: not chrome_sign_in_copy._keychain_reading.locked())
    assert calls == ["Chrome Safe Storage"]


# ── The copy, against a fake DevTools connection ────────────────────


class _FakeChrome:
    mode = ChromeBrowserMode.RUNNING
    cdp_url = "http://127.0.0.1:9"

    def __init__(self, pid: int | None = 4242) -> None:
        self.pid = pid


class _FakeCdp:
    """The browser target: keeps a cookie jar the way Chrome reports it.

    Like Chrome, it refuses a whole batch when one cookie in it is invalid
    (*refuse*), and accepts some cookies without keeping them (*drop_silently*,
    as Chrome does with SameSite=None but not Secure).
    """

    def __init__(
        self,
        *,
        refuse: frozenset[str] = frozenset(),
        drop_silently: frozenset[str] = frozenset(),
        drop: bool = False,
    ) -> None:
        self.jar: dict[tuple[str, str, str], dict[str, Any]] = {}
        self.calls: list[str] = []
        self.refuse = refuse
        self.drop_silently = drop_silently
        self.drop = drop
        self.closed = False

    async def command(self, method: str, params: dict[str, Any] | None = None) -> dict[str, Any]:
        self.calls.append(method)
        if method == "Storage.setCookies":
            cookies = (params or {})["cookies"]
            # Chrome refuses the whole batch if one cookie in it is invalid.
            if any(cookie["name"] in self.refuse for cookie in cookies):
                raise CdpCommandError("Invalid cookie fields")
            for cookie in cookies:
                if cookie["name"] in self.drop_silently:
                    continue
                # Chrome reports a host-only cookie's host and a domain cookie's dotted domain.
                domain = cookie.get("domain") or cookie["url"].split("://")[1].split("/")[0]
                self.jar[(domain, cookie["name"], cookie["path"])] = {
                    "name": cookie["name"],
                    "value": cookie["value"],
                    "domain": domain,
                    "path": cookie["path"],
                    "session": "expires" not in cookie,
                }
            if self.drop:
                raise ConnectionError("DevTools connection closed")
            return {}
        if method == "Storage.getCookies":
            return {"cookies": list(self.jar.values())}
        raise AssertionError(method)

    async def close(self) -> None:
        self.closed = True


def _copier(
    root: Path,
    cdp: _FakeCdp | None = None,
    *,
    password: str | SignInCopyRefused = _PASSWORD,
    setting: tuple[str, ...] = ("app.example.com", "absent.example"),
    busy: bool = False,
    chrome: _FakeChrome | None = None,
    clock: Any = None,
) -> tuple[SignInCopier, list[str]]:
    asked: list[str] = []

    async def read_password() -> str:
        asked.append("keychain")
        if isinstance(password, SignInCopyRefused):
            raise password
        return password

    async def connect(cdp_url: str) -> Any:
        asked.append(cdp_url)
        if cdp is None:
            raise ConnectionError("Chrome is gone")
        return cdp

    copier = SignInCopier(
        chrome or _FakeChrome(),  # type: ignore[arg-type]
        setting=lambda: setting,
        busy=lambda: busy,
        source_dir=lambda: root,
        read_password=read_password,
        connect=connect,
        **({"clock": clock} if clock is not None else {}),
    )
    return copier, asked


_SOURCE_COOKIES = [
    _cookie("app.example.com", "sid", value="host-value"),
    _cookie(".example.com", "sso", value="parent-value", samesite=0),
    _cookie("app.example.com", "session", value="session-value", expires=0),
    _cookie("example.com.evil.test", "look-alike"),
]


async def test_a_copy_adds_the_decrypted_cookies_and_reads_them_back(tmp_path: Path) -> None:
    root = _everyday_chrome(tmp_path / "Chrome", _SOURCE_COOKIES)
    before = sorted(path.read_bytes() for path in root.rglob("*") if path.is_file())
    cdp = _FakeCdp()
    copier, asked = _copier(root, cdp)

    result = await copier.copy("session-a")

    assert result.status == "ok", result.error
    assert (result.copied, result.skipped) == (3, 0)
    assert result.domains == ("app.example.com", "absent.example")
    assert result.domains_copied == ("app.example.com",)
    assert result.domains_without_cookies == ("absent.example",)
    assert result.domains_rejected == ()
    assert result.source_profile == "Work"
    assert {(key, cookie["value"]) for key, cookie in cdp.jar.items()} == {
        (("app.example.com", "sid", "/"), "host-value"),
        ((".example.com", "sso", "/"), "parent-value"),
        (("app.example.com", "session", "/"), "session-value"),
    }
    assert "expires" not in cdp.jar[("app.example.com", "session", "/")]
    assert cdp.calls == ["Storage.setCookies", "Storage.getCookies"]
    assert cdp.closed
    assert asked == ["keychain", "http://127.0.0.1:9"]
    # The everyday Chrome is only ever read, and no copy of it is left behind.
    assert sorted(path.read_bytes() for path in root.rglob("*") if path.is_file()) == before
    assert not list(Path(tempfile.gettempdir()).glob("omnigent-cookies-*"))


async def test_domains_chosen_for_one_copy_replace_the_settings(tmp_path: Path) -> None:
    root = _everyday_chrome(tmp_path / "Chrome", _SOURCE_COOKIES)

    result = await _copier(root, _FakeCdp())[0].copy("session-a", ["Example.com"])

    assert (result.status, result.copied, result.domains) == ("ok", 3, ("example.com",))


async def test_every_site_is_copied_when_all_are_asked_for(tmp_path: Path) -> None:
    root = _everyday_chrome(tmp_path / "Chrome", _SOURCE_COOKIES)
    cdp = _FakeCdp()

    # The listed sites are ignored: every site the everyday Chrome has comes over.
    result = await _copier(root, cdp)[0].copy("session-a", ["unrelated.test"], all_sites=True)

    assert (result.status, result.copied) == ("ok", 4)
    assert result.domains == ("app.example.com", "example.com", "example.com.evil.test")
    assert result.domains_copied == result.domains
    assert result.domains_without_cookies == ()
    assert {name for _domain, name, _path in cdp.jar} == {"sid", "sso", "session", "look-alike"}


async def test_a_copy_of_every_site_reports_totals_and_names_a_page_of_sites(
    tmp_path: Path,
) -> None:
    many = [
        _cookie(f"site{index:03}.example", "sid") for index in range(MAX_REPORTED_COPY_SITES + 30)
    ]
    root = _everyday_chrome(tmp_path / "Chrome", many)

    result = await _copier(root, _FakeCdp())[0].copy("session-a", all_sites=True)

    assert (result.status, result.copied) == ("ok", MAX_REPORTED_COPY_SITES + 30)
    assert (result.sites_total, result.sites_copied_total) == (
        MAX_REPORTED_COPY_SITES + 30,
        MAX_REPORTED_COPY_SITES + 30,
    )
    assert len(result.domains) == len(result.domains_copied) == MAX_REPORTED_COPY_SITES


async def test_a_cookie_chrome_refuses_is_reported_and_the_rest_still_copied(
    tmp_path: Path,
) -> None:
    root = _everyday_chrome(tmp_path / "Chrome", _SOURCE_COOKIES)
    cdp = _FakeCdp(refuse=frozenset({"sso"}))

    result = await _copier(root, cdp)[0].copy("session-a")

    assert (result.status, result.copied) == ("ok", 2)
    assert result.domains_rejected == ("app.example.com",)
    # The refused batch is retried a cookie at a time, so the rest arrive.
    assert {name for _domain, name, _path in cdp.jar} == {"sid", "session"}


async def test_a_cookie_chrome_takes_but_doesnt_keep_is_reported(tmp_path: Path) -> None:
    root = _everyday_chrome(tmp_path / "Chrome", _SOURCE_COOKIES)
    cdp = _FakeCdp(drop_silently=frozenset({"sso"}))

    result = await _copier(root, cdp)[0].copy("session-a")

    assert (result.status, result.copied) == ("ok", 2)
    assert result.domains_rejected == ("app.example.com",)
    assert result.domains_copied == ("app.example.com",)
    assert set(cdp.jar) == {("app.example.com", "sid", "/"), ("app.example.com", "session", "/")}


async def test_a_value_that_isnt_v10_is_skipped_and_counted(tmp_path: Path) -> None:
    v11 = _encrypt("x", "app.example.com", prefix=b"v11")
    root = _everyday_chrome(
        tmp_path / "Chrome",
        [_cookie("app.example.com", "sid"), _cookie("app.example.com", "v11", encrypted=v11)],
    )

    result = await _copier(root, _FakeCdp())[0].copy("session-a")

    assert (result.status, result.copied, result.skipped) == ("ok", 1, 1)


async def test_a_wrong_keychain_password_copies_nothing(tmp_path: Path) -> None:
    root = _everyday_chrome(tmp_path / "Chrome", _SOURCE_COOKIES)
    cdp = _FakeCdp()

    result = await _copier(root, cdp, password="not-chromes")[0].copy("session-a")

    assert (result.status, result.copied, result.skipped) == ("ok", 0, 3)
    assert cdp.calls == []


async def test_no_matching_cookies_does_nothing_and_never_asks_the_keychain(
    tmp_path: Path,
) -> None:
    root = _everyday_chrome(tmp_path / "Chrome", [_cookie("other.example", "x")])
    copier, asked = _copier(root, _FakeCdp())

    result = await copier.copy("session-a")

    assert (result.status, result.copied) == ("ok", 0)
    assert result.domains_without_cookies == ("app.example.com", "absent.example")
    assert asked == []


async def test_a_denied_keychain_is_refused_before_chrome_is_touched(tmp_path: Path) -> None:
    root = _everyday_chrome(tmp_path / "Chrome", _SOURCE_COOKIES)
    copier, asked = _copier(root, _FakeCdp(), password=SignInCopyRefused(REFUSED_KEYCHAIN_DENIED))

    result = await copier.copy("session-a")

    assert (result.status, result.reason) == ("refused", REFUSED_KEYCHAIN_DENIED)
    assert result.error is not None and "choose Allow" in result.error
    assert asked == ["keychain"]


@pytest.mark.parametrize("gone", ["before", "mid-copy"])
async def test_chrome_going_away_is_a_failure_not_a_success(tmp_path: Path, gone: str) -> None:
    root = _everyday_chrome(tmp_path / "Chrome", _SOURCE_COOKIES)
    cdp = None if gone == "before" else _FakeCdp(drop=True)

    result = await _copier(root, cdp)[0].copy("session-a")

    assert (result.status, result.copied) == ("failed", 0)
    assert result.error is not None and "stopped answering" in result.error


async def test_no_copy_while_setup_runs_or_chrome_is_down(tmp_path: Path) -> None:
    root = _everyday_chrome(tmp_path / "Chrome", _SOURCE_COOKIES)

    busy, busy_asked = _copier(root, _FakeCdp(), busy=True)
    down, down_asked = _copier(root, _FakeCdp(), chrome=_FakeChrome(pid=None))

    assert (await busy.copy("session-a")).status == "busy"
    assert (await down.copy("session-a")).status == "unavailable"
    assert busy_asked == down_asked == []


async def test_one_copy_at_a_time(tmp_path: Path) -> None:
    root = _everyday_chrome(tmp_path / "Chrome", _SOURCE_COOKIES)
    release = asyncio.Event()
    asked = asyncio.Event()

    async def slow_password() -> str:
        asked.set()
        await release.wait()
        return _PASSWORD

    copier = SignInCopier(
        _FakeChrome(),  # type: ignore[arg-type]
        setting=lambda: ("example.com",),
        busy=lambda: False,
        source_dir=lambda: root,
        read_password=slow_password,
        connect=lambda _url: _connected(_FakeCdp()),
    )
    first = asyncio.create_task(copier.copy("session-a"))
    await asyncio.wait_for(asked.wait(), timeout=5)

    assert (await copier.copy("session-b")).status == "busy"
    release.set()
    assert (await first).status == "ok"


async def _connected(cdp: _FakeCdp) -> Any:
    return cdp


async def test_invalid_or_no_domains_are_refused(tmp_path: Path) -> None:
    root = _everyday_chrome(tmp_path / "Chrome")
    copier, asked = _copier(root, _FakeCdp(), setting=())

    assert (await copier.copy("session-a")).status == "invalid"
    invalid = await copier.copy("session-a", ["https://example.com/path"])
    assert invalid.status == "invalid"
    assert invalid.error is not None and "bare domain" in invalid.error
    assert asked == []


async def test_a_preview_names_the_profile_and_the_settings_domains_without_the_keychain(
    tmp_path: Path,
) -> None:
    root = _everyday_chrome(tmp_path / "Chrome", profile="Default", name="Personal")
    copier, asked = _copier(root, _FakeCdp())

    preview = await copier.preview()
    missing = await _copier(tmp_path / "absent", _FakeCdp())[0].preview()

    assert (preview.status, preview.source_profile) == ("ok", "Personal")
    assert preview.domains == ("app.example.com", "absent.example")
    assert (missing.status, missing.reason) == ("refused", REFUSED_NO_SOURCE)
    assert asked == []


class _Clock:
    def __init__(self) -> None:
        self.now = 1000.0

    def __call__(self) -> float:
        return self.now


async def test_a_turned_down_prompt_is_not_raised_again_for_a_minute(tmp_path: Path) -> None:
    root = _everyday_chrome(tmp_path / "Chrome", _SOURCE_COOKIES)
    clock = _Clock()
    copier, asked = _copier(
        root, _FakeCdp(), password=SignInCopyRefused(REFUSED_KEYCHAIN_DENIED), clock=clock
    )

    first = await copier.copy("session-a")
    again = await copier.copy("session-a")
    clock.now += 61
    later = await copier.copy("session-a")

    assert (first.reason, again.reason, later.reason) == (
        REFUSED_KEYCHAIN_DENIED,
        REFUSED_KEYCHAIN_COOLDOWN,
        REFUSED_KEYCHAIN_DENIED,
    )
    assert asked == ["keychain", "keychain"]


async def test_a_reset_while_the_prompt_is_up_stops_the_copy_before_cookies_are_added(
    tmp_path: Path,
) -> None:
    root = _everyday_chrome(tmp_path / "Chrome", _SOURCE_COOKIES)
    holding: list[bool] = [False]
    asked = asyncio.Event()
    answer = asyncio.Event()

    async def slow_password() -> str:
        asked.set()
        await answer.wait()
        return _PASSWORD

    cdp = _FakeCdp()
    copier = SignInCopier(
        _FakeChrome(),  # type: ignore[arg-type]
        setting=lambda: ("example.com",),
        busy=lambda: holding[0],
        source_dir=lambda: root,
        read_password=slow_password,
        connect=lambda _url: _connected(cdp),
    )
    copying = asyncio.create_task(copier.copy("session-a"))
    await asyncio.wait_for(asked.wait(), timeout=5)
    assert copier.copying
    # A reset starts while macOS waits for an answer, then the user allows it.
    holding[0] = True
    answer.set()

    result = await copying
    assert result.status == "busy"
    assert cdp.calls == []
    assert not copier.copying


async def test_setup_and_a_reset_wait_while_a_copy_runs() -> None:
    from omnigent.host.chrome_profile_setup import ChromeProfileSetup

    setup = ChromeProfileSetup(
        _FakeChrome(),  # type: ignore[arg-type]
        setting=lambda: None,
        binary="google-chrome",
        can_show_window=lambda: True,
        copying=lambda: True,
    )

    started = await setup.start("setup-1", "session-a", start_url="https://sso.example.com/")
    status, error = await setup.reset("session-a")

    assert (started.status, started.error) == (
        "unavailable",
        "Cookies are being copied into the browser; wait for that first.",
    )
    assert status == "busy" and error is not None and "copied" in error
